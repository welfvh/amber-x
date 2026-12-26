"""Failure paths of vps/main.py: spend guards, X errors, schedule, OAuth tokens.

Offline: reuses the `env` fixture of test_main.py, which forbids live calls.
"""

import io
import json
import stat
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
import tweepy
from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent

from test_main import auth_headers, env  # noqa: F401  (env is a fixture)


def x_rate_limit():
    response = SimpleNamespace(status_code=429, reason="Too Many Requests", json=lambda: {})
    return tweepy.TooManyRequests(response)


def writer(env, *outcomes):
    """A create_tweet that yields each outcome in turn: an id, or an exception."""
    queue = list(outcomes)
    calls = []

    def create_tweet(**kwargs):
        calls.append(kwargs)
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(data={"id": outcome})

    env.tweepy.create_tweet = create_tweet
    return calls


def post(env, *texts):
    return env.client.post("/post", json={"tweets": [{"text": t} for t in texts]}, headers=auth_headers())


def broken(*_args, **_kwargs):
    raise RuntimeError("database is locked")


# ── spend limits ─────────────────────────────────────────────


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "-1", "", "two dollars"])
def test_unusable_spend_limit_falls_back_to_default(env, monkeypatch, raw):
    monkeypatch.setenv("XVP_DAILY_CAP_USD", raw)
    assert env.main._env_usd("XVP_DAILY_CAP_USD", 2.0) == 2.0


def test_usable_spend_limit_is_kept(env, monkeypatch):
    monkeypatch.setenv("XVP_DAILY_CAP_USD", "0")
    assert env.main._env_usd("XVP_DAILY_CAP_USD", 2.0) == 0.0


def test_parallel_posts_cannot_pass_the_cap_together(env, monkeypatch):
    monkeypatch.setattr(env.main, "DAILY_CAP_USD", env.main.PRICE_WRITE)  # room for one post
    inside, release = threading.Event(), threading.Event()

    def create_tweet(**_kwargs):
        inside.set()
        assert release.wait(5)
        return SimpleNamespace(data={"id": "1"})

    env.tweepy.create_tweet = create_tweet
    first = {}
    thread = threading.Thread(target=lambda: first.update(r=post(env, "one")))
    thread.start()
    try:
        assert inside.wait(5)
        second = post(env, "two")
    finally:
        release.set()
        thread.join(5)
    assert second.status_code == 429
    assert second.json()["detail"]["error"] == "daily_spend_cap_reached"
    assert first["r"].status_code == 200
    assert env.main._reserved == {}


def test_failed_call_releases_its_reservation(env, monkeypatch):
    monkeypatch.setattr(env.main, "DAILY_CAP_USD", env.main.PRICE_WRITE)
    writer(env, RuntimeError("boom"), "2")
    assert post(env, "one").status_code == 500
    assert env.main._reserved == {}
    assert post(env, "one").status_code == 200


def test_second_chunk_does_not_count_its_own_reservation_twice(env, monkeypatch):
    # The first page reserves the whole cap. Its actual charge leaves room for page two.
    main = env.main
    monkeypatch.setattr(main, "DAILY_CAP_USD", 100 * main.HYDRATE_MAX_USD_PER_ID)
    ids = [str(i) for i in range(1000, 1101)]
    r = env.client.post("/tweets/hydrate", json={"ids": ids}, headers=auth_headers())
    assert r.status_code == 200
    assert r.json()["fetched"] == 101


# ── X errors and failures after a successful write ───────────


@pytest.mark.parametrize(
    "method, path, client_method",
    [
        ("post", "/tweet/1/like", "like"),
        ("delete", "/tweet/1/like", "unlike"),
        ("post", "/tweet/1/retweet", "retweet"),
        ("delete", "/tweet/1/retweet", "unretweet"),
        ("delete", "/tweet/1", "delete_tweet"),
        ("get", "/search?q=eink", "search_recent_tweets"),
        ("get", "/activity", "get_users_mentions"),
        ("get", "/tweets", "get_users_tweets"),
        ("get", "/stats", "get_me"),
    ],
)
def test_x_rate_limit_stays_429(env, method, path, client_method):
    def limited(*_a, **_k):
        raise x_rate_limit()

    setattr(env.tweepy, client_method, limited)
    assert getattr(env.client, method)(path, headers=auth_headers()).status_code == 429
    assert env.main._reserved == {}


def test_x_rate_limit_on_post_stays_429(env):
    writer(env, x_rate_limit())
    assert post(env, "one").status_code == 429


@pytest.mark.parametrize("method, path, client_method", [
    ("post", "/tweet/1/like", "like"),
    ("delete", "/tweet/1", "delete_tweet"),
])
def test_ledger_failure_does_not_fail_an_accepted_write(env, monkeypatch, method, path, client_method):
    setattr(env.tweepy, client_method, lambda *a, **k: None)
    monkeypatch.setattr(env.main, "record_spend", broken)
    assert getattr(env.client, method)(path, headers=auth_headers()).status_code == 200


