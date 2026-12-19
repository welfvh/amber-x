"""Comprehensive unit tests for vps/main.py cost guardrails, caching, hydration, and spend ledger.

ZERO live X API calls: all network primitives (urllib.request.urlopen, requests.request,
tweepy clients, and _oauth2_api_request) are blocked/mocked and all SQLite state lives in tmp_path.

Run:
    cd vps && uv run --with-requirements requirements.txt --with pytest --with httpx pytest test_main.py tests/
"""

import hashlib
import importlib
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

VPS_DIR = Path(__file__).resolve().parent
AUTH_TOKEN = "test-master-token-987654321"
XYZ_POST_TOKEN = "xyz-post-token-0123456789"


class FakeClock:
    def __init__(self, start_ts: float):
        self.now = start_ts

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTweepyClient:
    """In-memory mock for tweepy.Client — tracks every method call with ZERO network access."""

    def __init__(self):
        self.calls: list[tuple[str, tuple, dict]] = []
        self.me_response = SimpleNamespace(
            data=SimpleNamespace(
                id="212963105",
                username="_welf",
                name="Welf",
                description="builder",
                profile_image_url="https://pbs.twimg.com/avatar.jpg",
                public_metrics={
                    "followers_count": 4200,
                    "following_count": 310,
                    "tweet_count": 888,
                },
            )
        )
        self.users_tweets_response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    id="5001",
                    text="Short truncated preview...",
                    note_tweet={
                        "text": "Full long-form note_tweet text beyond 280 chars",
                        "entities": {
                            "urls": [
                                {
                                    "url": "https://t.co/abc",
                                    "expanded_url": "https://welf.co/post",
                                    "display_url": "welf.co/post",
                                }
                            ]
                        },
                    },
                    created_at=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
                    lang="en",
                    conversation_id="5001",
                    referenced_tweets=[SimpleNamespace(type="quoted", id="4999")],
                    attachments={"media_keys": ["m_1"]},
                    entities={},
                    public_metrics={
                        "like_count": 12,
                        "retweet_count": 3,
                        "reply_count": 2,
                        "impression_count": 900,
                        "bookmark_count": 5,
                    },
                ),
                SimpleNamespace(
                    id="5002",
                    text="Regular short post",
                    note_tweet=None,
                    created_at=datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc),
                    lang="en",
                    conversation_id="5002",
                    referenced_tweets=[],
                    attachments={},
                    entities={"urls": []},
                    public_metrics={
                        "like_count": 4,
                        "retweet_count": 1,
                        "reply_count": 0,
                        "impression_count": 200,
                        "bookmark_count": 1,
                    },
                ),
            ],
            includes={
                "media": [
                    SimpleNamespace(
                        media_key="m_1",
                        url="https://pbs.twimg.com/media/1.jpg",
                        type="photo",
                        alt_text="diagram",
                    )
                ]
            },
            meta={"next_token": "tok_next_tweets", "newest_id": "5001", "result_count": 2},
        )
        self.mentions_response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    id="6001",
                    text="@_welf great point!",
                    author_id="9001",
                    created_at=datetime(2026, 12, 16, 13, 0, tzinfo=timezone.utc),
                    attachments={},
                    entities={"urls": []},
                    public_metrics={"like_count": 2, "retweet_count": 0, "reply_count": 1},
                )
            ],
            includes={
                "users": [
                    SimpleNamespace(
                        id="9001",
                        username="alice",
                        name="Alice",
                        profile_image_url="https://pbs.twimg.com/alice.jpg",
                    )
                ]
            },
            meta={"result_count": 1},
        )
        self.search_response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    id="7001",
                    text="AI agents shipping locally",
                    author_id="9002",
                    created_at=datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc),
                    attachments={},
                    entities={"urls": []},
                    public_metrics={
                        "like_count": 50,
                        "retweet_count": 10,
                        "reply_count": 4,
                        "impression_count": 5000,
                    },
                )
            ],
            includes={
                "users": [
                    SimpleNamespace(
                        id="9002",
                        username="bob",
                        name="Bob",
                        profile_image_url="https://pbs.twimg.com/bob.jpg",
                    )
                ]
            },
            meta={"result_count": 1},
        )
        self.home_timeline_response = SimpleNamespace(
            data=[
                SimpleNamespace(
                    id="8001",
                    text="Timeline post",
                    author_id="9003",
                    created_at=datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc),
                    conversation_id="8001",
                    lang="en",
                    referenced_tweets=[],
                    public_metrics={
                        "like_count": 7,
                        "retweet_count": 2,
                        "reply_count": 1,
                        "impression_count": 300,
                        "bookmark_count": 1,
                    },
                )
            ],
            includes={
                "users": [
                    SimpleNamespace(
                        id="9003",
                        username="carol",
                        name="Carol",
                        profile_image_url="https://pbs.twimg.com/carol.jpg",
                    )
                ]
            },
            meta={"next_token": "tl_next", "newest_id": "8001", "result_count": 1},
        )
        self.created_counter = 99000

    def get_me(self, *args, **kwargs):
        self.calls.append(("get_me", args, kwargs))
        return self.me_response

    def get_users_tweets(self, *args, **kwargs):
        self.calls.append(("get_users_tweets", args, kwargs))
        return self.users_tweets_response

    def get_users_mentions(self, *args, **kwargs):
        self.calls.append(("get_users_mentions", args, kwargs))
        return self.mentions_response

    def search_recent_tweets(self, *args, **kwargs):
        self.calls.append(("search_recent_tweets", args, kwargs))
        return self.search_response

    def get_home_timeline(self, *args, **kwargs):
        self.calls.append(("get_home_timeline", args, kwargs))
        return self.home_timeline_response

    def create_tweet(self, *args, **kwargs):
        self.calls.append(("create_tweet", args, kwargs))
        self.created_counter += 1
        return SimpleNamespace(data={"id": str(self.created_counter)})

    def count(self, method: str) -> int:
        return sum(1 for name, _, _ in self.calls if name == method)


