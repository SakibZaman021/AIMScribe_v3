"""
Actual patients and Short conv (5 Dec 2026).

One visit is often recorded more than once, and a very short recording
rarely gives a transcript. The point of each test: the dashboard counts each
visit once, by its longest recording; it marks every finished recording
under 1.5 min; and nothing stored is removed or changed - every recording is
still listed under All.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))

try:
    from test_db_integration import (_bulk_recording, _portal_app, _sign_in,  # noqa: E402
                                     _unserve, dbs, pg)  # noqa: F401
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False

pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")]

DAY = date(2026, 7, 15)


async def _shape(dbs, sid, *, visit, seconds, opened_minute):
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            UPDATE sessions SET visit_id = $2, total_duration_seconds = $3, opened_at = $4
             WHERE session_id = $1
        """, sid, visit, seconds,
            datetime(DAY.year, DAY.month, DAY.day, 4, opened_minute, tzinfo=timezone.utc))


async def test_each_visit_counts_once_by_its_longest_recording(dbs, monkeypatch):
    rec = {}
    # Patient A, one visit recorded three times (as 53b8a54f on 3 Dec 2026).
    for key, minute, seconds in (("a_long", 1, 376), ("a_mid", 2, 203), ("a_short", 3, 43)):
        rec[key] = await _bulk_recording(dbs, "PACTA", "DRACT", DAY, minute)
        await _shape(dbs, rec[key], visit="visit-act-a", seconds=seconds, opened_minute=minute)
    # Patient B, one visit, one short recording: still a patient seen.
    rec["b_only"] = await _bulk_recording(dbs, "PACTB", "DRACT", DAY, 4)
    await _shape(dbs, rec["b_only"], visit="visit-act-b", seconds=60, opened_minute=4)
    # Patient C, two recordings equally long: the first one stands for the visit.
    for key, minute in (("c_first", 5), ("c_second", 6)):
        rec[key] = await _bulk_recording(dbs, "PACTC", "DRACT", DAY, minute)
        await _shape(dbs, rec[key], visit="visit-act-c", seconds=300, opened_minute=minute)
    # Patient D, no visit ID: a visit of its own, exactly 1.5 min (not short).
    rec["d_novisit"] = await _bulk_recording(dbs, "PACTD", "DRACT", DAY, 7)
    await _shape(dbs, rec["d_novisit"], visit=None, seconds=90, opened_minute=7)

    who = {"value": "owner@uiu.example"}
    sel = {"from": DAY.isoformat(), "to": DAY.isoformat(), "hospital_id": "HOSP003",
           "doctor_id": "DRACT"}
    async with _portal_app(dbs, monkeypatch, google_email=who) as client:
        await _sign_in(client)

        async def listed(**more):
            got = await client.get("/api/v2/dashboard/recordings", params={**sel, **more})
            assert got.status_code == 200, got.text
            return {r["session_id"]: r for r in got.json()["recordings"]}

        everything = await listed()
        assert set(everything) == set(rec.values())          # nothing hidden under All

        actual = await listed(state="actual_patient")
        assert set(actual) == {rec["a_long"], rec["b_only"], rec["c_first"], rec["d_novisit"]}

        repeats = await listed(state="repeat")
        assert set(repeats) == {rec["a_mid"], rec["a_short"], rec["c_second"]}
        assert set(repeats) | set(actual) == set(everything)  # every recording is one or the other
        assert not set(repeats) & set(actual)

        short = await listed(state="short_conv")
        assert set(short) == {rec["a_short"], rec["b_only"]}  # under 90 s; 90 s is not

        # Every row carries both marks.
        assert everything[rec["a_short"]]["short_conv"] is True
        assert everything[rec["a_short"]]["actual_patient"] is False
        assert everything[rec["a_long"]]["actual_patient"] is True
        assert everything[rec["a_long"]]["short_conv"] is False
        assert everything[rec["c_second"]]["actual_patient"] is False

        facets = (await client.get("/api/v2/dashboard/recordings/facets", params=sel)).json()
        assert facets["counts"]["total"] == 7
        assert facets["counts"]["actual_patient"] == 4
        assert facets["counts"]["short_conv"] == 2
        assert facets["counts"]["repeat"] == 3

        summary = (await client.get("/api/v2/dashboard/summary", params={
            "from": DAY.isoformat(), "to": DAY.isoformat(), "hospital_id": "HOSP003"})).json()
        assert summary["volume"]["actual_patients"] >= 4
        assert summary["volume"]["short_conv"] >= 2
        v = summary["volume"]
        assert v["repeat_recordings"] >= 3
        assert v["actual_patients"] + v["repeat_recordings"] == v["total_recordings"]

    # Nothing changed in the store.
    async with dbs.rec.acquire() as conn:
        kept = await conn.fetchval(
            "SELECT count(*) FROM sessions WHERE session_id = ANY($1::text[])",
            list(rec.values()))
    assert kept == 7
    _unserve()