def test_post_succeeds_when_ledger_and_cache_fail_afterwards(env, monkeypatch):
    calls = writer(env, "1", "2")
    monkeypatch.setattr(env.main, "record_spend", broken)
    real_db = env.main.get_cache_db
    reads = iter([real_db])  # the budget check works, later cache use does not
    monkeypatch.setattr(env.main, "get_cache_db", lambda: next(reads, broken)())
    r = post(env, "one", "two")
    assert r.status_code == 200
    assert r.json()["id"] == "1"
    assert len(calls) == 2


@pytest.mark.parametrize("fallback_available", [True, False])
def test_failed_ledger_insert_cannot_free_up_an_accepted_write(env, monkeypatch, fallback_available):
    main = env.main
    monkeypatch.setattr(main, "DAILY_CAP_USD", main.PRICE_WRITE)
    calls = writer(env, "1", "2")
    with main.get_cache_db() as db:
        db.execute("""CREATE TRIGGER reject_charge BEFORE INSERT ON spend_log
                      BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END""")

        if not fallback_available:
            db.execute("""CREATE TRIGGER reject_hold BEFORE INSERT ON spend_holds
                          BEGIN SELECT RAISE(ABORT, 'read only'); END""")

    assert post(env, "accepted").status_code == 200
    with main.get_cache_db() as db:
        assert db.execute("SELECT COUNT(*) FROM spend_holds").fetchone()[0] == int(fallback_available)
    assert post(env, "over cap").status_code == 429
    assert len(calls) == 1
    summary = env.client.get("/spend", headers=auth_headers()).json()
    assert summary["held_usd"] == main.PRICE_WRITE
    assert summary["remaining_usd"] == 0
    env.clock.advance(86400)
    assert post(env, "tomorrow").status_code == 200


def test_failed_read_ledger_holds_expanded_response_charge(env, monkeypatch):
    monkeypatch.setattr(env.main, "record_spend", broken)
    response = env.client.post("/tweets/hydrate", json={"ids": ["101"]}, headers=auth_headers())
    assert response.status_code == 200
    assert env.main._today_spent_usd() == pytest.approx(0.030)


def test_partial_thread_names_what_is_already_public(env):
    writer(env, "111", x_rate_limit())
    r = post(env, "one", "two", "three")
    assert r.status_code == 429
    detail = r.json()["detail"]
    assert "1 of 3" in detail
    assert "https://x.com/_welf/status/111" in detail


def test_thread_that_posted_nothing_reports_only_the_cause(env):
    writer(env, RuntimeError("boom"))
    r = post(env, "one", "two")
    assert r.status_code == 500
    assert r.json()["detail"] == "boom"


def test_stats_bills_the_profile_read_when_the_timeline_read_fails(env, monkeypatch):
    def fail(*_a, **_k):
        raise RuntimeError("boom")

    env.tweepy.get_users_tweets = fail
    assert env.client.get("/stats", headers=auth_headers()).status_code == 500
    spent = env.client.get("/spend", headers=auth_headers()).json()
    assert spent["users"] == 1
    assert spent["est_usd"] == env.main.PRICE_USER


# ── schedule ─────────────────────────────────────────────────


def schedule(env, when):
    body = {"tweets": [{"text": "later"}], "scheduled_at": when}
    return env.client.post("/schedule", json=body, headers=auth_headers())


def queue(env):
    return env.client.get("/queue", headers=auth_headers()).json()["items"]


@pytest.mark.parametrize("when", ["tomorrow", "", "2099-01-01T09:00:00", "2000-01-01T00:00:00+00:00"])
def test_unusable_schedule_time_is_a_400_and_stores_nothing(env, when):
    assert schedule(env, when).status_code == 400
    assert queue(env) == []


def test_scheduled_job_may_run_late(env):
    r = schedule(env, "2099-01-01T09:00:00Z")
    assert r.status_code == 200
    job = env.main.scheduler.get_job(f"xvp_{r.json()['id']}")
    assert job.misfire_grace_time == env.main.SCHEDULE_GRACE_S
    assert env.main.scheduler.running


def test_missed_job_is_marked_failed(env):
    sid = schedule(env, "2099-01-01T09:00:00Z").json()["id"]
    job = env.main.scheduler.get_job(f"xvp_{sid}")
    env.main.scheduler._dispatch_event(
        JobExecutionEvent(EVENT_JOB_MISSED, job.id, "default", job.next_run_time)
    )
    [item] = queue(env)
    assert item["status"] == "failed"
    assert "not posted" in item["error"]


