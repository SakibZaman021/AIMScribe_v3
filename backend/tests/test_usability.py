"""
Usable audio (usability.py, usability.js; 9 Dec 2026, the owner's request):
actual vs repeat, short, no sound, partial sound, and usable vs unusable
minutes with the reason - per hospital, per doctor and per recording, for
admins and researchers only.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))

import dashboard                                                     # noqa: E402
import usability                                                     # noqa: E402


def _map(worst="none", seconds=600, lost=0, to_end=0, lead=0):
    return {"worst": worst, "seconds": seconds, "lost_seconds": lost,
            "to_end_seconds": to_end, "lead_seconds": lead}


# ---- one recording ----

def test_a_recording_still_going_is_not_judged():
    j = usability.judge(300, False, _map())
    assert j["state"] == "open" and j["usable_seconds"] is None


def test_no_sound_loses_every_minute_whatever_its_length():
    j = usability.judge(600, True, _map("no_sound"))
    assert j["sound"] == "no_sound"
    assert j["usable_seconds"] == 0 and j["unusable_seconds"] == 600
    assert j["reasons"] == {"no_sound": 600}
    # before the map exists, every piece silent says the same
    j = usability.judge(600, True, None, pieces_all_silent=True)
    assert j["reasons"] == {"no_sound": 600}


def test_under_ninety_seconds_is_too_short():
    j = usability.judge(89.9, True, _map())
    assert j["reasons"] == {"too_short": 89.9} and j["usable_seconds"] == 0
    j = usability.judge(90, True, _map())
    assert j["reasons"] == {} and j["usable_seconds"] == 90


def test_without_a_sound_map_it_is_still_being_measured():
    j = usability.judge(600, True, None)
    assert j["state"] == "measuring" and j["usable_seconds"] is None
    j = usability.judge(600, True, {"worst": "unavailable", "seconds": 0})
    assert j["state"] == "measuring"


def test_partial_sound_every_lost_second_has_its_reason_and_they_add_up():
    # 10 min: 8 s silent start; 90 s lost after the sound began, 40 of them at the end.
    j = usability.judge(600, True, _map("to_end", seconds=600, lost=90, to_end=40, lead=8))
    assert j["sound"] == "partial"
    assert j["reasons"] == {"silent_start": 8, "silent_gaps": 50, "lost_to_end": 40}
    assert j["unusable_seconds"] == 98 and j["usable_seconds"] == 502
    assert j["usable_seconds"] + j["unusable_seconds"] == 600


def test_drops_of_three_to_nine_seconds_count_but_are_not_partial():
    j = usability.judge(600, True, _map("short", lost=12))
    assert j["sound"] == "full" and j["reasons"] == {"silent_gaps": 12}


def test_the_map_is_scaled_to_the_recordings_own_length_and_never_exceeds_it():
    j = usability.judge(300, True, _map("cut", seconds=600, lost=120))
    assert j["reasons"] == {"silent_gaps": 60}
    j = usability.judge(200, True, _map("cut", seconds=200, lost=190, lead=30))
    assert j["unusable_seconds"] == 200 and j["usable_seconds"] == 0


def test_the_row_block_is_in_minutes_with_words():
    r = usability.for_row(600, True, _map("cut", lost=60))
    assert r["usable_minutes"] == 9 and r["unusable_minutes"] == 1
    assert r["reasons"] == [{"why": "silent_gaps", "words": "silent gaps of 3 s or more",
                             "minutes": 1}]


# ---- the speech, by level, and the grade ----

def _track(*parts):
    """(dBFS or None for no signal, seconds) ... -> a per-second track."""
    out = bytearray()
    for level, n in parts:
        out += bytes([255 if level is None else level + 100]) * n
    return bytes(out)


def test_speech_is_counted_over_the_rooms_own_level_and_split_by_loudness():
    # room at -55 dBFS for 40 s; speech at -25 (good) 40 s, -35 (fair) 15 s, -45 (weak) 5 s; 10 s cut
    s = usability.speech(_track((-55, 40), (-25, 40), (-35, 15), (-45, 5), (None, 10)))
    assert s["floor_dbfs"] == -55.0
    assert (s["good"], s["fair"], s["weak"], s["quiet"], s["no_signal"]) == (40, 15, 5, 40, 10)
    assert s["grade"] == "B"                      # 40 of 60 active seconds good: 67%
    assert sum(s[k] for k in usability.SPEECH_PARTS) == s["seconds"] == 110


def test_a_sound_only_just_above_the_room_is_not_speech():
    s = usability.speech(_track((-55, 50), (-50, 50)))
    assert s["good"] + s["fair"] + s["weak"] == 0 or s["floor_dbfs"] >= -55
    s = usability.speech(_track((-55, 50), (-49, 50)))       # 6 dB over: active
    assert s["weak"] == 50 and s["grade"] == "D"


def test_grades_from_the_share_of_good_speech():
    room = (-55, 20)
    assert usability.speech(_track(room, (-20, 80)))["grade"] == "A"
    assert usability.speech(_track(room, (-20, 40), (-40, 40)))["grade"] == "B"
    assert usability.speech(_track(room, (-20, 20), (-40, 60)))["grade"] == "C"
    assert usability.speech(_track(room, (-20, 10), (-40, 70)))["grade"] == "D"
    assert usability.speech(_track((None, 100), (-30, 4)))["grade"] == "E"   # no sound
    assert usability.speech(_track((-20, 20)))["grade"] == "E"               # under 30 s
    # 11 Dec 2026: hiss at -94 dBFS for the whole recording is no sound either.
    assert usability.speech(_track((-94, 290), (-30, 10)))["grade"] == "E"


def test_hiss_is_a_pause_and_does_not_move_the_floor_or_the_grade():
    # 11 Dec 2026: what was "no signal" under the old line is now hiss at -94 dBFS.
    room, talk = (-55, 40), ((-25, 40), (-35, 15), (-45, 5))
    before = usability.speech(_track(room, *talk, (None, 30)))
    after = usability.speech(_track(room, *talk, (-94, 30)))
    assert after["grade"] == before["grade"] and after["floor_dbfs"] == before["floor_dbfs"]
    assert (after["good"], after["fair"], after["weak"]) == (
        before["good"], before["fair"], before["weak"])
    assert after["no_signal"] == 0 and after["quiet"] == before["quiet"] + 30
    assert usability.speech(b"") is None


def test_the_row_block_is_in_minutes():
    r = usability.speech_row(_track((-55, 60), (-25, 120)))
    assert r["grade"] == "A" and r["good_minutes"] == 2.0 and r["quiet_minutes"] == 1.0


# ---- many recordings ----

def _row(hospital="H1", doctor="D1", *, seconds=600, closed=True, actual=True,
         sound_map=None, all_silent=False, track=None):
    return {"hospital_id": hospital, "doctor_id": doctor, "seconds": seconds, "closed": closed,
            "actual": actual, "sound_map": sound_map if sound_map is not None else _map(),
            "all_silent": all_silent, "track": track}


def test_the_totals_per_hospital_and_per_doctor():
    rows = [_row(seconds=600),                                         # full, 10 min usable
            _row(seconds=600, sound_map=_map("cut", lost=60)),         # partial, 1 min lost
            _row(seconds=300, sound_map=_map("no_sound")),             # no sound
            _row(seconds=60, actual=False),                            # repeat and short
            _row(seconds=240, actual=False, doctor="D2"),              # repeat, 4 min
            _row(seconds=120, closed=False),                           # still recording
            _row("H2", seconds=900, sound_map={}),                     # not measured yet
            ]
    x = usability.build(rows, by_doctor=True)
    t = x["totals"]
    assert t["recordings"] == 7 and t["still_recording"] == 1
    assert t["actual_patients"] == 4 and t["repeats"] == 2
    assert t["repeat_median_minutes"] == 2.5 and t["repeat_hours"] == 0.1
    assert (t["short"], t["no_sound"], t["partial"], t["measuring"]) == (1, 1, 1, 1)
    assert t["full"] == 3
    # usable: 600 + 540 + 240 s; unusable: 60 cut + 300 no sound + 60 short
    assert t["usable_hours"] == round(1380 / 3600, 1)
    assert t["usable_pct"] == round(100 * 1380 / 1800, 1)
    assert t["reasons_hours"]["no_sound"] == round(300 / 3600, 1)
    h1 = next(h for h in x["hospitals"] if h["hospital_id"] == "H1")
    assert h1["recordings"] == 6
    assert t["grades"] == dict.fromkeys(usability.GRADES, 0)     # no tracks given: nothing graded
    assert {(d["hospital_id"], d["doctor_id"]) for d in x["doctors"]} == {
        ("H1", "D1"), ("H1", "D2"), ("H2", "D1")}


def test_speech_hours_and_grades_add_up():
    rows = [_row(track=_track((-55, 1800), (-25, 1800))),        # A
            _row(track=_track((-55, 1800), (-40, 1800))),        # D
            _row(track=_track((None, 3600)))]                    # E
    t = usability.build(rows)["totals"]
    assert t["grades"] == {"A": 1, "B": 0, "C": 0, "D": 1, "E": 1}
    assert t["speech_hours"] == {"good": 0.5, "fair": 0.5, "weak": 0.0, "quiet": 1.0, "no_signal": 1.0}
    assert t["good_pct"] == round(100 * 1800 / 10800, 1)


def test_nothing_recorded_is_empty_not_an_error():
    x = usability.build([])
    assert x["totals"]["recordings"] == 0 and x["totals"]["usable_pct"] is None
    assert x["hospitals"] == [] and "doctors" not in x


# ---- what a data collector sees ----

def test_a_collector_never_sees_usable_minutes_or_speech():
    row = {"minutes": 9.5, "usable": {"usable_minutes": 9}, "speech": {"grade": "A"}}
    out = dashboard.for_collector(row)
    assert out["usable"] is None and out["speech"] is None


@pytest.mark.asyncio
async def test_the_panel_refuses_a_collector(monkeypatch):
    async def yes(_request):
        return True
    monkeypatch.setattr(dashboard, "is_collector", yes)
    with pytest.raises(HTTPException) as no:
        await usability.usability(request=None, from_date=None, to_date=None, hospital_id=None,
                                  _=None, scope=None)
    assert no.value.status_code == 403


def test_the_script_obeys_the_page_policy_and_hides_from_collectors():
    js = (BACKEND / "src" / "usability.js").read_text(encoding="utf-8")
    assert ' style="' not in js and "style='" not in js
    assert "http://" not in js and "https://" not in js
    assert 'api("/usability"' in js
    assert 'role === "collector"' in js


@pytest.mark.asyncio
async def test_the_page_loads_the_panel_after_the_insights():
    page = (await dashboard.page()).body.decode()
    assert page.count("static/usability.js") == 1 and page.count("static/usability.css") == 1
    assert page.index("static/insights.js") < page.index("static/usability.js")
    for name in ("usability.js", "usability.css"):
        assert (await dashboard.static(name)).status_code == 200


# ---- the query itself, on a real Postgres ----

try:
    from test_db_integration import _server, _unserve, dbs, enrolled_device, pg  # noqa: E402,F401,E501
    from test_real_only_lists import _recording                            # noqa: E402
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False


async def _close(conn, sid, seconds, track=None, worst=None, lost=0, to_end=0):
    await conn.execute("UPDATE sessions SET closed_at = now(), total_duration_seconds = $2 "
                       "WHERE session_id = $1", sid, seconds)
    if track is not None:
        await conn.execute("""
            INSERT INTO sound_maps (session_id, track, seconds, worst, lost_seconds,
                                    to_end_seconds, source)
            VALUES ($1, $2, $3, $4, $5, $6, 'archive')
        """, sid, track, len(track), worst, lost, to_end)


@pytest.mark.asyncio
@pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")
async def test_the_usability_query_on_postgres(dbs, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")     # some local Postgres builds lack Asia/Dhaka
    repo = dbs.repo
    device = await enrolled_device(repo)
    tag = uuid.uuid4().hex[:6].upper()
    clinic = f"USE_{tag}"
    await repo.upsert_hospital(clinic, clinic, "Asia/Dhaka")
    sound, room, silent = bytes([75]), bytes([45]), bytes([255])     # -25 dBFS, -55 dBFS, none
    async with dbs.rec.acquire() as conn:
        # 120 s: 5 s silent start, sound, a 20 s cut, sound to the end
        a = await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P1{tag}",
                             visit=f"VIS-{tag}", rms=[640.0, 812.5])
        await _close(conn, a, 120, silent * 5 + room * 20 + sound * 30 + silent * 20 + sound * 45, "cut", 20)
        # the same visit again, shorter: a repeat, and short
        b = await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P1{tag}",
                             visit=f"VIS-{tag}", rms=[640.0])
        await _close(conn, b, 40, room * 10 + sound * 30, "none")
        # no sound at all, judged from the pieces (no map yet)
        c = await _recording(conn, device, clinic=clinic, doctor=f"D{tag}", patient=f"P2{tag}",
                             rms=[0.0, 0.0])
        await _close(conn, c, 100)
    _server(dbs)
    try:
        x = await usability.usability(request=None, from_date=None, to_date=None,
                                      hospital_id=clinic, _=None, scope=None)
        listed = await dashboard.recordings(hospital_id=clinic, _=None, scope=None)
    finally:
        _unserve()
    t = x["totals"]
    assert t["recordings"] == 3 and t["actual_patients"] == 2 and t["repeats"] == 1
    assert (t["short"], t["no_sound"], t["partial"]) == (1, 1, 1)
    (d,) = x["doctors"]
    assert d["doctor_id"] == f"D{tag}"
    rows = {r["session_id"]: r["usable"] for r in listed["recordings"]}
    assert rows[a]["usable_minutes"] == round(95 / 60, 2)          # 120 - 5 start - 20 cut
    assert {r["why"]: r["minutes"] for r in rows[a]["reasons"]} == {
        "silent_gaps": round(20 / 60, 2), "silent_start": round(5 / 60, 2)}
    assert rows[b]["reasons"][0]["why"] == "too_short"
    assert rows[c]["reasons"][0]["why"] == "no_sound" and rows[c]["usable_minutes"] == 0
    speech = {r["session_id"]: r["speech"] for r in listed["recordings"]}
    assert speech[a]["grade"] == "A" and speech[c] is None        # c has no map yet
    assert t["grades"]["A"] == 2 and t["speech_hours"]["no_signal"] == round(25 / 3600, 1)