def _sample_x_tweet_payload(ids: list[str], missing_ids: set[str] | None = None) -> dict:
    """Build a realistic X API v2 /2/tweets or /bookmarks response with note_tweet, refs, media, users."""
    missing = missing_ids or set()
    data = []
    users = []
    seen_users = set()
    media = []
    ref_tweets = []

    for tid in ids:
        if tid in missing:
            continue
        author_id = f"u_{tid}"
        if author_id not in seen_users:
            seen_users.add(author_id)
            users.append({
                "id": author_id,
                "username": f"author_{tid}",
                "name": f"Author {tid}",
                "profile_image_url": f"https://pbs.twimg.com/{author_id}.jpg",
            })
        tw = {
            "id": tid,
            "text": f"Truncated {tid}...",
            "note_tweet": {
                "text": f"Full hydrated text for {tid}",
                "entities": {"urls": [{"url": "https://t.co/x", "expanded_url": f"https://example.com/{tid}"}]},
            },
            "created_at": "2026-12-16T10:00:00.000Z",
            "lang": "en",
            "conversation_id": tid,
            "author_id": author_id,
            "public_metrics": {"like_count": 10, "retweet_count": 2, "reply_count": 1, "bookmark_count": 3},
            "attachments": {"media_keys": [f"mk_{tid}"]},
        }
        media.append({"media_key": f"mk_{tid}", "type": "photo", "url": f"https://pbs.twimg.com/{tid}.png"})
        if tid == "101":
            ref_id = "201"
            tw["referenced_tweets"] = [{"type": "quoted", "id": ref_id}]
            ref_tweets.append({
                "id": ref_id,
                "text": "Quoted original tweet",
                "created_at": "2026-12-15T09:00:00.000Z",
                "author_id": "u_ref",
            })
            if "u_ref" not in seen_users:
                seen_users.add("u_ref")
                users.append({
                    "id": "u_ref",
                    "username": "ref_author",
                    "name": "Ref Author",
                    "profile_image_url": "https://pbs.twimg.com/ref.jpg",
                })
        data.append(tw)

    return {
        "data": data,
        "includes": {
            "users": users,
            "media": media,
            "tweets": ref_tweets,
        },
        "meta": {"next_token": "bm_next_1"},
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    # Hard safety net: forbid any accidental live HTTP calls
    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"Live network call forbidden in tests! args={args!r}")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(requests, "request", _forbid_network)

    monkeypatch.setenv("XVP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XVP_AUTH_TOKEN", AUTH_TOKEN)
    monkeypatch.setenv("XVP_DAILY_CAP_USD", "2.00")
    monkeypatch.setenv("XVP_ESSENTIAL_RESERVE_USD", "0.50")
    monkeypatch.setenv("XYZ_POST_TOKEN_SHA256", hashlib.sha256(XYZ_POST_TOKEN.encode()).hexdigest())
    for key in ("BEARER_TOKEN", "API_KEY", "API_SECRET", "ACCESS_TOKEN", "ACCESS_TOKEN_SECRET"):
        monkeypatch.setenv(key, f"synthetic_{key.lower()}")

    # Create synthetic OAuth 2.0 token file so OAuth2 readiness checks see it
    (tmp_path / "oauth2_tokens.json").write_text(
        json.dumps({"access_token": "synthetic-oauth2-token", "refresh_token": "synthetic-refresh"})
    )

    monkeypatch.syspath_prepend(str(VPS_DIR))
    for mod in ("xyz_gate", "main"):
        sys.modules.pop(mod, None)

    main = importlib.import_module("main")
    clock = FakeClock(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(main.time, "time", clock.time)

    fake_tweepy = FakeTweepyClient()
    monkeypatch.setattr(main, "get_v2_client", lambda: fake_tweepy)

    oauth2_calls: list[str] = []
    missing_ids: set[str] = set()

    def fake_oauth2(url: str) -> dict:
        oauth2_calls.append(url)
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/bookmarks"):
            if "expansions" not in qs:
                # Minimal probe response
                return {
                    "data": [
                        {"id": "101", "created_at": "2026-12-16T10:00:00.000Z"},
                        {"id": "102", "created_at": "2026-12-16T09:00:00.000Z"},
                    ],
                    "meta": {"next_token": "bm_min_next"},
                }
            return _sample_x_tweet_payload(["101", "102"])
        if parsed.path == "/2/tweets":
            ids = qs.get("ids", [""])[0].split(",")
            return _sample_x_tweet_payload(ids, missing_ids=missing_ids)
        raise AssertionError(f"Unexpected OAuth2 URL: {url}")

    monkeypatch.setattr(main, "_oauth2_api_request", fake_oauth2)

    client = TestClient(main.app)
    yield SimpleNamespace(
        main=main,
        client=client,
        tweepy=fake_tweepy,
        oauth2_calls=oauth2_calls,
        missing_ids=missing_ids,
        clock=clock,
        tmp_path=tmp_path,
    )

    try:
        main.scheduler.shutdown(wait=False)
    except Exception:
        pass


def auth_headers(token: str = AUTH_TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ── 1. Auth & /xyz mount ──────────────────────────────────────


def test_auth_enforced_on_spend_and_hydrate(env):
    c = env.client
    # No token
    assert c.get("/spend").status_code == 401
    assert c.post("/tweets/hydrate", json={"ids": ["101"]}).status_code == 401
    # Wrong token (including xyz phone token)
    assert c.get("/spend", headers=auth_headers("wrong")).status_code == 401
    assert c.get("/spend", headers=auth_headers(XYZ_POST_TOKEN)).status_code == 401
    assert c.post("/tweets/hydrate", json={"ids": ["101"]}, headers=auth_headers(XYZ_POST_TOKEN)).status_code == 401
    # Valid master token succeeds
    assert c.get("/spend", headers=auth_headers()).status_code == 200
    assert c.post("/tweets/hydrate", json={"ids": ["101"]}, headers=auth_headers()).status_code == 200


def test_xyz_mount_ping_still_works(env):
    c = env.client
    # Valid xyz token reaches /xyz/ping
    r = c.get("/xyz/ping", headers=auth_headers(XYZ_POST_TOKEN))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["dry_run"] is False
    # Master token cannot access /xyz/ping
    assert c.get("/xyz/ping", headers=auth_headers(AUTH_TOKEN)).status_code == 401


# ── 2. /status zero-call default & 10-min cached ?live=1 ──────


def test_status_zero_x_calls_by_default_and_live_cached_10_min(env, monkeypatch):
    c = env.client
    # Default /status makes ZERO X API calls
    r = c.get("/status", headers=auth_headers())
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "ok": True,
        "username": "_welf",
        "user_id": "212963105",
        "oauth2_authorized": True,
        "live": False,
    }
    assert env.tweepy.calls == []
    assert env.oauth2_calls == []

    # Missing env var reports ok=False with ZERO X API calls
    monkeypatch.delenv("API_KEY")
    r_missing = c.get("/status", headers=auth_headers())
    assert r_missing.status_code == 200
    assert r_missing.json()["ok"] is False
    assert "API_KEY" in r_missing.json()["error"]
    assert env.tweepy.calls == []
    monkeypatch.setenv("API_KEY", "synthetic_api_key")

    # /status?live=1 calls get_me() once and caches for 10 min
    r1 = c.get("/status?live=1", headers=auth_headers())
    assert r1.status_code == 200
    assert r1.json()["ok"] is True
    assert r1.json()["live"] is True
    assert r1.json()["cached"] is False
    assert env.tweepy.count("get_me") == 1

    # Second call 5 min later hits cache (ZERO extra get_me calls)
    env.clock.advance(300)
    r2 = c.get("/status?live=1", headers=auth_headers())
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert env.tweepy.count("get_me") == 1

    # After 10 min total, cache expires and probes X again
    env.clock.advance(301)
    r3 = c.get("/status?live=1", headers=auth_headers())
    assert r3.status_code == 200
    assert r3.json()["cached"] is False
    assert env.tweepy.count("get_me") == 2


# ── 3. /bookmarks?minimal=1 & full /bookmarks ─────────────────


def test_bookmarks_minimal_sends_zero_expansions_and_logs_only_posts(env):
    c = env.client
    r = c.get("/bookmarks?minimal=1&max_results=50", headers=auth_headers())
    assert r.status_code == 200
    body = r.json()
    assert body["minimal"] is True
    assert body["next_token"] == "bm_min_next"
    assert body["bookmarks"] == [
        {"id": "101", "created_at": "2026-12-16T10:00:00.000Z"},
        {"id": "102", "created_at": "2026-12-16T09:00:00.000Z"},
    ]

    assert len(env.oauth2_calls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(env.oauth2_calls[0]).query)
    assert qs["max_results"] == ["50"]
    assert qs["tweet.fields"] == ["created_at"]
    assert "expansions" not in qs
    assert "user.fields" not in qs
    assert "media.fields" not in qs

    # Spend ledger recorded 2 posts, 0 users ($0.010)
    spend = c.get("/spend", headers=auth_headers()).json()
    assert spend["posts"] == 2
    assert spend["users"] == 0
    assert spend["writes"] == 0
    assert spend["est_usd"] == pytest.approx(0.010)
    assert spend["by_endpoint"]["/bookmarks?minimal=1"]["posts"] == 2
    assert spend["by_endpoint"]["/bookmarks?minimal=1"]["users"] == 0


def test_bookmarks_full_populates_permanent_tweet_cache_and_tracks_referenced_spend(env):
    c = env.client
    r = c.get("/bookmarks?max_results=10", headers=auth_headers())
    assert r.status_code == 200
    body = r.json()
    assert len(body["bookmarks"]) == 2
    assert body["bookmarks"][0]["text"] == "Full hydrated text for 101"
    assert body["bookmarks"][0]["referenced_tweets"][0]["id"] == "201"
    assert body["bookmarks"][0]["media"][0]["url"] == "https://pbs.twimg.com/101.png"

    # Spend includes 2 primary posts + 1 referenced post (201) = 3 posts, plus 3 users (u_101, u_102, u_ref)
    spend = c.get("/spend", headers=auth_headers()).json()
    assert spend["posts"] == 3
    assert spend["users"] == 3
    assert spend["est_usd"] == pytest.approx(3 * 0.005 + 3 * 0.010)
    assert spend["hydrated_tweets"] == 2

    # Subsequent /tweets/hydrate for those same bookmark IDs makes ZERO X calls!
    calls_before = len(env.oauth2_calls)
    hr = c.post("/tweets/hydrate", json={"ids": ["102", "101"]}, headers=auth_headers())
    assert hr.status_code == 200
    hbody = hr.json()
    assert hbody["cached"] == 2
    assert hbody["fetched"] == 0
    assert [t["id"] for t in hbody["tweets"]] == ["102", "101"]
    assert len(env.oauth2_calls) == calls_before


# ── 4. /tweets/hydrate permanent caching, ordering, missing, chunking ──


def test_hydrate_caches_permanently_and_preserves_order(env):
    c = env.client
    # 1st call with duplicates -> deduped, 1 upstream X call
    r1 = c.post("/tweets/hydrate", json={"ids": ["101", "102", "101"]}, headers=auth_headers())
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["cached"] == 0
    assert b1["fetched"] == 2
    assert b1["missing"] == []
    assert [t["id"] for t in b1["tweets"]] == ["101", "102"]
    assert b1["tweets"][0]["text"] == "Full hydrated text for 101"
    assert b1["tweets"][0]["referenced_tweets"][0]["author_username"] == "ref_author"
    assert len(env.oauth2_calls) == 1

    # 2nd call in reversed order -> ZERO X calls, served from tweet_cache permanently
    env.clock.advance(86400 * 30)  # even 30 days later!
    r2 = c.post("/tweets/hydrate", json={"ids": ["102", "101"]}, headers=auth_headers())
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["cached"] == 2
    assert b2["fetched"] == 0
    assert b2["missing"] == []
    assert [t["id"] for t in b2["tweets"]] == ["102", "101"]
    assert len(env.oauth2_calls) == 1

    # Partial hit + missing tweet ID (deleted on X)
    env.missing_ids.add("999")
    r3 = c.post("/tweets/hydrate", json={"ids": ["101", "103", "999"]}, headers=auth_headers())
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["cached"] == 1
    assert b3["fetched"] == 1
    assert b3["missing"] == ["999"]
    assert [t["id"] for t in b3["tweets"]] == ["101", "103"]
    assert len(env.oauth2_calls) == 2
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(env.oauth2_calls[1]).query)
    assert qs["ids"] == ["103,999"]

    # refresh=True bypasses tweet_cache
    r4 = c.post("/tweets/hydrate", json={"ids": ["101"], "refresh": True}, headers=auth_headers())
    assert r4.status_code == 200
    assert r4.json()["cached"] == 0
    assert r4.json()["fetched"] == 1
    assert len(env.oauth2_calls) == 3


