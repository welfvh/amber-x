"""Offline spend and cache regressions for both expanded OAuth reads."""

import urllib.parse

import pytest

from test_main import auth_headers, env  # noqa: F401


def expanded_read(env, endpoint):
    if endpoint == "/bookmarks":
        return env.client.get("/bookmarks?max_results=2", headers=auth_headers())
    return env.client.post(endpoint, json={"ids": ["101"]}, headers=auth_headers())


@pytest.mark.parametrize("endpoint", ["/tweets/hydrate", "/bookmarks"])
def test_expanded_reads_require_room_for_references(env, monkeypatch, endpoint):
    # Even one primary can bring a reply parent, quote and repost, each with an author.
    monkeypatch.setattr(env.main, "DAILY_CAP_USD", 0.045)
    response = expanded_read(env, endpoint)
    assert response.status_code == 429
    assert response.json()["detail"]["estimated_usd"] == pytest.approx(0.060)
    assert env.oauth2_calls == []


@pytest.mark.parametrize("endpoint, charge", [("/tweets/hydrate", 0.030), ("/bookmarks", 0.045)])
def test_expanded_reads_settle_before_cache_write(env, monkeypatch, endpoint, charge):
    def broken_cache(_items):
        raise RuntimeError("cache unavailable")

    monkeypatch.setattr(env.main, "_tweet_cache_put_many", broken_cache)
    with pytest.raises(RuntimeError, match="cache unavailable"):
        expanded_read(env, endpoint)
    assert env.main._today_spent_usd() == pytest.approx(charge)
    assert env.main._reserved == {}


def test_default_bookmark_page_fits_daily_cap(env):
    response = env.client.get("/bookmarks", headers=auth_headers())
    assert response.status_code == 200
    query = urllib.parse.parse_qs(urllib.parse.urlparse(env.oauth2_calls[0]).query)
    assert query["max_results"] == ["33"]
    assert response.json()["next_token"] == "bm_next_1"


def test_hydration_sizes_each_chunk_against_remaining_budget(env, monkeypatch):
    # Two worst-case reads fit. Their actual cost leaves enough for a third.
    monkeypatch.setattr(env.main, "DAILY_CAP_USD", 0.12)
    ids = ["101", "102", "103"]
    response = env.client.post("/tweets/hydrate", json={"ids": ids}, headers=auth_headers())
    assert response.status_code == 200
    assert [tweet["id"] for tweet in response.json()["tweets"]] == ids
    queries = [urllib.parse.parse_qs(urllib.parse.urlparse(url).query) for url in env.oauth2_calls]
    assert [query["ids"] for query in queries] == [["101,102"], ["103"]]
    assert env.main._today_spent_usd() == pytest.approx(0.060)
