"""
x-vibepoastry VPS service — FastAPI app that handles X/Twitter API calls via tweepy.
Runs on VPS (162.55.60.42:8142) because api.x.com is blocked locally.
Provides: posting, scheduling, feed retrieval, stats, media upload, bookmarks, hydration, spend ledger.
Bookmarks & tweet hydration use OAuth 2.0 PKCE — one-time browser auth, then auto-refreshes.
"""

import os
import re
import json
import time
import uuid
import sqlite3
import logging
import hashlib
import base64
import functools
import math
import secrets
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager
from typing import Iterable, Optional

from fastapi import FastAPI, UploadFile, File, HTTPException, Request, Depends, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import tweepy
from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore

# Production configuration comes from the service environment. Local runs can
# source a development env file explicitly before starting the process.
DATA_DIR = Path(os.environ.get("XVP_DATA_DIR", "/var/lib/x-vibepoastry"))
DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
DB_PATH = DATA_DIR / "schedule.db"
CACHE_DB_PATH = DATA_DIR / "x_cache.db"
OAUTH2_TOKEN_FILE = DATA_DIR / "oauth2_tokens.json"
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True, mode=0o700)
MAX_UPLOAD_BYTES = 16 * 1024 * 1024

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("x-vibepoastry")

# ── account & pricing constants ──────────────────────────────

X_USER_ID = "212963105"
X_USERNAME = "_welf"

PRICE_POST = 0.005
PRICE_USER = 0.010
PRICE_WRITE = 0.015


def _env_usd(name: str, default: float) -> float:
    """A spend limit from the environment. Anything but a finite, non-negative
    number falls back to the default: "nan" or "inf" would disable the cap."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    logging.getLogger("x-vibepoastry").error("%s is not a usable amount, using %s", name, default)
    return default


DAILY_CAP_USD = _env_usd("XVP_DAILY_CAP_USD", 2.00)
ESSENTIAL_RESERVE_USD = _env_usd("XVP_ESSENTIAL_RESERVE_USD", 0.50)
X_TIMEOUT_S = 30  # urllib calls to X have no timeout of their own
SCHEDULE_GRACE_S = 3600  # a scheduled post may run this late (restart, busy pool)

STATUS_LIVE_TTL_S = 600   # 10 min
TWEETS_TTL_S = 900        # 15 min
ACTIVITY_TTL_S = 900      # 15 min
SEARCH_TTL_S = 900        # 15 min
STATS_TTL_S = 1800        # 30 min

REQUIRED_X_ENV_VARS = (
    "BEARER_TOKEN",
    "API_KEY",
    "API_SECRET",
    "ACCESS_TOKEN",
    "ACCESS_TOKEN_SECRET",
)

TWEET_ID_RE = re.compile(r"^[0-9]{1,30}$")

# ── auth middleware ──────────────────────────────────────────
# Require Bearer token on all endpoints. Token set via XVP_AUTH_TOKEN env var.

AUTH_EXEMPT_PATHS = {"/auth/callback", "/docs", "/openapi.json"}


def verify_token(request: Request):
    """Dependency that checks Bearer token on every request (except auth callback)."""
    if request.url.path in AUTH_EXEMPT_PATHS:
        return
    expected = os.environ.get("XVP_AUTH_TOKEN")
    if not expected:
        raise HTTPException(500, "XVP_AUTH_TOKEN not configured")
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer ") or auth_header[7:] != expected:
        raise HTTPException(401, "Unauthorized")


app = FastAPI(title="x-vibepoastry", version="1.0.0", dependencies=[Depends(verify_token)])
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3131"], allow_methods=["*"], allow_headers=["*"])

# xyz, the Light Phone III tool: post only (media upload + create post), with
# its own tokens. A mounted app sits outside verify_token, and its tokens open
# nothing else here. See xyz_gate.py.
from xyz_gate import xyz_app  # noqa: E402

app.mount("/xyz", xyz_app)

# ── tweepy clients ────────────────────────────────────────────


def get_v2_client():
    """Tweepy v2 Client for posting tweets, reading metrics."""
    return tweepy.Client(
        bearer_token=os.environ["BEARER_TOKEN"],
        consumer_key=os.environ["API_KEY"],
        consumer_secret=os.environ["API_SECRET"],
        access_token=os.environ["ACCESS_TOKEN"],
        access_token_secret=os.environ["ACCESS_TOKEN_SECRET"],
    )


def get_v1_api():
    """Tweepy v1.1 API for media uploads."""
    auth = tweepy.OAuth1UserHandler(
        os.environ["API_KEY"],
        os.environ["API_SECRET"],
        os.environ["ACCESS_TOKEN"],
        os.environ["ACCESS_TOKEN_SECRET"],
    )
    return tweepy.API(auth)


# ── OAuth 2.0 PKCE for bookmarks & hydration ─────────────────
# Bookmarks endpoint requires OAuth 2.0 User Context.
# One-time auth via /auth/init + /auth/callback, then auto-refresh.

OAUTH2_CLIENT_ID = os.environ.get("OAUTH2_CLIENT_ID", "")
OAUTH2_CLIENT_SECRET = os.environ.get("OAUTH2_CLIENT_SECRET", "")
OAUTH2_REDIRECT_URI = os.environ.get("OAUTH2_REDIRECT_URI", "http://localhost:3000/callback")
OAUTH2_SCOPES = "bookmark.read tweet.read users.read offline.access"

# In-memory PKCE state (only needed during auth flow)
_pkce_state: dict = {}


def _load_oauth2_tokens() -> dict | None:
    """Load stored OAuth 2.0 tokens from disk."""
    if OAUTH2_TOKEN_FILE.exists():
        try:
            tokens = json.loads(OAUTH2_TOKEN_FILE.read_text())
        except Exception:
            return None
        if isinstance(tokens, dict) and tokens.get("access_token"):
            return tokens
    return None


def _save_oauth2_tokens(tokens: dict):
    """Persist OAuth 2.0 tokens to disk."""
    tokens["saved_at"] = datetime.now(timezone.utc).isoformat()
    # Atomic: a crash mid-write must not destroy the only refresh token.
    tmp = OAUTH2_TOKEN_FILE.with_name(OAUTH2_TOKEN_FILE.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(tokens, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, OAUTH2_TOKEN_FILE)
    log.info("OAuth 2.0 tokens saved")


def _refresh_oauth2_token(refresh_token: str) -> dict:
    """Exchange refresh token for new access token."""
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": OAUTH2_CLIENT_ID,
    }).encode()

    # Confidential client: use Basic auth with client_id:client_secret
    credentials = base64.b64encode(
        f"{OAUTH2_CLIENT_ID}:{OAUTH2_CLIENT_SECRET}".encode()
    ).decode()

    req = urllib.request.Request(
        "https://api.twitter.com/2/oauth2/token",
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {credentials}",
        },
    )
    resp = urllib.request.urlopen(req, timeout=X_TIMEOUT_S)
    tokens = json.loads(resp.read())
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        raise ValueError("token refresh returned no access_token")
    # X may answer without a new refresh token: keep the one we have.
    tokens.setdefault("refresh_token", refresh_token)
    _save_oauth2_tokens(tokens)
    return tokens


# X rotates refresh tokens, so two threads must not spend the same one.
_refresh_lock = threading.Lock()


def _refresh_once(stale: dict) -> dict:
    with _refresh_lock:
        current = _load_oauth2_tokens()
        if current and current["access_token"] != stale["access_token"]:
            return current  # another request already refreshed
        return _refresh_oauth2_token(stale["refresh_token"])


def get_oauth2_access_token() -> str:
    """Get a valid OAuth 2.0 access token, refreshing if needed."""
    tokens = _load_oauth2_tokens()
    if not tokens:
        raise HTTPException(401, "OAuth 2.0 not authorized. Call /auth/init first.")
    return tokens["access_token"]


def _oauth2_api_request(url: str) -> dict:
    """Make an authenticated OAuth 2.0 API request with auto-refresh on 401."""
    tokens = _load_oauth2_tokens()
    if not tokens:
        raise HTTPException(401, "OAuth 2.0 not authorized. Call /auth/init first.")

    def fetch(access_token: str) -> dict:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
        resp = urllib.request.urlopen(req, timeout=X_TIMEOUT_S)
        return json.loads(resp.read())

    try:
        try:
            return fetch(tokens["access_token"])
        except urllib.error.HTTPError as e:
            if e.code != 401 or "refresh_token" not in tokens:
                raise
            log.info("OAuth 2.0 token expired, refreshing...")
            return fetch(_refresh_once(tokens)["access_token"])
    except urllib.error.HTTPError:
        raise  # callers pass X's status on
    except (OSError, ValueError) as e:
        log.error(f"X API unreachable or unreadable: {e!r}")
        raise HTTPException(502, "X API unreachable or returned an unreadable answer")


# ── SQLite: schedule queue ────────────────────────────────────


def init_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schedule (
            id TEXT PRIMARY KEY,
            tweets_json TEXT NOT NULL,
            scheduled_at TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            posted_at TEXT,
            tweet_url TEXT,
            error TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    conn.close()


@contextmanager
def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


init_db()

# ── SQLite: permanent tweet cache, response TTL cache & spend ledger ──────────

_cache_lock = threading.Lock()


def init_cache_db():
    conn = sqlite3.connect(str(CACHE_DB_PATH), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS tweet_cache (
            id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            cached_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resp_cache (
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            cached_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS spend_seen (
            utc_day TEXT NOT NULL,
            kind TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            PRIMARY KEY (utc_day, kind, resource_id)
        );
        CREATE TABLE IF NOT EXISTS spend_holds (
            utc_day TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            est_usd REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_spend_holds_day ON spend_holds(utc_day);
        CREATE TABLE IF NOT EXISTS spend_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            utc_day TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            posts_new INTEGER NOT NULL,
            users_new INTEGER NOT NULL,
            writes INTEGER NOT NULL,
            est_usd REAL NOT NULL,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_spend_log_utc_day ON spend_log(utc_day);
    """)
    conn.commit()
    conn.close()


