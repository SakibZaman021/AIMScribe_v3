"""
Usable audio (9 Dec 2026, the owner's request): for admins and researchers,
per hospital, per doctor and per recording -

  - actual patients and repeat recordings, and how long the repeats are;
  - short recordings (under 1.5 min), no sound, partial sound;
  - usable and unusable minutes, with the reason for every unusable minute.

"Usable" here means the recording carries a microphone signal. Whether that
signal is clear speech, noise or two voices at once is not judged yet (the
direction document of 9 Dec 2026); the panel says so.

One rule, the same everywhere (the sound map's, sound_map.py):

  a second has NO SIGNAL when 90% of its 20 ms frames are below RMS 4;
                (11 Dec 2026, method 2: are digital zeros - a quiet room's hiss
                is a level, "quiet" below)
  no sound      95% or more of the seconds have no signal (or are hiss at or
                below -78 dBFS) - every minute lost;
  too short     a finished recording under 90 s (dashboard.SHORT_CONV) - lost;
  otherwise     lost = the silent start before the sound began
                     + every run of 3 s or more after it (the map's
                       lost_seconds: short drops, cuts, and the lost end);
  partial sound a run of 10 s or more after the sound began (cut, to_end).

SPEECH, from the same per-second level (added the same day, the owner: "count
the speech and the dB, and say which is good and which is worst"). Measured
on every recording and checked against 1,167 lab transcripts, thresholds set
on half of the doctors and judged on the other half (report "Audio quality
measured, v2", 9 Dec 2026):

  floor         the 10th percentile of the recording's seconds with signal
  active        a second 6 dB or more over that floor (speech, or a sound)
  good          active and -30 dBFS or louder   (81% of such seconds transcribed)
  fair          active, -42 to -30 dBFS         (54%)
  weak          active, below -42 dBFS          (28%)
  quiet         signal, but not active          (pauses, the room)
  grade         A: 75%+ of the active seconds good; B 50%+; C 25%+; D less;
                E: no sound (or under 30 s with signal). Poorly transcribed
                recordings among unseen doctors: A 0%, B 5%, C 50%, D 91%.

Absolute level is used on purpose: on the Jabra's processed output the
speech level predicted transcription (AUC 0.88 within one PC) and speech
over the floor did not (0.51). Valid for this capture chain (recorder
3.9.12, Jabra Speak2 55); re-check if it changes.

Nothing is removed or changed; this only counts what is stored. Read-only,
the recordings database only. Data collectors see none of it (they see no
recording lengths, 1 Dec 2026).
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

import collectors
import dashboard
import sound_map
from api_v2 import require_viewer

router = APIRouter(prefix="/api/v2/dashboard", tags=["dashboard"])

SHORT_SECONDS = dashboard.SHORT_CONV_SECONDS        # 90
REASONS = ("no_sound", "too_short", "silent_start", "silent_gaps", "lost_to_end")
WORDS = {"no_sound": "no sound at all", "too_short": "too short (under 1.5 min)",
         "silent_start": "silent before the sound began", "silent_gaps": "silent gaps of 3 s or more",
         "lost_to_end": "sound lost to the end"}

# The sound map's figures for a recording, with the silent start (seconds
# before the first second with signal) read off the track itself.
MAP_SQL = """(SELECT json_build_object(
                  'worst', m.worst, 'seconds', m.seconds, 'lost_seconds', m.lost_seconds,
                  'to_end_seconds', m.to_end_seconds,
                  'lead_seconds', CASE WHEN m.track IS NULL THEN 0
                                       ELSE length(m.track) - length(ltrim(m.track, '\\xff'::bytea)) END)
                FROM sound_maps m WHERE m.session_id = s.session_id)"""


NO_SIGNAL = 255
ACTIVE_DB = 6.0          # over the recording's own floor
GOOD_DBFS = -30          # and louder
WEAK_DBFS = -42          # below this
GRADES = ("A", "B", "C", "D", "E")
GRADE_WORDS = {"A": "mostly good speech", "B": "half or more good speech",
               "C": "a quarter or more good speech", "D": "mostly fair or weak speech",
               "E": "no sound"}
SPEECH_PARTS = ("good", "fair", "weak", "quiet", "no_signal")


def _nth(hist: List[int], k: int) -> int:
    """The k-th smallest byte (0-based) of a histogram of bytes 0..254."""
    seen = 0
    for b in range(255):
        seen += hist[b]
        if seen > k:
            return b
    return 254


def speech(track: Optional[bytes]) -> Optional[Dict[str, Any]]:
    """
    One recording's per-second level track -> seconds of good / fair / weak
    speech, quiet seconds, no-signal seconds, its floor and its grade; None
    without a track. Pure Python (a byte histogram), the same arithmetic as
    the report's numpy (10th percentile with linear interpolation).
    """
    if not track:
        return None
    track = bytes(track)
    hist = [0] * 256
    for b, n in _count(track).items():
        hist[b] = n
    total = len(track)
    no_signal = hist[NO_SIGNAL]
    sig = total - no_signal
    out = {"seconds": total, "no_signal": no_signal, "good": 0, "fair": 0, "weak": 0,
           "quiet": sig, "floor_dbfs": None, "grade": "E"}
    # 11 Dec 2026 (sound map method 2): hiss at or below -78 dBFS is no longer
    # "no signal" but it is not the room either - it stays out of the floor, as
    # it was, and is counted with the pauses. The grades are unchanged by it.
    faint = sum(hist[:sound_map.FAINT_BYTE + 1])
    heard = sig - faint
    if heard < 30 or no_signal >= 0.95 * total or sound_map.no_sound(track):
        return out
    pos = 0.1 * (heard - 1)
    lo, hi = int(pos), min(heard - 1, int(pos) + 1)
    a, b = _nth(hist, faint + lo), _nth(hist, faint + hi)
    floor = (a + (b - a) * (pos - lo)) - 100.0
    first_active = floor + ACTIVE_DB + 100.0          # as a byte value
    good_b, weak_b = GOOD_DBFS + 100, WEAK_DBFS + 100
    for v in range(255):
        n = hist[v]
        if not n or v < first_active:
            continue
        key = "good" if v >= good_b else "fair" if v >= weak_b else "weak"
        out[key] += n
    active = out["good"] + out["fair"] + out["weak"]
    out["quiet"] = sig - active
    out["floor_dbfs"] = round(floor, 1)
    share = out["good"] / active if active else 0.0
    out["grade"] = "A" if share >= 0.75 else "B" if share >= 0.5 else "C" if share >= 0.25 else "D"
    return out


def _count(track: bytes):
    from collections import Counter
    return Counter(track)


def speech_row(track: Optional[bytes]) -> Optional[Dict[str, Any]]:
    """The per-recording block: minutes of each part, and the grade."""
    s = speech(track)
    if s is None:
        return None
    return {"grade": s["grade"], "grade_words": GRADE_WORDS[s["grade"]],
            "floor_dbfs": s["floor_dbfs"],
            **{f"{k}_minutes": round(s[k] / 60.0, 2) for k in SPEECH_PARTS}}


TRACK_SQL = "(SELECT m.track FROM sound_maps m WHERE m.session_id = s.session_id)"


def judge(seconds: Optional[float], closed: bool, sound_map: Optional[Dict[str, Any]],
          pieces_all_silent: bool = False) -> Dict[str, Any]:
    """
    One recording -> {state, sound, usable_seconds, unusable_seconds, reasons}.

    state:  open (still recording) | measuring (no sound map yet) | measured
    sound:  full | partial | no_sound | None (not known yet)
    reasons: {reason: seconds}, only the ones above zero; they add up to
             unusable_seconds, and usable + unusable = the recording's length.
    """
    total = max(0.0, float(seconds or 0))
    m = sound_map if isinstance(sound_map, dict) else None
    worst = (m or {}).get("worst")
    if worst == "no_sound" or (not m and pieces_all_silent):
        sound = "no_sound"
    elif worst in ("cut", "to_end"):
        sound = "partial"
    elif worst in ("none", "drop", "short"):
        sound = "full"
    else:
        sound = None                                  # no map yet, or audio unreadable
    out = {"state": "measured", "sound": sound, "usable_seconds": None,
           "unusable_seconds": None, "reasons": {}}
    if not closed:
        out["state"] = "open"
        return out
    if sound == "no_sound":
        return {**out, "usable_seconds": 0.0, "unusable_seconds": total,
                "reasons": {"no_sound": total} if total else {}}
    if total < SHORT_SECONDS:
        return {**out, "usable_seconds": 0.0, "unusable_seconds": total,
                "reasons": {"too_short": total} if total else {}}
    if sound is None:
        out["state"] = "measuring"
        return out
    # The map counts whole seconds of the audio it read; the recording's own
    # length can differ by a second or two, so the map is scaled to it.
    mapped = float(m.get("seconds") or 0) or total
    scale = total / mapped if mapped else 1.0
    lead = float(m.get("lead_seconds") or 0)
    lost = float(m.get("lost_seconds") or 0)
    to_end = min(lost, float(m.get("to_end_seconds") or 0))
    reasons = {"silent_start": lead * scale, "silent_gaps": (lost - to_end) * scale,
               "lost_to_end": to_end * scale}
    over = sum(reasons.values())
    if over > total:                                  # never more than the recording
        reasons = {k: v * total / over for k, v in reasons.items()}
    reasons = {k: round(v, 1) for k, v in reasons.items() if v >= 0.05}
    unusable = round(sum(reasons.values()), 1)
    return {**out, "usable_seconds": round(max(0.0, total - unusable), 1),
            "unusable_seconds": unusable, "reasons": reasons}


def for_row(seconds, closed, sound_map, pieces_all_silent=False) -> Dict[str, Any]:
    """The per-recording block the Recordings table and the Patients page show."""
    j = judge(seconds, closed, sound_map, pieces_all_silent)
    mins = (lambda s: None if s is None else round(s / 60.0, 2))
    return {"state": j["state"], "sound": j["sound"],
            "usable_minutes": mins(j["usable_seconds"]),
            "unusable_minutes": mins(j["unusable_seconds"]),
            "reasons": [{"why": k, "words": WORDS[k], "minutes": mins(v)}
                        for k, v in sorted(j["reasons"].items(), key=lambda kv: -kv[1])]}


def _hours(s: float) -> float:
    return round(s / 3600.0, 1)


def _blank() -> Dict[str, Any]:
    return {"recordings": 0, "open": 0, "seconds": 0.0, "actual": 0, "repeat": 0,
            "repeat_seconds": 0.0, "repeat_minutes": [], "short": 0, "no_sound": 0,
            "partial": 0, "full": 0, "measuring": 0, "usable": 0.0, "unusable": 0.0,
            "reasons": dict.fromkeys(REASONS, 0.0),
            "speech": dict.fromkeys(SPEECH_PARTS, 0), "grades": dict.fromkeys(GRADES, 0)}


def _add(acc: Dict[str, Any], r) -> None:
    seconds = float(r["seconds"] or 0)
    closed = bool(r["closed"])
    j = judge(seconds, closed, r["sound_map"], bool(r["all_silent"]))
    acc["recordings"] += 1
    acc["seconds"] += seconds
    if not closed:
        acc["open"] += 1
        return
    if r["actual"]:
        acc["actual"] += 1
    else:
        acc["repeat"] += 1
        acc["repeat_seconds"] += seconds
        acc["repeat_minutes"].append(seconds / 60.0)
    acc["short"] += seconds < SHORT_SECONDS
    sp = speech(r.get("track")) if hasattr(r, "get") else speech(r["track"])
    if sp is not None:
        for k in SPEECH_PARTS:
            acc["speech"][k] += sp[k]
        acc["grades"][sp["grade"]] += 1
    if j["sound"] in ("no_sound", "partial", "full"):
        acc[j["sound"]] += 1
    if j["state"] == "measuring":
        acc["measuring"] += 1
        return
    acc["usable"] += j["usable_seconds"] or 0
    acc["unusable"] += j["unusable_seconds"] or 0
    for k, v in j["reasons"].items():
        acc["reasons"][k] += v


def _finish(acc: Dict[str, Any]) -> Dict[str, Any]:
    judged = acc["usable"] + acc["unusable"]
    rep = acc["repeat_minutes"]
    return {
        "recordings": acc["recordings"], "still_recording": acc["open"],
        "hours": _hours(acc["seconds"]),
        "actual_patients": acc["actual"], "repeats": acc["repeat"],
        "repeat_hours": _hours(acc["repeat_seconds"]),
        "repeat_median_minutes": round(statistics.median(rep), 1) if rep else None,
        "short": acc["short"], "no_sound": acc["no_sound"], "partial": acc["partial"],
        "full": acc["full"], "measuring": acc["measuring"],
        "usable_hours": _hours(acc["usable"]), "unusable_hours": _hours(acc["unusable"]),
        "usable_pct": round(100.0 * acc["usable"] / judged, 1) if judged else None,
        "reasons_hours": {k: _hours(v) for k, v in acc["reasons"].items()},
        # the speech, by level (seconds of the per-second track)
        "speech_hours": {k: _hours(v) for k, v in acc["speech"].items()},
        "good_pct": (round(100.0 * acc["speech"]["good"] / sum(acc["speech"].values()), 1)
                     if sum(acc["speech"].values()) else None),
        "grades": dict(acc["grades"]),
    }


def build(rows, by_doctor: bool = False) -> Dict[str, Any]:
    """The answer from plain rows - apart from the query, so it is testable alone."""
    total = _blank()
    per: Dict[str, Dict[str, Any]] = defaultdict(_blank)
    docs: Dict[tuple, Dict[str, Any]] = defaultdict(_blank)
    for r in rows:
        _add(total, r)
        _add(per[r["hospital_id"]], r)
        if by_doctor:
            _add(docs[(r["hospital_id"], r["doctor_id"])], r)
    out = {"totals": _finish(total),
           "hospitals": [{"hospital_id": h, **_finish(a)} for h, a in sorted(per.items())],
           "reasons": [{"why": k, "words": WORDS[k]} for k in REASONS],
           "grade_words": GRADE_WORDS,
           "lines": {"active_db_over_floor": ACTIVE_DB, "good_dbfs": GOOD_DBFS, "weak_dbfs": WEAK_DBFS}}
    if by_doctor:
        out["doctors"] = sorted(({"hospital_id": h, "doctor_id": d, **_finish(a)}
                                 for (h, d), a in docs.items()),
                                key=lambda x: (-(x["recordings"]), x["doctor_id"]))
    return out


@router.get("/usability")
async def usability(request: Request,
                    from_date: Optional[str] = Query(None, alias="from"),
                    to_date: Optional[str] = Query(None, alias="to"),
                    hospital_id: Optional[str] = None,
                    _: None = Depends(require_viewer),
                    scope: Any = Depends(collectors.hospital_scope)):
    if await dashboard.is_collector(request):
        raise HTTPException(status_code=403, detail="Not shown to data collectors.")
    today = dashboard.clinic_today()
    start = dashboard._day(from_date, today)
    end = dashboard._day(to_date, today)
    if end < start:
        start, end = end, start
    clinic = collectors.narrow(scope, dashboard._clinic(hospital_id))
    async with dashboard._pool().acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT s.hospital_id, s.doctor_id,
                   COALESCE(s.total_duration_seconds, 0) AS seconds,
                   s.closed_at IS NOT NULL AS closed,
                   {dashboard.ACTUAL_PATIENT} AS actual,
                   {MAP_SQL} AS sound_map, {TRACK_SQL} AS track,
                   (EXISTS (SELECT 1 FROM segments q WHERE q.session_id = s.session_id)
                    AND NOT EXISTS (SELECT 1 FROM segments q WHERE q.session_id = s.session_id
                                      AND (q.rms_mean IS NULL OR q.rms_mean >= 4))) AS all_silent
              FROM sessions s
             WHERE s.session_date BETWEEN $1 AND $2
               AND ($3::text[] IS NULL OR s.hospital_id = ANY($3::text[]))
               AND s.confirmation <> 'refused'
        """, start, end, clinic)
    rows = [{**dict(r), "sound_map": _json(r["sound_map"])} for r in rows]
    single = bool(clinic) and len(clinic) == 1
    # Grading every second is about 0.15 ms a recording: off the event loop,
    # so a month's range never holds up the rest of the dashboard.
    import asyncio
    answer = await asyncio.to_thread(build, rows, single)
    return {"from": start.isoformat(), "to": end.isoformat(), **answer}


def _json(value):
    if isinstance(value, str):
        import json
        return json.loads(value)
    return value


__all__ = ["router", "judge", "for_row", "build", "speech", "speech_row", "MAP_SQL", "TRACK_SQL",
           "REASONS", "WORDS", "GRADES", "GRADE_WORDS", "SPEECH_PARTS"]
