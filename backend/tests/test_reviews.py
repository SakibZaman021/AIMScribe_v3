"""
Listening progress and the content rating on the Recordings panel (12 Dec 2026).

The heard arithmetic needs nothing; the rest runs on a real PostgreSQL, with
migration 060, as the server does.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))
sys.path.insert(0, str(BACKEND.parent / "recorder"))

import reviews                                   # noqa: E402

try:
    from test_db_integration import (_server, _unserve, a_session, dbs,  # noqa: E402,F401
                                     enrolled_device, pg)
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False


def postgres(test):
    return pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")(
        pytest.mark.asyncio(test))


# ------------------------------------------------------------------ the arithmetic

def test_heard_seconds_add_up_and_95_percent_is_the_end():
    length, bits = reviews.merge(None, 0, 100, [(0, 50)])
    assert (length, reviews.count(bits)) == (100, 50)
    length, bits = reviews.merge(bytes(bits), length, 100, [(40, 94)])   # overlaps
    assert reviews.count(bits) == 94
    assert not reviews.is_fully_heard(94, 100)
    length, bits = reviews.merge(bytes(bits), length, 100, [(94, 95)])
    assert reviews.is_fully_heard(reviews.count(bits), length)


def test_a_range_past_the_end_is_cut_and_a_longer_report_widens():
    length, bits = reviews.merge(None, 0, 10, [(8, 40)])
    assert (length, reviews.count(bits)) == (10, 2)
    length, bits = reviews.merge(bytes(bits), 10, 12, [(10, 12)])
    assert (length, reviews.count(bits)) == (12, 4)
    assert reviews.is_fully_heard(3, 3) and not reviews.is_fully_heard(2, 3)


def test_heard_filters_need_a_person_and_ratings_do_not():
    assert reviews.filter_clause("heard", None) is None
    assert reviews.filter_clause("unheard", "$9").startswith("(NOT")
    assert "'good'" in reviews.filter_clause("good", None)
    assert reviews.filter_clause("unrated", None).startswith("NOT EXISTS")
    assert reviews.filter_clause("nonsense", "$9") is None


def test_collectors_and_cmed_get_none_of_it():
    row = {"session_id": "S", "review": {"rating": "bad"}, "heard": {}, "heard_by": []}
    assert reviews.without_review(row) == {"session_id": "S"}


# ------------------------------------------------------------------ on PostgreSQL

def signed_in(monkeypatch, role, email="reviewer@uiu.example", portal_header=True):
    import portal

    async def person_for(request):
        return SimpleNamespace(email=email, role=role, place_id=None) if role else None
    monkeypatch.setattr(portal, "person_for", person_for)
    headers = [(b"x-aims-portal", b"1")] if portal_header else []
    return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"",
                    "headers": headers})


async def confirmed_recording(dbs):
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=5))
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET confirmation = 'confirmed' WHERE session_id = $1",
                           sid)
        day = await conn.fetchval("SELECT session_date FROM sessions WHERE session_id = $1", sid)
    return sid, day.isoformat()


@postgres
async def test_a_recording_heard_to_the_end_is_marked_once(dbs, monkeypatch):
    sid, _ = await confirmed_recording(dbs)
    request = signed_in(monkeypatch, "admin")
    _server(dbs)
    try:
        first = await reviews.report_heard(
            sid, reviews.HeardReport(seconds=99.4, ranges=[(0, 60)]), request)
        assert (first["seconds"], first["heard_seconds"], first["heard_pct"]) == (100, 60, 60)
        assert first["fully_heard_at"] is None
        # Played again from 50: overlapping seconds are not counted twice.
        second = await reviews.report_heard(
            sid, reviews.HeardReport(seconds=99.4, ranges=[(50, 95)]), request)
        assert second["heard_seconds"] == 95 and second["fully_heard_at"]
        third = await reviews.report_heard(
            sid, reviews.HeardReport(seconds=99.4, ranges=[(95, 100)]), request)
        assert third["fully_heard_at"] == second["fully_heard_at"]       # set once
        assert third["heard_pct"] == 100
    finally:
        _unserve()


@postgres
async def test_a_rating_changes_clears_and_is_logged(dbs, monkeypatch):
    sid, _ = await confirmed_recording(dbs)
    request = signed_in(monkeypatch, "admin")
    _server(dbs)
    try:
        for choice in ("good", "bad", None):
            answer = await reviews.set_rating(sid, reviews.RatingChoice(rating=choice), request)
            assert (answer["review"] or {}).get("rating") == choice
    finally:
        _unserve()
    async with dbs.rec.acquire() as conn:
        log = await conn.fetch("SELECT rating, email FROM recording_rating_log "
                               "WHERE session_id = $1 ORDER BY id", sid)
        now = await conn.fetchval("SELECT count(*) FROM recording_ratings WHERE session_id = $1",
                                  sid)
    assert [r["rating"] for r in log] == ["good", "bad", None]
    assert {r["email"] for r in log} == {"reviewer@uiu.example"}
    assert now == 0


@postgres
async def test_only_researchers_of_the_hospital_and_admins_may_review(dbs, monkeypatch):
    import watchers
    sid, _ = await confirmed_recording(dbs)
    _server(dbs)
    try:
        for role, code in (("collector", 403), ("cmed", 403), (None, 401)):
            request = signed_in(monkeypatch, role)
            with pytest.raises(HTTPException) as refused:
                await reviews.set_rating(sid, reviews.RatingChoice(rating="good"), request)
            assert refused.value.status_code == code

        async def watched(email, conn=None):
            return ["ANOTHER_HOSPITAL"]
        monkeypatch.setattr(watchers, "watched_hospitals", watched)
        request = signed_in(monkeypatch, "researcher")
        with pytest.raises(HTTPException) as refused:
            await reviews.set_rating(sid, reviews.RatingChoice(rating="good"), request)
        assert refused.value.status_code == 403

        async def mine(email, conn=None):
            return ["HOSP003"]
        monkeypatch.setattr(watchers, "watched_hospitals", mine)
        answer = await reviews.set_rating(sid, reviews.RatingChoice(rating="mediocre"), request)
        assert answer["review"]["rating"] == "mediocre"

        # A signed-in browser must send X-AIMS-Portal (no change from another site).
        request = signed_in(monkeypatch, "admin", portal_header=False)
        with pytest.raises(HTTPException) as refused:
            await reviews.set_rating(sid, reviews.RatingChoice(rating="good"), request)
        assert refused.value.status_code == 403
    finally:
        _unserve()


@postgres
async def test_the_recordings_list_shows_and_filters_reviews(dbs, monkeypatch):
    import dashboard
    sid, day = await confirmed_recording(dbs)
    other, _ = await confirmed_recording(dbs)
    request = signed_in(monkeypatch, "admin", email="me@uiu.example")
    _server(dbs)
    try:
        await reviews.report_heard(sid, reviews.HeardReport(seconds=10, ranges=[(0, 10)]),
                                   request)
        await reviews.report_heard(other, reviews.HeardReport(seconds=10, ranges=[(0, 3)]),
                                   request)
        await reviews.set_rating(sid, reviews.RatingChoice(rating="good"), request)

        async def listed(review=None):
            answer = await dashboard.recordings(from_date=day, to_date=day, review=review,
                                                request=request, scope=None)
            return {r["session_id"]: r for r in answer["recordings"]}

        everything = await listed()
        assert everything[sid]["review"]["rating"] == "good"
        assert everything[sid]["heard"]["0"]["full_at"]
        assert everything[other]["heard"]["0"] == {"pct": 30, "full_at": None}
        assert [h["by"] for h in everything[sid]["heard_by"]] == ["me@uiu.example"]
        assert everything[other]["review"] is None
        assert sid in await listed("heard") and other not in await listed("heard")
        assert other in await listed("unheard") and sid not in await listed("unheard")
        assert set(await listed("good")) == {sid}
        assert sid not in await listed("unrated") and other in await listed("unrated")

        counts = (await dashboard.recording_facets(
            from_date=day, to_date=day, hospital_id=None, doctor_id=None, find=None,
            shift=None, request=request, scope=None))["counts"]
        assert counts["review_heard"] >= 1 and counts["review_good"] >= 1
        assert counts["review_unrated"] == counts["total"] - counts["review_good"] \
            - counts["review_mediocre"] - counts["review_bad"]

        # Someone else sees the rating and who heard it, not "my" progress.
        request = signed_in(monkeypatch, "admin", email="other@uiu.example")
        assert (await listed())[sid]["heard"] == {}
        assert sid in await listed("unheard")

        # A data collector gets none of it.
        request = signed_in(monkeypatch, "collector")
        row = (await listed())[sid]
        assert "review" not in row and "heard_by" not in row
    finally:
        _unserve()
