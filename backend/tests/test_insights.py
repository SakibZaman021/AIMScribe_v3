"""
The Insights charts (insights.py, insights.js, insights.css): built on beta
2 Dec 2026, on the real dashboard from 3 Dec 2026 at the owner's request -
the Overview for every hospital, Data & Lab for the hospital chosen there.
"""
from __future__ import annotations

import sys
import uuid
from datetime import date
from pathlib import Path

import pytest
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))

import dashboard                                                     # noqa: E402
import insights                                                      # noqa: E402


def _row(hospital="H1", *, seconds=600, pieces=2, silent=0, mic=True, not_jabra=False,
         confirmation="confirmed", stopped=False, hour=10, day=date(2026, 12, 1),
         worst=None, cut=None):
    return {"hospital_id": hospital, "session_date": day, "hour": hour, "seconds": seconds,
            "confirmation": confirmation, "stopped_early": stopped, "mic_known": mic,
            "not_jabra": not_jabra, "pieces": pieces, "silent": silent, "worst": worst,
            "cut_after_sound": bool(silent) and silent < pieces if cut is None else cut}


def test_each_recording_is_one_slice_silence_first():
    assert insights.kind_of(_row(silent=2)) == "no_sound"
    assert insights.kind_of(_row(silent=1)) == "partial"
    assert insights.kind_of(_row(silent=1, not_jabra=True)) == "partial"
    assert insights.kind_of(_row(not_jabra=True)) == "pc_mic"
    assert insights.kind_of(_row(mic=False)) == "unknown"
    assert insights.kind_of(_row()) == "jabra"


def test_partial_is_the_sound_maps_ten_second_rule():
    """9 Dec 2026: the same rule as the sound map and the Usable audio panel."""
    for worst in ("cut", "to_end"):
        assert insights.kind_of(_row(worst=worst)) == "partial"
    # drops under 10 s, and a silent start, are not partial - even when a piece was silent
    for worst in ("none", "drop", "short"):
        assert insights.kind_of(_row(worst=worst, silent=1)) == "jabra"
    assert insights.kind_of(_row(worst="no_sound")) == "no_sound"
    # no map yet: a silent first piece is a silent start, not partial
    assert insights.kind_of(_row(silent=1, cut=False)) == "jabra"
    assert insights.kind_of(_row(silent=1, cut=True)) == "partial"
    # the map unreadable: the pieces stand in
    assert insights.kind_of(_row(worst="unavailable", silent=2)) == "no_sound"


def test_the_numbers_behind_the_donut_radar_and_medians():
    rows = [_row(seconds=300), _row(seconds=600, not_jabra=True), _row(seconds=900, silent=2),
            _row(seconds=1200, silent=1, stopped=True, confirmation="unconfirmed", hour=11),
            _row(seconds=0, pieces=0, confirmation="pending", day=date(2026, 12, 2)),
            _row("H2", seconds=480)]
    x = insights.build(rows, {"H1": {"sent": 10, "recorded": 8}}, "2026-12-01", "2026-12-02")
    assert x["totals"]["kinds"] == {"jabra": 2, "pc_mic": 1, "partial": 1, "no_sound": 1,
                                    "unknown": 0}
    h1 = next(h for h in x["hospitals"] if h["hospital_id"] == "H1")
    assert h1["recordings"] == 5 and h1["days_recorded"] == 2
    assert h1["minutes"] == {"median": 12.5, "p25": 8.8, "p75": 16.2}
    assert h1["per_day"]["median"] == 2.5
    m = h1["measures"]
    assert m["patients_recorded"] == 80.0
    assert m["confirmed"] == 75.0                     # 3 of 4 decided; pending is not counted
    assert m["sound"] == 50.0                         # 2 of 4 with pieces have no silent part
    assert m["jabra"] == 80.0                         # 4 of 5 only on the Jabra
    assert m["ended_normally"] == 80.0
    assert h1["hours_of_day"][10] == 4 and h1["hours_of_day"][11] == 1
    h2 = next(h for h in x["hospitals"] if h["hospital_id"] == "H2")
    assert h2["measures"]["patients_recorded"] is None   # CMED sent nothing: no data, not 0
    assert [d["date"] for d in x["sound_by_day"]] == ["2026-12-01"]