def test_hydrate_validation_and_chunking(env, monkeypatch):
    c = env.client
    # Non-numeric ID rejected
    assert c.post("/tweets/hydrate", json={"ids": ["abc"]}, headers=auth_headers()).status_code == 400
    # > 500 IDs rejected
    too_many = [str(i) for i in range(1, 502)]
    assert c.post("/tweets/hydrate", json={"ids": too_many}, headers=auth_headers()).status_code == 400
    assert env.oauth2_calls == []

    # 120 IDs chunked into 100 + 20 (raise daily cap so both chunks pass)
    monkeypatch.setattr(env.main, "DAILY_CAP_USD", 10.0)
    ids_120 = [str(1000 + i) for i in range(120)]
    r = c.post("/tweets/hydrate", json={"ids": ids_120}, headers=auth_headers())
    assert r.status_code == 200
    assert r.json()["fetched"] == 120
    assert len(env.oauth2_calls) == 2


# ── 5. Spend UTC-day deduplication ────────────────────────────


def test_spend_dedupe_same_utc_day_bills_once(env):
    c = env.client
    # First minimal probe fetches 101, 102 -> bills 2 posts ($0.010)
    assert c.get("/bookmarks?minimal=1&max_results=10", headers=auth_headers()).status_code == 200
    s1 = c.get("/spend", headers=auth_headers()).json()
    assert s1["posts"] == 2
    assert s1["est_usd"] == pytest.approx(0.010)

    # Repeating minimal probe on SAME UTC day bills 0 new posts ($0.000 delta)
    assert c.get("/bookmarks?minimal=1&max_results=10", headers=auth_headers()).status_code == 200
    s2 = c.get("/spend", headers=auth_headers()).json()
    assert s2["posts"] == 2
    assert s2["est_usd"] == pytest.approx(0.010)
    assert s2["by_endpoint"]["/bookmarks?minimal=1"]["calls"] == 2

    # Hydrating 101, 102 on SAME UTC day only bills the NEW referenced post (201) + 3 new users!
    assert c.post("/tweets/hydrate", json={"ids": ["101", "102"]}, headers=auth_headers()).status_code == 200
    s3 = c.get("/spend", headers=auth_headers()).json()
    assert s3["posts"] == 3  # 101, 102 already seen; only 201 is new!
    assert s3["users"] == 3  # u_101, u_102, u_ref
    assert s3["est_usd"] == pytest.approx(3 * 0.005 + 3 * 0.010)

    # On NEXT UTC day, same resource IDs bill fresh
    env.clock.advance(86400)
    res_next_day = env.main.record_spend("/bookmarks?minimal=1", post_ids=["101", "102"])
    assert res_next_day["posts_new"] == 2
    assert res_next_day["est_usd"] == pytest.approx(0.010)