def test_claimed_job_rejects_cancellation_and_duplicate_worker(env):
    sid = schedule(env, "2099-01-01T09:00:00Z").json()["id"]
    job = env.main.scheduler.get_job(f"xvp_{sid}")
    inside, release = threading.Event(), threading.Event()
    calls = []

    def paused_write(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            inside.set()
            assert release.wait(5)
        return SimpleNamespace(data={"id": "1"})

    env.tweepy.create_tweet = paused_write
    worker = threading.Thread(target=job.func, args=job.args)
    worker.start()
    try:
        assert inside.wait(5)
        response = env.client.delete(f"/queue/{sid}", headers=auth_headers())
        assert response.status_code == 400
        assert queue(env)[0]["status"] == "posting"
        job.func(*job.args)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert len(calls) == 1
    assert queue(env)[0]["status"] == "posted"


def test_cancelled_or_finished_schedule_is_never_posted(env):
    calls = writer(env, "1", "2")
    sid = schedule(env, "2099-01-01T09:00:00Z").json()["id"]
    tweets = json.dumps([{"text": "later"}])

    env.main.execute_scheduled_post(sid, tweets)
    env.main.execute_scheduled_post(sid, tweets)  # a second run of the same job
    assert len(calls) == 1
    assert queue(env)[0]["status"] == "posted"

    other = schedule(env, "2099-01-02T09:00:00Z").json()["id"]
    assert env.client.delete(f"/queue/{other}", headers=auth_headers()).status_code == 200
    env.main.execute_scheduled_post(other, tweets)
    assert len(calls) == 1


# ── OAuth 2.0 tokens ─────────────────────────────────────────


class Answer:
    def __init__(self, body):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self):
        return self.body


def http_error(code):
    return urllib.error.HTTPError("https://api.twitter.com", code, "x", {}, io.BytesIO(b"{}"))


def fake_urlopen(monkeypatch, handler):
    def urlopen(req, timeout=None):
        assert timeout, "every X call needs a timeout"
        result = handler(req)
        if isinstance(result, Exception):
            raise result
        return Answer(result)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def expired_then_ok(refresh_answer):
    def handler(req):
        if req.full_url.endswith("/oauth2/token"):
            return refresh_answer
        if req.get_header("Authorization") == "Bearer synthetic-oauth2-token":
            return http_error(401)
        return {"data": []}

    return handler


@pytest.mark.parametrize("content", ["", "{", "[]", '"token"', "{}", '{"access_token": ""}'])
def test_unusable_token_file_means_not_authorized(env, content):
    env.main.OAUTH2_TOKEN_FILE.write_text(content)
    r = env.client.get("/auth/status", headers=auth_headers())
    assert r.json() == {"authorized": False}


def test_tokens_are_saved_owner_only_and_leave_no_temp_file(env):
    env.main.OAUTH2_TOKEN_FILE.unlink()
    env.main._save_oauth2_tokens({"access_token": "a"})
    assert stat.S_IMODE(env.main.OAUTH2_TOKEN_FILE.stat().st_mode) == 0o600
    assert not list(env.tmp_path.glob("*.tmp"))


def test_refresh_keeps_the_old_refresh_token_if_x_sends_none(env, monkeypatch):
    fake_urlopen(monkeypatch, expired_then_ok({"access_token": "new"}))
    assert env.real_oauth2_request("https://api.twitter.com/2/x") == {"data": []}
    saved = env.main._load_oauth2_tokens()
    assert (saved["access_token"], saved["refresh_token"]) == ("new", "synthetic-refresh")


def test_stale_caller_reuses_a_refresh_that_already_happened(env, monkeypatch):
    env.main._save_oauth2_tokens({"access_token": "fresh", "refresh_token": "r2"})
    fake_urlopen(monkeypatch, lambda req: AssertionError("must not refresh again"))
    stale = {"access_token": "old", "refresh_token": "r1"}
    assert env.main._refresh_once(stale)["access_token"] == "fresh"


@pytest.mark.parametrize("failure", [urllib.error.URLError("down"), TimeoutError(), b"<html>"])
def test_unreachable_or_unreadable_x_is_a_502(env, monkeypatch, failure):
    fake_urlopen(monkeypatch, lambda req: failure)
    with pytest.raises(env.main.HTTPException) as raised:
        env.real_oauth2_request("https://api.twitter.com/2/x")
    assert raised.value.status_code == 502


def test_refresh_answer_without_access_token_is_a_502_and_keeps_tokens(env, monkeypatch):
    fake_urlopen(monkeypatch, expired_then_ok({"error": "invalid_grant"}))
    with pytest.raises(env.main.HTTPException) as raised:
        env.real_oauth2_request("https://api.twitter.com/2/x")
    assert raised.value.status_code == 502
    assert env.main._load_oauth2_tokens()["refresh_token"] == "synthetic-refresh"


def test_x_http_status_reaches_the_caller(env, monkeypatch):
    fake_urlopen(monkeypatch, lambda req: http_error(429))
    with pytest.raises(urllib.error.HTTPError) as raised:
        env.real_oauth2_request("https://api.twitter.com/2/x")
    assert raised.value.code == 429