def test_nothing_recorded_is_empty_not_an_error():
    x = insights.build([], {}, "2026-12-01", "2026-12-01")
    assert x["hospitals"] == [] and x["totals"]["minutes"]["median"] is None
    assert x["totals"]["full_sound"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("env", [None, "beta"])
async def test_every_dashboard_loads_the_charts_once_after_its_script(monkeypatch, env):
    if env:
        monkeypatch.setenv("AIMS_ENVIRONMENT", env)
    else:
        monkeypatch.delenv("AIMS_ENVIRONMENT", raising=False)
    page = (await dashboard.page()).body.decode()
    assert page.count("static/insights.js") == 1 and page.count("static/insights.css") == 1
    assert page.index("static/dashboard.js") < page.index("static/insights.js")
    for name in ("insights.js", "insights.css", "dashboard.js"):
        assert (await dashboard.static(name)).status_code == 200
    for name in ("beta.js", "beta.css"):             # the beta-only files are gone
        with pytest.raises(HTTPException) as no:
            await dashboard.static(name)
        assert no.value.status_code == 404


def test_the_chart_script_obeys_the_page_policy_and_the_owners_choices():
    """No inline style attributes (the page policy forbids them), no outside requests;
    3 Dec 2026: no 'Microphone not reported' slice, and no red radar."""
    js = (BACKEND / "src" / "insights.js").read_text(encoding="utf-8")
    assert ' style="' not in js and "style='" not in js
    assert "http://" not in js and "https://" not in js
    assert 'api("/insights"' in js
    assert 'k: "unknown"' not in js
    css = (BACKEND / "src" / "insights.css").read_text(encoding="utf-8")
    assert "bradar.low" not in css and "var(--bad-bg)" not in css


# ---- the query itself, on a real Postgres ----

try:
    from test_db_integration import _server, _unserve, dbs, enrolled_device, pg  # noqa: E402,F401,E501
    from test_real_only_lists import _recording                            # noqa: E402
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False


@pytest.mark.asyncio
@pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")
async def test_the_insights_query_on_postgres(dbs, monkeypatch):
    monkeypatch.setenv("AIMS_ENVIRONMENT", "beta")
    monkeypatch.setenv("TZ", "UTC")     # some local Postgres builds lack Asia/Dhaka
    repo = dbs.repo
    device = await enrolled_device(repo)
    tag = uuid.uuid4().hex[:6].upper()
    clinic = f"INS_{tag}"
    await repo.upsert_hospital(clinic, clinic, "Asia/Dhaka")
    async with dbs.rec.acquire() as conn:
        await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P1{tag}",
                         rms=[0.0, 0.0])                                  # no sound
        await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P2{tag}",
                         rms=[812.5, 0.0])                                # partial
        await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P4{tag}",
                         rms=[0.0, 812.5])                     # a silent start: not partial
        await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P3{tag}",
                         rms=[640.0, 812.5])                              # sound, mic unknown
        # the sound map found a 25 s cut inside pieces that each average above the line
        cut = await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P5{tag}",
                               rms=[640.0, 812.5])
        await conn.execute("""
            INSERT INTO sound_maps (session_id, track, seconds, worst, lost_seconds, source)
            VALUES ($1, $2, 60, 'cut', 25, 'archive')
        """, cut, bytes([70]) * 20 + bytes([255]) * 25 + bytes([70]) * 15)
    _server(dbs)
    try:
        x = await insights.insights(from_date=None, to_date=None, hospital_id=clinic, _=None,
                                    scope=None)
    finally:
        _unserve()
    assert x["totals"]["kinds"] == {"jabra": 0, "pc_mic": 0, "partial": 2, "no_sound": 1,
                                    "unknown": 2}
    (h,) = x["hospitals"]
    assert h["hospital_id"] == clinic and h["recordings"] == 5
    assert h["measures"]["sound"] == pytest.approx(40.0)