# ── 6. Daily cap & essential reserve enforcement ──────────────


def test_daily_cap_and_essential_reserve(env, monkeypatch):
    c = env.client
    monkeypatch.setattr(env.main, "DAILY_CAP_USD", 2.00)
    monkeypatch.setattr(env.main, "ESSENTIAL_RESERVE_USD", 0.50)

    # Seed $1.45 of spend today -> remaining is $0.55 (just above $0.50 reserve)
    # Non-essential /search (count=10 => est $0.15) would drop remaining to $0.40 < $0.50 -> 429!
    today = env.main._utc_day()
    with env.main.get_cache_db() as db:
        db.execute(
            "INSERT INTO spend_log (ts, utc_day, endpoint, posts_new, users_new, writes, est_usd, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (env.clock.time(), today, "/search", 100, 95, 0, 1.45, "seed"),
        )

    r_search = c.get("/search?q=agents&count=10", headers=auth_headers())
    assert r_search.status_code == 429
    detail = r_search.json()["detail"]
    assert detail["error"] == "daily_spend_cap_reached"
    assert detail["essential"] is False
    assert env.tweepy.count("search_recent_tweets") == 0

    # Meanwhile essential /bookmarks?minimal=1 STILL SUCCEEDS using the essential reserve!
    r_bm = c.get("/bookmarks?minimal=1&max_results=50", headers=auth_headers())
    assert r_bm.status_code == 200
    assert len(env.oauth2_calls) == 1

    # Essential /tweets?since_id=5000 ALSO SUCCEEDS!
    r_tw = c.get("/tweets?count=10&since_id=5000", headers=auth_headers())
    assert r_tw.status_code == 200
    assert env.tweepy.count("get_users_tweets") == 1

    # Essential /post ALSO SUCCEEDS!
    r_post = c.post("/post", json={"tweets": [{"text": "shipping guardrails"}]}, headers=auth_headers())
    assert r_post.status_code == 200
    assert r_post.json()["url"] == "https://x.com/_welf/status/99001"
    assert env.tweepy.count("get_me") == 0

    # Push spend to full cap ($2.00) -> even essential calls are hard-blocked with 429!
    with env.main.get_cache_db() as db:
        db.execute(
            "INSERT INTO spend_log (ts, utc_day, endpoint, posts_new, users_new, writes, est_usd, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (env.clock.time(), today, "/bookmarks?minimal=1", 100, 0, 0, 0.55, "fill-cap"),
        )

    r_bm_blocked = c.get("/bookmarks?minimal=1&max_results=10", headers=auth_headers())
    assert r_bm_blocked.status_code == 429
    assert r_bm_blocked.json()["detail"]["error"] == "daily_spend_cap_reached"
    assert r_bm_blocked.json()["detail"]["essential"] is True
    assert len(env.oauth2_calls) == 1  # ZERO extra upstream X call!

    r_post_blocked = c.post("/post", json={"tweets": [{"text": "blocked"}]}, headers=auth_headers())
    assert r_post_blocked.status_code == 429
    assert env.tweepy.count("create_tweet") == 1