@contextmanager
def get_cache_db():
    conn = sqlite3.connect(str(CACHE_DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


init_cache_db()


def _utc_day(ts: Optional[float] = None) -> str:
    now_ts = time.time() if ts is None else ts
    dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


# Last resort if even the fallback table cannot be written.
_memory_holds: dict[str, float] = {}


def _held_usd(db, day: str) -> float:
    row = db.execute(
        "SELECT COALESCE(SUM(est_usd), 0.0) FROM spend_holds WHERE utc_day = ?", (day,)
    ).fetchone()
    return float(row[0]) + _memory_holds.get(day, 0.0)


def _hold_charge(day: str, endpoint: str, amount: float) -> None:
    # Keep the charge independent of the thread reservation, which expires on return.
    with _cache_lock:
        try:
            with get_cache_db() as db:
                db.execute("INSERT INTO spend_holds (utc_day, endpoint, est_usd) VALUES (?, ?, ?)",
                           (day, endpoint, amount))
        except Exception:
            _memory_holds[day] = _memory_holds.get(day, 0.0) + amount
            log.exception("Spend hold for %s is in memory only", endpoint)


def _today_spent_usd(utc_day: Optional[str] = None) -> float:
    day = utc_day or _utc_day()
    with get_cache_db() as db:
        row = db.execute(
            "SELECT COALESCE(SUM(est_usd), 0.0) AS total FROM spend_log WHERE utc_day = ?",
            (day,),
        ).fetchone()
        return float(row["total"]) + _held_usd(db, day)


# Estimates of calls that passed check_budget and have not finished, per thread.
# Without them, parallel requests all see the same spend and pass the cap together.
_reserved: dict[int, float] = {}
_budget_scope = threading.local()


def budgeted(fn):
    """Holds what fn's check_budget call reserved until fn returns or raises."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        outer = getattr(_budget_scope, "active", False)
        _budget_scope.active = True
        try:
            return fn(*args, **kwargs)
        finally:
            _budget_scope.active = outer
            if not outer:
                with _cache_lock:
                    _reserved.pop(threading.get_ident(), None)

    return wrapper


def check_budget(estimated_usd: float, essential: bool = False) -> dict:
    """Enforce daily UTC spend cap before making an upstream X API call.

    Essential calls (bookmarks sync, hydration, posting, incremental own tweets)
    can use up to DAILY_CAP_USD. Non-essential calls (/search, /activity, /stats,
    default /tweets, /status?live=1, /timeline) stop once remaining budget would
    fall below ESSENTIAL_RESERVE_USD.
    """
    with _cache_lock:
        # A later check in the same request replaces its earlier reservation.
        _reserved.pop(threading.get_ident(), None)
        spent = _today_spent_usd() + sum(_reserved.values())
        cap = DAILY_CAP_USD
        reserve = ESSENTIAL_RESERVE_USD
        limit = cap if essential else max(0.0, cap - reserve)
        remaining = max(0.0, cap - spent)

        if spent >= limit - 1e-9 or (spent + estimated_usd) > limit + 1e-9:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "daily_spend_cap_reached",
                    "essential": essential,
                    "spent_usd": round(spent, 6),
                    "estimated_usd": round(estimated_usd, 6),
                    "cap_usd": round(cap, 6),
                    "essential_reserve_usd": round(reserve, 6),
                    "remaining_usd": round(remaining, 6),
                },
            )
        if getattr(_budget_scope, "active", False):
            _reserved[threading.get_ident()] = estimated_usd
        return {"spent_usd": round(spent, 6), "remaining_usd": round(remaining, 6)}


def record_spend(
    endpoint: str,
    post_ids: Iterable[str] = (),
    user_ids: Iterable[str] = (),
    writes: int = 0,
    note: str = "",
) -> dict:
    """Record billed X API resources with 24h UTC-day deduplication per resource ID."""
    now = time.time()
    utc_day = _utc_day(now)
    unique_posts = {str(pid) for pid in (post_ids or ()) if pid is not None and str(pid)}
    unique_users = {str(uid) for uid in (user_ids or ()) if uid is not None and str(uid)}
    writes_count = max(0, int(writes))

    with _cache_lock, get_cache_db() as db:
        posts_new = 0
        for pid in unique_posts:
            cur = db.execute(
                "INSERT OR IGNORE INTO spend_seen (utc_day, kind, resource_id) VALUES (?, 'post', ?)",
                (utc_day, pid),
            )
            posts_new += cur.rowcount

        users_new = 0
        for uid in unique_users:
            cur = db.execute(
                "INSERT OR IGNORE INTO spend_seen (utc_day, kind, resource_id) VALUES (?, 'user', ?)",
                (utc_day, uid),
            )
            users_new += cur.rowcount

        est_usd = round(
            posts_new * PRICE_POST + users_new * PRICE_USER + writes_count * PRICE_WRITE,
            6,
        )
        db.execute(
            "INSERT INTO spend_log (ts, utc_day, endpoint, posts_new, users_new, writes, est_usd, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now, utc_day, endpoint, posts_new, users_new, writes_count, est_usd, note),
        )

    return {
        "utc_day": utc_day,
        "posts_new": posts_new,
        "users_new": users_new,
        "writes": writes_count,
        "est_usd": est_usd,
    }


def _settle_spend(endpoint: str, *, post_ids=(), user_ids=(), writes: int = 0) -> None:
    """Preserve accepted work even if the ledger fails. Retrying could publish twice."""
    day = _utc_day()
    try:
        record_spend(endpoint, post_ids=post_ids, user_ids=user_ids, writes=writes)
    except Exception:
        # Without ledger deduplication, hold the full response cost for this UTC day.
        amount = len(set(post_ids)) * PRICE_POST + len(set(user_ids)) * PRICE_USER + writes * PRICE_WRITE
        _hold_charge(day, endpoint, amount)
        log.exception("Spend ledger failed for %s, holding $%.6f", endpoint, amount)


def _x_status(e: Exception) -> int:
    """X's rate limit stays a 429 so callers back off; anything else is a 500."""
    return 429 if isinstance(e, tweepy.TooManyRequests) else 500


def _resp_cache_get(cache_key: str, ttl_s: float) -> Optional[dict]:
    with get_cache_db() as db:
        row = db.execute(
            "SELECT payload_json, cached_at FROM resp_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    if row is None:
        return None
    if time.time() - float(row["cached_at"]) >= ttl_s:
        return None
    try:
        return json.loads(row["payload_json"])
    except Exception:
        return None


def _resp_cache_set(cache_key: str, payload: dict) -> None:
    now = time.time()
    raw = json.dumps(payload)
    with _cache_lock, get_cache_db() as db:
        db.execute(
            "INSERT OR REPLACE INTO resp_cache (cache_key, payload_json, cached_at) VALUES (?, ?, ?)",
            (cache_key, raw, now),
        )


def _resp_cache_invalidate_own() -> None:
    """Drop cached own-tweet and stats views after publishing or deleting a post.
    Runs after the write succeeded, so it must not raise."""
    try:
        with _cache_lock, get_cache_db() as db:
            db.execute("DELETE FROM resp_cache WHERE cache_key = 'stats' OR cache_key LIKE 'tweets:%'")
    except Exception:
        log.exception("Response cache invalidation failed")


def _tweet_cache_get_many(tweet_ids: list[str]) -> dict[str, dict]:
    if not tweet_ids:
        return {}
    placeholders = ",".join("?" for _ in tweet_ids)
    with get_cache_db() as db:
        rows = db.execute(
            f"SELECT id, payload_json FROM tweet_cache WHERE id IN ({placeholders})",
            tweet_ids,
        ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        try:
            out[str(row["id"])] = json.loads(row["payload_json"])
        except Exception:
            continue
    return out


def _tweet_cache_put_many(tweets: list[dict]) -> None:
    if not tweets:
        return
    now = time.time()
    rows = [(str(tw["id"]), json.dumps(tw), now) for tw in tweets if tw.get("id")]
    if not rows:
        return
    with _cache_lock, get_cache_db() as db:
        db.executemany(
            "INSERT OR REPLACE INTO tweet_cache (id, payload_json, cached_at) VALUES (?, ?, ?)",
            rows,
        )


def _cached_profile() -> dict:
    """Return profile metadata from cached /stats if available, without any X API call."""
    stats_cached = _resp_cache_get("stats", STATS_TTL_S * 48)  # display metadata stays useful longer
    if stats_cached:
        return {
            "username": stats_cached.get("username") or X_USERNAME,
            "name": stats_cached.get("name") or X_USERNAME,
            "avatar": stats_cached.get("profile_image_url"),
        }
    return {"username": X_USERNAME, "name": X_USERNAME, "avatar": None}


# ── APScheduler ──────────────────────────────────────────────

scheduler = BackgroundScheduler(
    jobstores={"default": SQLAlchemyJobStore(url=f"sqlite:///{DB_PATH}")},
)


def _on_job_missed(event):
    """A job past its grace time is dropped: say so instead of staying 'pending'."""
    if event.job_id.startswith("xvp_"):
        with get_db() as db:
            db.execute(
                "UPDATE schedule SET status='failed', error=? WHERE id=? AND status='pending'",
                ("missed: the service could not run it in time; not posted", event.job_id[4:]),
            )


scheduler.add_listener(_on_job_missed, EVENT_JOB_MISSED)
# Started at the end of this module: stored jobs refer to functions defined below.

# ── models ───────────────────────────────────────────────────


class TweetPayload(BaseModel):
    text: str
    media_paths: Optional[list[str]] = None
    quote_tweet_id: Optional[str] = None  # for quote-retweet via tws sprout flow
    in_reply_to_tweet_id: Optional[str] = None  # reply to an existing tweet (first tweet of thread)


class PostRequest(BaseModel):
    tweets: list[TweetPayload]


class ScheduleRequest(BaseModel):
    tweets: list[TweetPayload]
    scheduled_at: str  # ISO 8601 datetime


class HydrateRequest(BaseModel):
    ids: list[str]
    refresh: bool = False


# ── helpers ──────────────────────────────────────────────────

HYDRATE_TWEET_FIELDS = (
    "created_at,text,note_tweet,author_id,public_metrics,entities,"
    "lang,conversation_id,referenced_tweets,attachments"
)
HYDRATE_USER_FIELDS = "username,name,profile_image_url"
HYDRATE_MEDIA_FIELDS = "type,url,preview_image_url,width,height,alt_text"
HYDRATE_EXPANSIONS = (
    "author_id,attachments.media_keys,referenced_tweets.id,"
    "referenced_tweets.id.author_id,referenced_tweets.id.attachments.media_keys"
)
# One primary and one direct reference per kind (replied_to, quoted, retweeted),
# each with a distinct author. Media carries no charge in our ledger.
HYDRATE_MAX_USD_PER_ID = 4 * (PRICE_POST + PRICE_USER)


def _reserve_expanded_page(limit: int) -> int:
    """Keep expanded pages usable even when a full page exceeds the daily cap."""
    remaining = check_budget(0, essential=True)["remaining_usd"]
    affordable = math.floor((remaining + 1e-9) / HYDRATE_MAX_USD_PER_ID)
    size = min(limit, max(1, affordable))
    # Recheck under the budget lock in case another request reserved funds.
    check_budget(size * HYDRATE_MAX_USD_PER_ID, essential=True)
    return size


def _normalize_x_payload(data: dict) -> list[dict]:
    """Normalize an X API v2 JSON payload (/bookmarks or /2/tweets) into uniform tweet dicts."""
    includes = data.get("includes") or {}
    users = {u["id"]: u for u in includes.get("users") or [] if "id" in u}
    media = {m["media_key"]: m for m in includes.get("media") or [] if "media_key" in m}
    ref_posts = {t["id"]: t for t in includes.get("tweets") or [] if "id" in t}

    def media_of(tw: dict) -> list:
        return [media[k] for k in (tw.get("attachments") or {}).get("media_keys", []) if k in media]

    def referenced(tw: dict) -> list:
        refs = []
        for ref in tw.get("referenced_tweets") or []:
            post = ref_posts.get(ref["id"], {})
            author = users.get(post.get("author_id", ""), {})
            refs.append({
                "type": ref["type"],
                "id": ref["id"],
                "text": (post.get("note_tweet") or {}).get("text") or post.get("text"),
                "created_at": post.get("created_at"),
                "author_id": post.get("author_id"),
                "author_username": author.get("username"),
                "author_name": author.get("name"),
                "author_avatar": author.get("profile_image_url"),
                "media": media_of(post),
            })
        return refs

    items = []
    for tw in data.get("data") or []:
        author = users.get(tw.get("author_id", ""), {})
        handle = author.get("username")
        # Long posts carry the full text in note_tweet, with entities whose
        # offsets index that text. Top-level text and entities are a
        # truncated preview, so text and entities must come from one source.
        note_tweet = tw.get("note_tweet")
        body = note_tweet if isinstance(note_tweet, dict) and note_tweet.get("text") else tw
        items.append({
            "id": tw["id"],
            "url": f"https://x.com/{handle or 'i/web'}/status/{tw['id']}",
            "text": body.get("text", ""),
            "created_at": tw.get("created_at"),
            "lang": tw.get("lang"),
            "conversation_id": tw.get("conversation_id"),
            "author_id": tw.get("author_id"),
            "author_username": handle,
            "author_name": author.get("name"),
            "author_avatar": author.get("profile_image_url"),
            "public_metrics": tw.get("public_metrics"),
            "entities": body.get("entities"),
            "referenced_tweets": referenced(tw),
            "media": media_of(tw),
        })
    return items


def _extract_x_spend_ids(data: dict) -> tuple[list[str], list[str]]:
    """Extract all billed post IDs (primary + included tweets) and user IDs from an X v2 JSON payload."""
    includes = data.get("includes") or {}
    post_ids = [tw["id"] for tw in (data.get("data") or []) if tw.get("id")]
    post_ids += [tw["id"] for tw in (includes.get("tweets") or []) if tw.get("id")]
    user_ids = [u["id"] for u in (includes.get("users") or []) if u.get("id")]
    return post_ids, user_ids


def _settle_expanded_page(endpoint: str, data: dict) -> list[dict]:
    # The upstream response is billable even if normalization or caching fails.
    post_ids, user_ids = _extract_x_spend_ids(data)
    _settle_spend(endpoint, post_ids=post_ids, user_ids=user_ids)
    items = _normalize_x_payload(data)
    _tweet_cache_put_many(items)
    return items


def _tweepy_note_tweet(tweet) -> Optional[dict]:
    """Return note_tweet dict from a Tweepy Tweet (or mock object) if present."""
    nt = getattr(tweet, "note_tweet", None)
    if isinstance(nt, dict) and nt.get("text"):
        return nt
    raw = getattr(tweet, "data", None)
    if isinstance(raw, dict):
        raw_nt = raw.get("note_tweet")
        if isinstance(raw_nt, dict) and raw_nt.get("text"):
            return raw_nt
    return None


def _iso_dt(value) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


@budgeted
def post_tweets(tweets: list[TweetPayload]) -> dict:
    """Post a tweet or thread via tweepy. Returns {url, id}."""
    check_budget(len(tweets) * PRICE_WRITE, essential=True)
    client = get_v2_client()
    api = None

    previous_id = None
    first_id = None
    posted = 0

    try:
        for tweet in tweets:
            media_ids = []
            if tweet.media_paths:
                for path in tweet.media_paths:
                    if os.path.exists(path):
                        if api is None:
                            api = get_v1_api()
                        media = api.media_upload(path)
                        media_ids.append(media.media_id)
                        log.info(f"Uploaded media: {path} -> {media.media_id}")

            kwargs = {"text": tweet.text or " "}
            if media_ids:
                kwargs["media_ids"] = media_ids
            if previous_id:
                kwargs["in_reply_to_tweet_id"] = previous_id
            elif tweet.in_reply_to_tweet_id:
                kwargs["in_reply_to_tweet_id"] = tweet.in_reply_to_tweet_id
            if tweet.quote_tweet_id:
                kwargs["quote_tweet_id"] = tweet.quote_tweet_id

            result = client.create_tweet(**kwargs)
            _settle_spend("/post", writes=1)
            previous_id = result.data["id"]
            posted += 1
            if not first_id:
                first_id = previous_id
    except Exception as e:
        if not posted:
            raise
        # Part of the thread is public. Name it, so nobody reposts the whole thread.
        _resp_cache_invalidate_own()
        raise HTTPException(
            _x_status(e),
            f"Thread partially posted ({posted} of {len(tweets)}): "
            f"https://x.com/{X_USERNAME}/status/{first_id} . "
            f"Do not repost the whole thread. Cause: {e}",
        )

    _resp_cache_invalidate_own()
    url = f"https://x.com/{X_USERNAME}/status/{first_id}"
    log.info(f"Posted: {url}")
    return {"url": url, "id": first_id}


def execute_scheduled_post(schedule_id: str, tweets_json: str):
    """Called by APScheduler to execute a scheduled post."""
    with get_db() as db:
        claimed = db.execute(
            "UPDATE schedule SET status='posting' WHERE id=? AND status='pending'",
            (schedule_id,),
        ).rowcount
    # Commit the claim before any external side effect. Never retry an uncertain send.
    if claimed != 1:
        log.warning(f"Scheduled post {schedule_id} is not pending, not posting")
        return

    try:
        tweets_data = json.loads(tweets_json)
        tweets = [TweetPayload(**t) for t in tweets_data]
        result = post_tweets(tweets)

        with get_db() as db:
            db.execute(
                "UPDATE schedule SET status='posted', posted_at=?, tweet_url=? WHERE id=? AND status='posting'",
                (datetime.now(timezone.utc).isoformat(), result["url"], schedule_id),
            )
        log.info(f"Scheduled post {schedule_id} completed: {result['url']}")
    except Exception as e:
        log.error(f"Scheduled post {schedule_id} failed: {e}")
        with get_db() as db:
            db.execute(
                "UPDATE schedule SET status='failed', error=? WHERE id=? AND status='posting'",
                (str(e), schedule_id),
            )


# In-flight dedup: prevent concurrent identical posts
_post_lock = threading.Lock()
_posts_in_flight: set[str] = set()

# ── routes ───────────────────────────────────────────────────


@app.get("/spend")
def spend():
    """Read-only UTC spend & cache telemetry (ZERO X API calls)."""
    now_ts = time.time()
    today_day = _utc_day(now_ts)
    cutoff_30d = (datetime.fromtimestamp(now_ts, tz=timezone.utc) - timedelta(days=29)).strftime("%Y-%m-%d")

    with get_cache_db() as db:
        held_usd = _held_usd(db, today_day)
        today_rows = db.execute(
            """
            SELECT endpoint,
                   COUNT(*) AS calls,
                   COALESCE(SUM(posts_new), 0) AS posts,
                   COALESCE(SUM(users_new), 0) AS users,
                   COALESCE(SUM(writes), 0) AS writes,
                   COALESCE(SUM(est_usd), 0.0) AS est_usd
            FROM spend_log
            WHERE utc_day = ?
            GROUP BY endpoint
            ORDER BY endpoint
            """,
            (today_day,),
        ).fetchall()

        total_30d = db.execute(
            """
            SELECT COUNT(*) AS calls,
                   COALESCE(SUM(posts_new), 0) AS posts,
                   COALESCE(SUM(users_new), 0) AS users,
                   COALESCE(SUM(writes), 0) AS writes,
                   COALESCE(SUM(est_usd), 0.0) AS est_usd
            FROM spend_log
            WHERE utc_day >= ?
            """,
            (cutoff_30d,),
        ).fetchone()

        hydrated_count = db.execute("SELECT COUNT(*) FROM tweet_cache").fetchone()[0]
        resp_cache_count = db.execute("SELECT COUNT(*) FROM resp_cache").fetchone()[0]

    by_endpoint = {}
    posts_today = 0
    users_today = 0
    writes_today = 0
    est_usd_today = 0.0
    for row in today_rows:
        ep_usd = round(float(row["est_usd"]), 6)
        by_endpoint[row["endpoint"]] = {
            "calls": int(row["calls"]),
            "posts": int(row["posts"]),
            "users": int(row["users"]),
            "writes": int(row["writes"]),
            "est_usd": ep_usd,
        }
        posts_today += int(row["posts"])
        users_today += int(row["users"])
        writes_today += int(row["writes"])
        est_usd_today += float(row["est_usd"])

    est_usd_today = round(est_usd_today, 6)
    cap_usd = round(DAILY_CAP_USD, 6)
    reserve_usd = round(ESSENTIAL_RESERVE_USD, 6)
    remaining_usd = round(max(0.0, DAILY_CAP_USD - est_usd_today - held_usd), 6)

    today_summary = {
        "utc_day": today_day,
        "posts": posts_today,
        "users": users_today,
        "writes": writes_today,
        "est_usd": est_usd_today,
        "held_usd": round(held_usd, 6),
        "cap_usd": cap_usd,
        "essential_reserve_usd": reserve_usd,
        "remaining_usd": remaining_usd,
        "by_endpoint": by_endpoint,
    }
    last_30_days = {
        "days": 30,
        "since_utc_day": cutoff_30d,
        "calls": int(total_30d["calls"]),
        "posts": int(total_30d["posts"]),
        "users": int(total_30d["users"]),
        "writes": int(total_30d["writes"]),
        "est_usd": round(float(total_30d["est_usd"]), 6),
    }
    cache_counts = {
        "hydrated_tweets": int(hydrated_count),
        "response_cache_rows": int(resp_cache_count),
    }
    return {
        **today_summary,
        "today": today_summary,
        "last_30_days": last_30_days,
        "cache": cache_counts,
        **cache_counts,
    }


@app.get("/status")
@budgeted
def status(live: bool = False):
    """Check proxy readiness.

    Default (live=False) makes ZERO X API calls: verifies required env vars and
    OAuth 2.0 token presence. Pass ?live=1 to verify credentials via get_me()
    (cached 10 minutes in resp_cache).
    """
    missing = [k for k in REQUIRED_X_ENV_VARS if not os.environ.get(k)]
    oauth2_authorized = _load_oauth2_tokens() is not None

    if not live:
        if missing:
            return {
                "ok": False,
                "error": f"Missing env vars: {', '.join(missing)}",
                "username": X_USERNAME,
                "user_id": X_USER_ID,
                "oauth2_authorized": oauth2_authorized,
                "live": False,
            }
        return {
            "ok": True,
            "username": X_USERNAME,
            "user_id": X_USER_ID,
            "oauth2_authorized": oauth2_authorized,
            "live": False,
        }

    cached = _resp_cache_get("status:live", STATUS_LIVE_TTL_S)
    if cached is not None:
        return {**cached, "oauth2_authorized": oauth2_authorized, "cached": True}

    check_budget(PRICE_USER, essential=False)
    try:
        client = get_v2_client()
        me = client.get_me()
        user_id = str(getattr(me.data, "id", X_USER_ID))
        username = getattr(me.data, "username", X_USERNAME)
        _settle_spend("/status?live=1", user_ids=[user_id])
        payload = {
            "ok": True,
            "username": username,
            "user_id": user_id,
            "oauth2_authorized": oauth2_authorized,
            "live": True,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        _resp_cache_set("status:live", payload)
        return {**payload, "cached": False}
    except HTTPException:
        raise
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "username": X_USERNAME,
            "user_id": X_USER_ID,
            "oauth2_authorized": oauth2_authorized,
            "live": True,
        }


@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    """Receive a media file, save to temp dir, return path for use in /post."""
    ext = Path(file.filename).suffix or ".bin"
    filename = f"xvp_{uuid.uuid4().hex[:8]}{ext}"
    filepath = UPLOAD_DIR / filename

    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="upload_too_large")
    filepath.write_bytes(content)
    log.info(f"Uploaded: {filepath} ({len(content)} bytes)")
    return {"path": str(filepath)}


@app.post("/post")
def post(req: PostRequest):
    """Post a tweet or thread immediately. Includes duplicate protection."""
    if not req.tweets:
        raise HTTPException(400, "No tweets provided")
    # @_welf is Premium — long posts allowed up to 25k chars. Guard the API
    # ceiling only, not the legacy 280 limit.
    for t in req.tweets:
        if len(t.text or "") > 25000:
            raise HTTPException(400, f"Tweet over 25000 characters: {len(t.text)}")

    # Content-based dedup key
    content_key = "||".join(t.text or "" for t in req.tweets)
    with _post_lock:
        if content_key in _posts_in_flight:
            raise HTTPException(409, "Duplicate post already in flight")
        _posts_in_flight.add(content_key)

    try:
        result = post_tweets(req.tweets)
        return {"ok": True, **result}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Post failed: {e}")
        raise HTTPException(_x_status(e), str(e))
    finally:
        with _post_lock:
            _posts_in_flight.discard(content_key)


@app.post("/tweet/{tweet_id}/like")
@budgeted
def like_tweet(tweet_id: str):
    """Like a tweet as @_welf."""
    check_budget(PRICE_WRITE, essential=True)
    try:
        get_v2_client().like(tweet_id, user_auth=True)
        _settle_spend("/tweet/like", writes=1)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Like failed for {tweet_id}: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.delete("/tweet/{tweet_id}/like")
@budgeted
def unlike_tweet(tweet_id: str):
    """Remove a like."""
    check_budget(PRICE_WRITE, essential=True)
    try:
        get_v2_client().unlike(tweet_id, user_auth=True)
        _settle_spend("/tweet/unlike", writes=1)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Unlike failed for {tweet_id}: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.post("/tweet/{tweet_id}/retweet")
@budgeted
def retweet_tweet(tweet_id: str):
    """Repost a tweet as @_welf."""
    check_budget(PRICE_WRITE, essential=True)
    try:
        get_v2_client().retweet(tweet_id, user_auth=True)
        _settle_spend("/tweet/retweet", writes=1)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Retweet failed for {tweet_id}: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.delete("/tweet/{tweet_id}/retweet")
@budgeted
def unretweet_tweet(tweet_id: str):
    """Undo a repost."""
    check_budget(PRICE_WRITE, essential=True)
    try:
        get_v2_client().unretweet(tweet_id, user_auth=True)
        _settle_spend("/tweet/unretweet", writes=1)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Unretweet failed for {tweet_id}: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.delete("/tweet/{tweet_id}")
@budgeted
def delete_tweet(tweet_id: str):
    """Delete a tweet by ID."""
    check_budget(PRICE_WRITE, essential=True)
    try:
        client = get_v2_client()
        client.delete_tweet(tweet_id)
        _settle_spend("/tweet/delete", writes=1)
        _resp_cache_invalidate_own()
        log.info(f"Deleted tweet {tweet_id}")
        return {"ok": True, "deleted": tweet_id}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Delete failed: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.post("/schedule")
def schedule(req: ScheduleRequest):
    """Schedule a post for a future time."""
    if not req.tweets:
        raise HTTPException(400, "No tweets provided")

    schedule_id = uuid.uuid4().hex[:12]
    try:
        scheduled_dt = datetime.fromisoformat(req.scheduled_at)
    except ValueError:
        raise HTTPException(400, "scheduled_at must be an ISO 8601 datetime")
    if scheduled_dt.tzinfo is None:
        raise HTTPException(400, "scheduled_at needs a timezone, e.g. 2027-01-01T09:00:00Z")

    if scheduled_dt <= datetime.now(timezone.utc):
        raise HTTPException(400, "Scheduled time must be in the future")

    tweets_json = json.dumps([t.model_dump() for t in req.tweets])

    # Store in our schedule table
    with get_db() as db:
        db.execute(
            "INSERT INTO schedule (id, tweets_json, scheduled_at) VALUES (?, ?, ?)",
            (schedule_id, tweets_json, req.scheduled_at),
        )

    # Register APScheduler job
    scheduler.add_job(
        execute_scheduled_post,
        "date",
        run_date=scheduled_dt,
        args=[schedule_id, tweets_json],
        id=f"xvp_{schedule_id}",
        replace_existing=True,
        misfire_grace_time=SCHEDULE_GRACE_S,
    )

    log.info(f"Scheduled post {schedule_id} for {req.scheduled_at}")
    return {"ok": True, "id": schedule_id, "scheduled_at": req.scheduled_at}


@app.get("/queue")
def queue():
    """List all scheduled posts (pending + completed + failed)."""
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM schedule ORDER BY scheduled_at DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.delete("/queue/{schedule_id}")
def cancel_scheduled(schedule_id: str):
    """Cancel a pending scheduled post."""
    with get_db() as db:
        cancelled = db.execute(
            "UPDATE schedule SET status='cancelled' WHERE id=? AND status='pending'",
            (schedule_id,),
        ).rowcount
        if cancelled != 1:
            row = db.execute("SELECT status FROM schedule WHERE id=?", (schedule_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Not found")
            raise HTTPException(400, f"Cannot cancel: status is {row['status']}")

    # Remove APScheduler job
    try:
        scheduler.remove_job(f"xvp_{schedule_id}")
    except Exception:
        pass

    return {"ok": True}


def _media_index(response):
    """Map media_key -> display dict from an X API v2 response's includes.media."""
    idx = {}
    includes = getattr(response, "includes", None) or {}
    for m in includes.get("media", []) or []:
        # photos expose .url; video / animated_gif expose .preview_image_url
        url = getattr(m, "url", None) or getattr(m, "preview_image_url", None)
        if not url:
            continue
        idx[m.media_key] = {
            "url": url,
            "type": getattr(m, "type", "photo"),
            "alt": getattr(m, "alt_text", None),
        }
    return idx


def _tweet_media(tweet, media_idx):
    """Ordered list of media display dicts attached to a tweet."""
    if not media_idx:
        return []
    attachments = getattr(tweet, "attachments", None) or {}
    keys = attachments.get("media_keys", []) if isinstance(attachments, dict) else []
    return [media_idx[k] for k in keys if k in media_idx]


def _tweet_urls(tweet, entities_override: Optional[dict] = None):
    """URL entities for a tweet: t.co → expanded/display, for clickable links."""
    ents = entities_override if entities_override is not None else (getattr(tweet, "entities", None) or {})
    out = []
    for u in ents.get("urls", []) or []:
        out.append({
            "url": u.get("url"),
            "expanded_url": u.get("expanded_url"),
            "display_url": u.get("display_url"),
            "media_key": u.get("media_key"),  # set when the t.co is an attached-media link
        })
    return out


# X API v2 fields needed to surface attached photos/video thumbnails in feeds.
MEDIA_EXPANSIONS = ["attachments.media_keys"]
MEDIA_FIELDS = ["url", "preview_image_url", "type", "alt_text"]


@app.get("/tweets")
@budgeted
def tweets(
    count: int = 20,
    since_id: Optional[str] = None,
    pagination_token: Optional[str] = None,
    exclude: Optional[str] = "retweets",
    refresh: bool = False,
):
    """Get recent own tweets with public_metrics, note_tweet text, and attached media.

    Uses X_USER_ID directly (ZERO get_me() calls) and caches default calls for 15 minutes.
    """
    max_results = max(5, min(count, 100))
    exclude_list = [
        item.strip()
        for item in (exclude or "").split(",")
        if item.strip() and item.strip().lower() != "none"
    ]
    cacheable = not since_id and not pagination_token
    cache_key = f"tweets:{max_results}:{','.join(exclude_list)}"

    if cacheable and not refresh:
        cached = _resp_cache_get(cache_key, TWEETS_TTL_S)
        if cached is not None:
            return cached

    is_essential = bool(since_id)
    check_budget(max_results * PRICE_POST, essential=is_essential)

    try:
        client = get_v2_client()
        kwargs = {
            "max_results": max_results,
            "tweet_fields": [
                "created_at",
                "public_metrics",
                "conversation_id",
                "attachments",
                "entities",
                "note_tweet",
                "lang",
                "referenced_tweets",
            ],
            "expansions": MEDIA_EXPANSIONS,
            "media_fields": MEDIA_FIELDS,
        }
        if exclude_list:
            kwargs["exclude"] = exclude_list
        if since_id:
            kwargs["since_id"] = since_id
        if pagination_token:
            kwargs["pagination_token"] = pagination_token

        response = client.get_users_tweets(X_USER_ID, **kwargs)
        data_rows = response.data or []
        _settle_spend("/tweets", post_ids=[str(tw.id) for tw in data_rows], user_ids=())

        meta = getattr(response, "meta", None) or {}
        profile = _cached_profile()

        if not data_rows:
            result = {
                "tweets": [],
                "username": X_USERNAME,
                "profile": profile,
                "next_token": meta.get("next_token"),
                "newest_id": meta.get("newest_id"),
            }
            if cacheable:
                _resp_cache_set(cache_key, result)
            return result

        media_idx = _media_index(response)
        tweets_list = []
        for tweet in data_rows:
            pm = getattr(tweet, "public_metrics", None) or {}
            note_tweet = _tweepy_note_tweet(tweet)
            text = note_tweet["text"] if note_tweet else tweet.text
            ents = note_tweet.get("entities") if note_tweet and note_tweet.get("entities") else None
            refs = []
            for r in getattr(tweet, "referenced_tweets", None) or []:
                r_type = r["type"] if isinstance(r, dict) else getattr(r, "type", None)
                r_id = r["id"] if isinstance(r, dict) else getattr(r, "id", None)
                if r_type and r_id is not None:
                    refs.append({"type": r_type, "id": str(r_id)})

            tweets_list.append({
                "id": str(tweet.id),
                "text": text,
                "created_at": _iso_dt(getattr(tweet, "created_at", None)),
                "lang": getattr(tweet, "lang", None),
                "conversation_id": str(tweet.conversation_id) if getattr(tweet, "conversation_id", None) else None,
                "referenced_tweets": refs,
                "media": _tweet_media(tweet, media_idx),
                "urls": _tweet_urls(tweet, entities_override=ents),
                "metrics": {
                    "likes": pm.get("like_count", 0),
                    "retweets": pm.get("retweet_count", 0),
                    "replies": pm.get("reply_count", 0),
                    "impressions": pm.get("impression_count", 0),
                    "bookmarks": pm.get("bookmark_count", 0),
                },
            })

        result = {
            "tweets": tweets_list,
            "username": X_USERNAME,
            "profile": profile,
            "next_token": meta.get("next_token"),
            "newest_id": meta.get("newest_id"),
        }
        if cacheable:
            _resp_cache_set(cache_key, result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Tweets fetch failed: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.post("/tweets/hydrate")
@budgeted
def hydrate_tweets(req: HydrateRequest):
    """Hydrate tweets by ID with permanent SQLite caching in tweet_cache."""
    if len(req.ids) > 500:
        raise HTTPException(400, "Maximum 500 tweet IDs per request")

    ordered_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw in req.ids:
        tid = str(raw).strip()
        if not TWEET_ID_RE.match(tid):
            raise HTTPException(400, f"Invalid tweet ID: {raw!r}")
        if tid not in seen_ids:
            seen_ids.add(tid)
            ordered_ids.append(tid)

    if not ordered_ids:
        return {"tweets": [], "missing": [], "cached": 0, "fetched": 0}

    found: dict[str, dict] = {} if req.refresh else _tweet_cache_get_many(ordered_ids)
    cached_count = len(found)
    to_fetch = [tid for tid in ordered_ids if tid not in found]

    fetched_count = 0
    i = 0
    while i < len(to_fetch):
        size = _reserve_expanded_page(min(100, len(to_fetch) - i))
        chunk = to_fetch[i : i + size]
        i += size

        query = {
            "ids": ",".join(chunk),
            "tweet.fields": HYDRATE_TWEET_FIELDS,
            "user.fields": HYDRATE_USER_FIELDS,
            "media.fields": HYDRATE_MEDIA_FIELDS,
            "expansions": HYDRATE_EXPANSIONS,
        }
        url = f"https://api.twitter.com/2/tweets?{urllib.parse.urlencode(query)}"

        try:
            data = _oauth2_api_request(url)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            log.error(f"Hydrate failed: {e.code} {body}")
            raise HTTPException(e.code, f"X API error: {body}")

        normalized = _settle_expanded_page("/tweets/hydrate", data)
        for tw in normalized:
            found[tw["id"]] = tw
        fetched_count += len(normalized)

    tweets_out = [found[tid] for tid in ordered_ids if tid in found]
    missing_out = [tid for tid in ordered_ids if tid not in found]
    return {
        "tweets": tweets_out,
        "missing": missing_out,
        "cached": cached_count,
        "fetched": fetched_count,
    }


@app.get("/timeline")
@budgeted
def timeline(
    request: Request,
    max_items: int = Query(100, alias="max"),
    since_id: Optional[str] = None,
    pagination_token: Optional[str] = None,
):
    """Home timeline — disabled by default to prevent runaway X read credit burn.

    Send header 'X-Allow-Timeline: 1' to explicitly opt in.
    """
    if request.headers.get("x-allow-timeline") != "1":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "timeline_disabled",
                "message": (
                    "Home timeline is disabled by default because it consumes X API read credits "
                    "rapidly (posts + authors per page). Send header 'X-Allow-Timeline: 1' to opt in."
                ),
            },
        )

    max_results = max(1, min(max_items, 100))
    check_budget(max_results * (PRICE_POST + PRICE_USER), essential=False)

    try:
        client = get_v2_client()
        response = client.get_home_timeline(
            user_auth=True,
            max_results=max_results,
            since_id=since_id,
            pagination_token=pagination_token,
            tweet_fields=[
                "created_at", "public_metrics", "conversation_id",
                "author_id", "referenced_tweets", "lang",
            ],
            expansions=["author_id"],
            user_fields=["username", "name", "profile_image_url"],
        )

        # Build author lookup from expansions
        authors = {}
        inc_users = (response.includes or {}).get("users") or []
        for u in inc_users:
            authors[str(u.id)] = {
                "id": str(u.id),
                "username": u.username,
                "name": u.name,
                "profile_image_url": getattr(u, "profile_image_url", None),
            }

        data_rows = response.data or []
        _settle_spend(
            "/timeline",
            post_ids=[str(tw.id) for tw in data_rows],
            user_ids=list(authors.keys()),
        )

        items = []
        for tw in data_rows:
            pm = tw.public_metrics or {}
            author = authors.get(str(tw.author_id), {})
            items.append({
                "id": str(tw.id),
                "text": tw.text,
                "created_at": _iso_dt(tw.created_at),
                "author_id": str(tw.author_id) if tw.author_id else None,
                "author_username": author.get("username"),
                "author_name": author.get("name"),
                "conversation_id": str(tw.conversation_id) if tw.conversation_id else None,
                "lang": tw.lang,
                "metrics": {
                    "likes": pm.get("like_count", 0),
                    "retweets": pm.get("retweet_count", 0),
                    "replies": pm.get("reply_count", 0),
                    "impressions": pm.get("impression_count", 0),
                    "bookmarks": pm.get("bookmark_count", 0),
                },
                "referenced": [
                    {"type": r.type, "id": str(r.id)} for r in (tw.referenced_tweets or [])
                ],
            })

        meta = response.meta or {}
        return {
            "items": items,
            "authors": authors,
            "next_token": meta.get("next_token"),
            "newest_id": meta.get("newest_id"),
            "result_count": meta.get("result_count", len(items)),
            "username": X_USERNAME,
        }
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Timeline fetch failed: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.get("/activity")
@budgeted
def activity(count: int = 20, refresh: bool = False):
    """Get recent mentions and replies (cached 15 min, ZERO get_me() calls)."""
    max_results = max(5, min(count, 100))
    cache_key = f"activity:{max_results}"

    if not refresh:
        cached = _resp_cache_get(cache_key, ACTIVITY_TTL_S)
        if cached is not None:
            return cached

    check_budget(max_results * (PRICE_POST + PRICE_USER), essential=False)

    try:
        client = get_v2_client()
        response = client.get_users_mentions(
            X_USER_ID,
            max_results=max_results,
            tweet_fields=["created_at", "public_metrics", "author_id", "in_reply_to_user_id", "attachments", "entities"],
            expansions=["author_id"] + MEDIA_EXPANSIONS,
            user_fields=["username", "name", "profile_image_url"],
            media_fields=MEDIA_FIELDS,
        )

        # Build author lookup from includes
        authors = {}
        inc_users = (response.includes or {}).get("users") or []
        for user in inc_users:
            authors[str(user.id)] = {
                "username": user.username,
                "name": user.name,
                "avatar": getattr(user, "profile_image_url", None),
            }

        data_rows = response.data or []
        _settle_spend(
            "/activity",
            post_ids=[str(tw.id) for tw in data_rows],
            user_ids=list(authors.keys()),
        )

        if not data_rows:
            result = {"mentions": [], "username": X_USERNAME}
            _resp_cache_set(cache_key, result)
            return result

        media_idx = _media_index(response)
        mentions = []
        for tweet in data_rows:
            pm = tweet.public_metrics or {}
            author = authors.get(str(tweet.author_id), {}) if tweet.author_id is not None else {}
            mentions.append({
                "id": str(tweet.id),
                "text": tweet.text,
                "author_id": str(tweet.author_id) if tweet.author_id else None,
                "author_username": author.get("username", "unknown"),
                "author_name": author.get("name", ""),
                "author_image": author.get("avatar"),
                "created_at": _iso_dt(tweet.created_at),
                "media": _tweet_media(tweet, media_idx),
                "urls": _tweet_urls(tweet),
                "metrics": {
                    "likes": pm.get("like_count", 0),
                    "retweets": pm.get("retweet_count", 0),
                    "replies": pm.get("reply_count", 0),
                },
            })

        result = {"mentions": mentions, "username": X_USERNAME}
        _resp_cache_set(cache_key, result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Activity fetch failed: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.get("/search")
@budgeted
def search(q: str, count: int = 25, refresh: bool = False):
    """Recent tweet search (last 7 days) for the keyword-curated topical feed (cached 15 min)."""
    max_results = max(10, min(count, 100))
    q_hash = hashlib.sha256(q.encode("utf-8")).hexdigest()
    cache_key = f"search:{max_results}:{q_hash}"

    if not refresh:
        cached = _resp_cache_get(cache_key, SEARCH_TTL_S)
        if cached is not None:
            return cached

    check_budget(max_results * (PRICE_POST + PRICE_USER), essential=False)

    try:
        client = get_v2_client()
        response = client.search_recent_tweets(
            q,
            max_results=max_results,
            tweet_fields=["created_at", "public_metrics", "author_id", "attachments", "entities"],
            expansions=["author_id"] + MEDIA_EXPANSIONS,
            user_fields=["username", "name", "profile_image_url"],
            media_fields=MEDIA_FIELDS,
        )

        authors = {}
        inc_users = (response.includes or {}).get("users") or []
        for user in inc_users:
            authors[str(user.id)] = {
                "username": user.username,
                "name": user.name,
                "profile_image_url": getattr(user, "profile_image_url", None),
            }

        data_rows = response.data or []
        _settle_spend(
            "/search",
            post_ids=[str(tw.id) for tw in data_rows],
            user_ids=list(authors.keys()),
        )

        if not data_rows:
            result = {"tweets": [], "query": q}
            _resp_cache_set(cache_key, result)
            return result

        media_idx = _media_index(response)
        tweets_list = []
        for tweet in data_rows:
            pm = tweet.public_metrics or {}
            author = authors.get(str(tweet.author_id), {}) if tweet.author_id is not None else {}
            tweets_list.append({
                "id": str(tweet.id),
                "text": tweet.text,
                "author_id": str(tweet.author_id) if tweet.author_id else None,
                "author_username": author.get("username", "unknown"),
                "author_name": author.get("name", ""),
                "author_image": author.get("profile_image_url"),
                "created_at": _iso_dt(tweet.created_at),
                "media": _tweet_media(tweet, media_idx),
                "urls": _tweet_urls(tweet),
                "metrics": {
                    "likes": pm.get("like_count", 0),
                    "retweets": pm.get("retweet_count", 0),
                    "replies": pm.get("reply_count", 0),
                    "impressions": pm.get("impression_count", 0),
                },
            })

        result = {"tweets": tweets_list, "query": q}
        _resp_cache_set(cache_key, result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Search failed: {e}")
        raise HTTPException(_x_status(e), str(e))


@app.get("/stats")
@budgeted
def stats(refresh: bool = False):
    """Profile stats + aggregate tweet metrics (cached 30 min)."""
    if not refresh:
        cached = _resp_cache_get("stats", STATS_TTL_S)
        if cached is not None:
            return cached

    check_budget(PRICE_USER + 20 * PRICE_POST, essential=False)

    try:
        client = get_v2_client()
        me = client.get_me(user_fields=["public_metrics", "description", "profile_image_url"])
        pm = me.data.public_metrics or {}

        # Fetch last 20 tweets for aggregate metrics
        user_id = str(getattr(me.data, "id", X_USER_ID))
        try:
            response = client.get_users_tweets(
                user_id,
                max_results=20,
                tweet_fields=["public_metrics"],
                exclude=["retweets"],
            )
        except Exception:
            _settle_spend("/stats", user_ids=[user_id])  # get_me was already billed
            raise

        data_rows = response.data or []
        _settle_spend(
            "/stats",
            post_ids=[str(tw.id) for tw in data_rows],
            user_ids=[user_id],
        )

        total_likes = 0
        total_retweets = 0
        total_replies = 0
        total_impressions = 0
        tweet_count = 0

        for tweet in data_rows:
            tpm = tweet.public_metrics or {}
            total_likes += tpm.get("like_count", 0)
            total_retweets += tpm.get("retweet_count", 0)
            total_replies += tpm.get("reply_count", 0)
            total_impressions += tpm.get("impression_count", 0)
            tweet_count += 1

        result = {
            "username": me.data.username,
            "name": me.data.name,
            "description": me.data.description,
            "profile_image_url": getattr(me.data, "profile_image_url", None),
            "followers": pm.get("followers_count", 0),
            "following": pm.get("following_count", 0),
            "tweet_count": pm.get("tweet_count", 0),
            "recent_metrics": {
                "tweets_sampled": tweet_count,
                "total_likes": total_likes,
                "total_retweets": total_retweets,
                "total_replies": total_replies,
                "total_impressions": total_impressions,
            },
        }
        _resp_cache_set("stats", result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Stats fetch failed: {e}")
        raise HTTPException(_x_status(e), str(e))


# ── OAuth 2.0 PKCE auth routes ───────────────────────────────
# Callback is exempt from XVP_AUTH_TOKEN (redirect comes from X).


@app.get("/auth/init")
def auth_init():
    """Start OAuth 2.0 PKCE flow. Returns auth URL to open in browser."""
    if not OAUTH2_CLIENT_ID:
        raise HTTPException(500, "OAUTH2_CLIENT_ID not configured in .env")

    code_verifier = secrets.token_urlsafe(64)[:128]
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)

    # Store PKCE state for callback
    _pkce_state["code_verifier"] = code_verifier
    _pkce_state["state"] = state

    auth_url = (
        f"https://twitter.com/i/oauth2/authorize?"
        f"response_type=code&client_id={OAUTH2_CLIENT_ID}"
        f"&redirect_uri={urllib.parse.quote(OAUTH2_REDIRECT_URI)}"
        f"&scope={urllib.parse.quote(OAUTH2_SCOPES)}"
        f"&state={state}"
        f"&code_challenge={code_challenge}"
        f"&code_challenge_method=S256"
    )

    return {"auth_url": auth_url, "message": "Open this URL in a browser to authorize."}


@app.get("/auth/callback", dependencies=[])
def auth_callback(code: str = "", state: str = "", error: str = ""):
    """OAuth 2.0 callback — exchanges auth code for tokens."""
    if error:
        raise HTTPException(400, f"Auth error: {error}")
    if not code:
        raise HTTPException(400, "No authorization code received")
    if state != _pkce_state.get("state"):
        raise HTTPException(400, "State mismatch — possible CSRF")

    code_verifier = _pkce_state.get("code_verifier")
    if not code_verifier:
        raise HTTPException(400, "No PKCE state found — call /auth/init first")

    # Exchange code for tokens using confidential client (Basic auth)
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": OAUTH2_REDIRECT_URI,
        "code_verifier": code_verifier,
        "client_id": OAUTH2_CLIENT_ID,
    }).encode()

    credentials = base64.b64encode(
        f"{OAUTH2_CLIENT_ID}:{OAUTH2_CLIENT_SECRET}".encode()
    ).decode()

    req = urllib.request.Request(
        "https://api.twitter.com/2/oauth2/token",
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {credentials}",
        },
    )

    try:
        resp = urllib.request.urlopen(req, timeout=X_TIMEOUT_S)
        tokens = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        log.error(f"Token exchange failed: {e.code} {body}")
        raise HTTPException(500, f"Token exchange failed: {body}")

    _save_oauth2_tokens(tokens)
    _pkce_state.clear()

    return {"ok": True, "message": "OAuth 2.0 authorized! Bookmarks endpoint is now available."}


@app.get("/auth/status")
def auth_status():
    """Check if OAuth 2.0 tokens are available."""
    tokens = _load_oauth2_tokens()
    if tokens:
        return {
            "authorized": True,
            "saved_at": tokens.get("saved_at"),
            "has_refresh": "refresh_token" in tokens,
        }
    return {"authorized": False}


# ── bookmarks ─────────────────────────────────────────────────


@app.get("/bookmarks")
@budgeted
def bookmarks(
    max_results: int = 100,
    pagination_token: str | None = None,
    minimal: bool = False,
):
    """One page of the user's bookmarks, newest bookmark first (OAuth 2.0).

    Use minimal=1 for cheap ID-only probing (ZERO expansions, ZERO user reads),
    then hydrate only unseen IDs via POST /tweets/hydrate.
    """
    clamped = max(1, min(max_results, 100))

    if minimal:
        check_budget(clamped * PRICE_POST, essential=True)
        query = {
            "max_results": clamped,
            "tweet.fields": "created_at",
        }
        if pagination_token:
            query["pagination_token"] = pagination_token
        url = f"https://api.twitter.com/2/users/{X_USER_ID}/bookmarks?{urllib.parse.urlencode(query)}"

        try:
            data = _oauth2_api_request(url)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            log.error(f"Bookmarks minimal probe failed: {e.code} {body}")
            raise HTTPException(e.code, f"X API error: {body}")

        rows = data.get("data") or []
        post_ids = [tw["id"] for tw in rows if tw.get("id")]
        _settle_spend("/bookmarks?minimal=1", post_ids=post_ids, user_ids=())

        return {
            "bookmarks": [{"id": tw["id"], "created_at": tw.get("created_at")} for tw in rows],
            "next_token": (data.get("meta") or {}).get("next_token"),
            "minimal": True,
        }

    clamped = _reserve_expanded_page(clamped)
    query = {
        "max_results": clamped,
        "tweet.fields": HYDRATE_TWEET_FIELDS,
        "user.fields": HYDRATE_USER_FIELDS,
        "media.fields": HYDRATE_MEDIA_FIELDS,
        "expansions": HYDRATE_EXPANSIONS,
    }
    if pagination_token:
        query["pagination_token"] = pagination_token
    url = f"https://api.twitter.com/2/users/{X_USER_ID}/bookmarks?{urllib.parse.urlencode(query)}"

    try:
        data = _oauth2_api_request(url)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        log.error(f"Bookmarks failed: {e.code} {body}")
        raise HTTPException(e.code, f"X API error: {body}")

    items = _settle_expanded_page("/bookmarks", data)

    return {
        "bookmarks": items,
        "next_token": (data.get("meta") or {}).get("next_token"),
    }


scheduler.start()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8142)