# ── 7. /timeline disabled by default ──────────────────────────


def test_timeline_disabled_without_opt_in_header(env):
    c = env.client
    r = c.get("/timeline", headers=auth_headers())
    assert r.status_code == 403
    assert r.json()["detail"]["error"] == "timeline_disabled"
    assert env.tweepy.calls == []

    # With X-Allow-Timeline: 1 it succeeds, with ZERO get_me() calls
    r_ok = c.get("/timeline?max=10", headers={**auth_headers(), "X-Allow-Timeline": "1"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["username"] == "_welf"
    assert len(body["items"]) == 1
    assert env.tweepy.count("get_home_timeline") == 1
    assert env.tweepy.count("get_me") == 0


# ── 8. /tweets: no get_me, since_id, note_tweet, clamping, cache ──


def test_tweets_no_get_me_note_tweet_since_id_and_cache(env):
    c = env.client
    # count=2 gets clamped to 5 (X API minimum for /2/users/:id/tweets)
    r1 = c.get("/tweets?count=2", headers=auth_headers())
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["username"] == "_welf"
    assert b1["next_token"] == "tok_next_tweets"
    assert b1["newest_id"] == "5001"
    # Full note_tweet text used instead of truncated text
    assert b1["tweets"][0]["text"] == "Full long-form note_tweet text beyond 280 chars"
    assert b1["tweets"][0]["urls"][0]["expanded_url"] == "https://welf.co/post"
    assert b1["tweets"][0]["lang"] == "en"
    assert b1["tweets"][0]["referenced_tweets"] == [{"type": "quoted", "id": "4999"}]
    assert b1["tweets"][1]["text"] == "Regular short post"

    # ZERO get_me() calls; direct X_USER_ID; NO author_id expansion
    assert env.tweepy.count("get_me") == 0
    assert env.tweepy.count("get_users_tweets") == 1
    _, args, kwargs = env.tweepy.calls[0]
    assert args[0] == "212963105"
    assert kwargs["max_results"] == 5
    assert "note_tweet" in kwargs["tweet_fields"]
    assert "lang" in kwargs["tweet_fields"]
    assert "referenced_tweets" in kwargs["tweet_fields"]
    assert "author_id" not in kwargs["expansions"]

    # 2nd identical default call hits 15-min cache (ZERO extra X calls)
    env.clock.advance(600)
    r2 = c.get("/tweets?count=2", headers=auth_headers())
    assert r2.status_code == 200
    assert env.tweepy.count("get_users_tweets") == 1

    # ?refresh=1 forces upstream fetch
    r3 = c.get("/tweets?count=2&refresh=1", headers=auth_headers())
    assert r3.status_code == 200
    assert env.tweepy.count("get_users_tweets") == 2

    # ?since_id=... bypasses cache and forwards since_id + pagination_token
    r4 = c.get("/tweets?count=20&since_id=5000&pagination_token=pg1", headers=auth_headers())
    assert r4.status_code == 200
    assert env.tweepy.count("get_users_tweets") == 3
    _, _, kw4 = env.tweepy.calls[-1]
    assert kw4["since_id"] == "5000"
    assert kw4["pagination_token"] == "pg1"


# ── 9. /stats 30-min cache, /activity & /search 15-min cache ──


def test_stats_cached_30_min(env):
    c = env.client
    r1 = c.get("/stats", headers=auth_headers())
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["followers"] == 4200
    assert b1["recent_metrics"]["tweets_sampled"] == 2
    assert env.tweepy.count("get_me") == 1
    assert env.tweepy.count("get_users_tweets") == 1

    # 20 min later -> still cached (ZERO X calls)
    env.clock.advance(1200)
    r2 = c.get("/stats", headers=auth_headers())
    assert r2.status_code == 200
    assert r2.json()["followers"] == 4200
    assert env.tweepy.count("get_me") == 1
    assert env.tweepy.count("get_users_tweets") == 1

    # 11 more min (31 min total) -> expires and refreshes
    env.clock.advance(660)
    r3 = c.get("/stats", headers=auth_headers())
    assert r3.status_code == 200
    assert env.tweepy.count("get_me") == 2
    assert env.tweepy.count("get_users_tweets") == 2


def test_activity_and_search_cached_15_min_and_activity_skips_get_me(env):
    c = env.client
    # /activity
    ra1 = c.get("/activity?count=20", headers=auth_headers())
    assert ra1.status_code == 200
    assert ra1.json()["username"] == "_welf"
    assert ra1.json()["mentions"][0]["author_username"] == "alice"
    assert env.tweepy.count("get_me") == 0
    assert env.tweepy.count("get_users_mentions") == 1

    env.clock.advance(600)
    ra2 = c.get("/activity?count=20", headers=auth_headers())
    assert ra2.status_code == 200
    assert env.tweepy.count("get_users_mentions") == 1

    # /search
    rs1 = c.get("/search?q=agents&count=25", headers=auth_headers())
    assert rs1.status_code == 200
    assert rs1.json()["tweets"][0]["author_username"] == "bob"
    assert env.tweepy.count("search_recent_tweets") == 1

    env.clock.advance(600)
    rs2 = c.get("/search?q=agents&count=25", headers=auth_headers())
    assert rs2.status_code == 200
    assert env.tweepy.count("search_recent_tweets") == 1

    # ?refresh=1 busts search cache
    rs3 = c.get("/search?q=agents&count=25&refresh=1", headers=auth_headers())
    assert rs3.status_code == 200
    assert env.tweepy.count("search_recent_tweets") == 2


# ── 10. /spend summary (today + 30-day + cache counts) ────────


def test_spend_endpoint_summary_and_30_day_window(env):
    c = env.client
    # Perform a few operations
    assert c.post("/tweets/hydrate", json={"ids": ["101", "102"]}, headers=auth_headers()).status_code == 200
    assert c.get("/stats", headers=auth_headers()).status_code == 200
    assert c.post("/post", json={"tweets": [{"text": "hello world"}]}, headers=auth_headers()).status_code == 200

    # Insert one historical row 10 days ago and one expired row 45 days ago
    today_dt = datetime.fromtimestamp(env.clock.time(), tz=timezone.utc)
    day_10d_ago = (today_dt - timedelta(days=10)).strftime("%Y-%m-%d")
    day_45d_ago = (today_dt - timedelta(days=45)).strftime("%Y-%m-%d")
    with env.main.get_cache_db() as db:
        db.execute(
            "INSERT INTO spend_log (ts, utc_day, endpoint, posts_new, users_new, writes, est_usd, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (env.clock.time() - 10 * 86400, day_10d_ago, "/search", 20, 5, 0, 0.15, "recent-hist"),
        )
        db.execute(
            "INSERT INTO spend_log (ts, utc_day, endpoint, posts_new, users_new, writes, est_usd, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (env.clock.time() - 45 * 86400, day_45d_ago, "/search", 100, 50, 0, 1.00, "too-old"),
        )

    calls_before = len(env.tweepy.calls) + len(env.oauth2_calls)
    r = c.get("/spend", headers=auth_headers())
    assert r.status_code == 200
    # /spend makes ZERO X API calls
    assert len(env.tweepy.calls) + len(env.oauth2_calls) == calls_before

    s = r.json()
    # Today:
    # - hydrate: 3 posts (101, 102, 201) + 3 users (u_101, u_102, u_ref) = $0.045
    # - stats: 2 posts (5001, 5002) + 1 user (212963105) = $0.020
    # - post: 1 write = $0.015
    # Total today = 5 posts, 4 users, 1 write = $0.080
    assert s["posts"] == 5
    assert s["users"] == 4
    assert s["writes"] == 1
    assert s["est_usd"] == pytest.approx(0.080)
    assert s["cap_usd"] == pytest.approx(2.00)
    assert s["essential_reserve_usd"] == pytest.approx(0.50)
    assert s["remaining_usd"] == pytest.approx(1.920)
    assert set(s["by_endpoint"].keys()) == {"/tweets/hydrate", "/stats", "/post"}

    # 30-day totals include 10d-ago row ($0.15) but exclude 45d-ago row ($1.00)
    assert s["last_30_days"]["posts"] == 25
    assert s["last_30_days"]["users"] == 9
    assert s["last_30_days"]["writes"] == 1
    assert s["last_30_days"]["est_usd"] == pytest.approx(0.230)

    # Cache counts: 2 hydrated tweets in tweet_cache; stats row was invalidated by /post -> 0 resp_cache rows
    assert s["hydrated_tweets"] == 2
    assert s["response_cache_rows"] == 0
    assert s["cache"] == {"hydrated_tweets": 2, "response_cache_rows": 0}


# ── 11. Security regression tests ─────────────────────────────


def test_post_and_schedule_reject_media_paths_outside_upload_dir(env, monkeypatch):
    c = env.client
    upload_dir = env.main.UPLOAD_DIR
    outside = env.tmp_path / "secret.png"
    outside.write_bytes(b"secret-bytes")

    sibling_dir = env.tmp_path / "uploads_evil"
    sibling_dir.mkdir()
    sibling_file = sibling_dir / "x.png"
    sibling_file.write_bytes(b"sibling-bytes")

    symlink_escape = upload_dir / "escape.png"
    symlink_escape.symlink_to(outside)

    uploaded_paths: list[str] = []

    class FakeV1:
        def media_upload(self, path):
            uploaded_paths.append(path)
            return SimpleNamespace(media_id="media_123")

    monkeypatch.setattr(env.main, "get_v1_api", lambda: FakeV1())

    for bad_path in (
        str(outside),
        str(sibling_file),
        str(symlink_escape),
        str(upload_dir),
        f"{upload_dir}/ok.png\x00.jpg",
        "",
    ):
        r = c.post(
            "/post",
            json={"tweets": [{"text": "hi", "media_paths": [bad_path]}]},
            headers=auth_headers(),
        )
        assert r.status_code == 400, f"expected 400 for {bad_path!r}, got {r.status_code}"

        rs = c.post(
            "/schedule",
            json={
                "tweets": [{"text": "hi", "media_paths": [bad_path]}],
                "scheduled_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            },
            headers=auth_headers(),
        )
        assert rs.status_code == 400, f"expected 400 on /schedule for {bad_path!r}, got {rs.status_code}"

    # Non-string path rejected by helper
    with pytest.raises(env.main.HTTPException) as exc_info:
        env.main._resolve_upload_path(123)
    assert exc_info.value.status_code == 400

    # Thread with valid first tweet and invalid second tweet must reject before posting anything
    r_thread = c.post(
        "/post",
        json={"tweets": [{"text": "t1"}, {"text": "t2", "media_paths": [str(outside)]}]},
        headers=auth_headers(),
    )
    assert r_thread.status_code == 400
    assert env.tweepy.count("create_tweet") == 0
    assert uploaded_paths == []

    # Valid file inside UPLOAD_DIR succeeds and passes canonical resolved path
    valid_file = upload_dir / "valid.png"
    valid_file.write_bytes(b"png-bytes")
    r_ok = c.post(
        "/post",
        json={"tweets": [{"text": "ok post", "media_paths": [str(valid_file)]}]},
        headers=auth_headers(),
    )
    assert r_ok.status_code == 200
    assert uploaded_paths == [str(valid_file.resolve())]
    assert env.tweepy.count("create_tweet") == 1


def test_constant_time_token_and_oauth_state_comparisons(env, monkeypatch):
    import hmac

    c = env.client
    calls: list[tuple] = []
    real_compare = hmac.compare_digest

    def spy_compare(a, b):
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(env.main.hmac, "compare_digest", spy_compare)

    # Non-ASCII bearer token returns 401 cleanly (no TypeError -> 500)
    fake_req = SimpleNamespace(
        url=SimpleNamespace(path="/status"),
        headers={"Authorization": "Bearer t\u00e9st"},
    )
    with pytest.raises(env.main.HTTPException) as exc_info:
        env.main.verify_token(fake_req)
    assert exc_info.value.status_code == 401
    assert len(calls) >= 1

    # HTTP wrong token returns 401 via compare_digest
    before_http = len(calls)
    assert c.get("/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert len(calls) == before_http + 1

    # Valid token passes via compare_digest
    r_ok = c.get("/status", headers=auth_headers())
    assert r_ok.status_code == 200

    # OAuth callback rejects empty stored state and non-ASCII state safely
    env.main._pkce_state.clear()
    r_empty = c.get("/auth/callback?code=abc&state=")
    assert r_empty.status_code == 400

    env.main._pkce_state["state"] = ""
    r_empty_stored = c.get("/auth/callback?code=abc&state=")
    assert r_empty_stored.status_code == 400

    env.main._pkce_state["state"] = "expected-state"
    before = len(calls)
    r_uni_state = c.get("/auth/callback?code=abc&state=st%C3%A4te")
    assert r_uni_state.status_code == 400
    assert len(calls) == before + 1

    # Helper handles non-str inputs
    assert env.main._constant_time_eq(None, "abc") is False
    assert env.main._constant_time_eq("abc", 123) is False


def test_tweet_id_validation_on_write_routes(env, monkeypatch):
    c = env.client
    write_calls: list[tuple[str, str]] = []
    for method in ("like", "unlike", "retweet", "unretweet", "delete_tweet"):
        monkeypatch.setattr(
            env.tweepy,
            method,
            lambda tid, *a, _m=method, **kw: write_calls.append((_m, tid)),
            raising=False,
        )

    bad_ids = ["abc", "123abc", "123%0A", "1" * 31]
    routes = [
        ("POST", "/tweet/{}/like"),
        ("DELETE", "/tweet/{}/like"),
        ("POST", "/tweet/{}/retweet"),
        ("DELETE", "/tweet/{}/retweet"),
        ("DELETE", "/tweet/{}"),
    ]
    for bad in bad_ids:
        for method, tmpl in routes:
            r = c.request(method, tmpl.format(bad), headers=auth_headers())
            assert r.status_code == 400, f"{method} {tmpl.format(bad)} returned {r.status_code}"
    assert write_calls == []

    for method, tmpl in routes:
        r = c.request(method, tmpl.format("123456"), headers=auth_headers())
        assert r.status_code == 200
    assert write_calls == [
        ("like", "123456"),
        ("unlike", "123456"),
        ("retweet", "123456"),
        ("unretweet", "123456"),
        ("delete_tweet", "123456"),
    ]


def test_upload_extension_allowlist(env):
    c = env.client
    for bad_name in ("evil.html", "xss.svg", "payload.exe", "blob.bin", "noext"):
        r = c.post(
            "/upload",
            files={"file": (bad_name, b"data", "application/octet-stream")},
            headers=auth_headers(),
        )
        assert r.status_code == 400, f"expected 400 for {bad_name}, got {r.status_code}"

    for good_name, expected_ext in (
        ("pic.JPG", ".jpg"),
        ("img.png", ".png"),
        ("anim.gif", ".gif"),
        ("photo.webp", ".webp"),
        ("clip.mp4", ".mp4"),
        ("vid.mov", ".mov"),
        ("shot.jpeg", ".jpeg"),
    ):
        r = c.post(
            "/upload",
            files={"file": (good_name, b"media-bytes", "application/octet-stream")},
            headers=auth_headers(),
        )
        assert r.status_code == 200, f"expected 200 for {good_name}, got {r.status_code}"
        p = Path(r.json()["path"])
        assert p.suffix == expected_ext
        assert p.resolve().is_relative_to(env.main.UPLOAD_DIR.resolve())


def test_main_defaults_to_loopback_host():
    src = (VPS_DIR / "main.py").read_text()
    assert 'uvicorn.run(app, host="127.0.0.1", port=8142)' in src
    assert 'host="0.0.0.0"' not in src
