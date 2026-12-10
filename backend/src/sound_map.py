"""
The sound map: where a recording lost its sound, second by second (1 Dec 2026).

The owner asked to see short no-sound stretches inside recordings that do
have sound: the doctor presses the Jabra's mute key, or Windows takes the
microphone away, and the recording carries on collecting zeros. The design
was measured on 300 recordings from five hospitals (26-30 Nov 2026):

    a second is "no signal" when at least 90% of its 20 ms frames are below
    RMS 4 (16-bit), the recorder's own digital-silence line. A live room
    never fell below -75 dBFS (p5 -64, median -51), so a quiet room and a
    muted microphone never overlap.

11 Dec 2026 (method 2): they do overlap. Karail GP-Female's Jabra chain
suppresses a silent room to hiss of +/-1 step (about -94 dBFS), under RMS 4,
and 784 of 967 of its recordings were marked "Sound cut" for quiet alone
(sound-fault diagnosis, 10 Dec: 97 flagged stretches in 30 recordings, not one
zero sample, none starting in speech). Now a second is "no signal" only when
its frames are digital zeros - what a muted or blocked microphone gives - and
the hiss keeps its level. A recording that is 95% zeros or hiss (at or below
-78 dBFS, the old line) is still "no sound at all": nothing in it can be heard.

Runs of no-signal seconds after the sound first began:

    1-2 s    drop      grey   speakerphone gating; normal
    3-9 s    short     amber
    10 s +   cut       red    sound before and after
    10 s +   to_end    red    never came back
    whole    no_sound         the existing "No sound" rule (every piece silent)

No message is sent from here. Long cuts are already told by the recorder's
own "no sound" alert (two silent pieces in a row: 105 of 105 such recordings
in 26 Nov-1 Dec), and anything shorter is over before anyone could act. The
map feeds the dashboard (a link in the Microphone cell, the "Sound cut"
state), the shift summaries and the workbook.

The archive worker measures the audio (archive_worker/sound_measure.py) and
posts the track; the rules live here only.
"""
from __future__ import annotations

import base64
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

import api_v2
import collectors
from api_v2 import require_viewer, require_worker

logger = logging.getLogger("aimscribe.sound_map")

NO_SIGNAL = 255          # a track byte: this second was digital zeros
DIGITAL_RMS = 4.0        # the old line (16-bit): a whole recording under it has no sound
ZERO_RMS = 0.05          # under this a piece's or a frame's RMS is digital zeros
FAINT_BYTE = 22          # a second at or below -78 dBFS (RMS 4): zeros or hiss
METHOD = 2               # sound_maps.method (059): 1 = the RMS 4 line, 2 = zeros
DROP_MAX = 2             # 1-2 s: normal gating
SHORT_MAX = 9            # 3-9 s: a short drop
CUT_MIN = 10             # 10 s or more: a cut
WHOLE_SHARE = 0.95       # this much no-signal: the recording had no sound at all
LONGEST = 6 * 3600       # a track longer than six hours is refused

ORDER = ("none", "drop", "short", "cut", "to_end", "no_sound")
WORDS = {"drop": "1-2 s drops only", "short": "short drop", "cut": "sound cut",
         "to_end": "lost to the end", "no_sound": "no sound at all",
         "unavailable": "audio not readable", "none": "sound throughout"}


def level_byte(rms: Optional[float]) -> int:
    """One second's byte from its mean RMS (16-bit): NO_SIGNAL (zeros), or dBFS + 100."""
    import math
    if rms is None:
        return NO_SIGNAL
    rms = float(rms)
    if rms < ZERO_RMS:
        return NO_SIGNAL
    db = 20.0 * math.log10(max(rms, 1e-3) / 32768.0)
    return int(max(0, min(100, round(db + 100))))


def faint(b: int) -> bool:
    """A second of zeros, or of hiss at or below the old line (-78 dBFS)."""
    return b == NO_SIGNAL or b <= FAINT_BYTE


def no_sound(track: Optional[bytes]) -> bool:
    """95% or more of the seconds are zeros or hiss: nothing in it can be heard."""
    return bool(track) and sum(1 for b in track if faint(b)) >= WHOLE_SHARE * len(track)


def runs(track: bytes) -> List[Tuple[int, int]]:
    """(start, length) of every run of NO_SIGNAL seconds."""
    out: List[Tuple[int, int]] = []
    start = None
    for i, b in enumerate(track):
        if b == NO_SIGNAL:
            if start is None:
                start = i
        elif start is not None:
            out.append((start, i - start))
            start = None
    if start is not None:
        out.append((start, len(track) - start))
    return out


def classify(start: int, length: int, total: int) -> str:
    """One run after the sound began."""
    if length <= DROP_MAX:
        return "drop"
    if length <= SHORT_MAX:
        return "short"
    return "to_end" if start + length >= total else "cut"


def summarise(track: Optional[bytes]) -> Dict[str, Any]:
    """What a track says. Leading silence (before the sound began) is the
    existing start rule and is not counted as lost."""
    out = {"seconds": 0, "worst": "unavailable", "lost_seconds": 0, "cuts": 0,
           "short_drops": 0, "drops": 0, "to_end_seconds": 0, "first_lost_at": None,
           "runs": []}
    if not track:
        return out
    total = len(track)
    out["seconds"] = total
    if no_sound(track):
        out["worst"] = "no_sound"
        return out
    began = next(i for i, b in enumerate(track) if b != NO_SIGNAL)
    worst = 0
    for start, length in runs(track):
        if start < began or start + length <= began:
            continue
        kind = classify(start, length, total)
        out["runs"].append({"start": start, "seconds": length, "kind": kind})
        worst = max(worst, ORDER.index(kind))
        if kind == "drop":
            out["drops"] += 1
            continue
        out["lost_seconds"] += length
        if out["first_lost_at"] is None:
            out["first_lost_at"] = start
        if kind == "short":
            out["short_drops"] += 1
        elif kind == "cut":
            out["cuts"] += 1
        else:
            out["to_end_seconds"] = length
    out["worst"] = ORDER[worst]
    return out


def piece_track(pieces: Iterable[Dict[str, Any]]) -> bytes:
    """
    A coarse track from the pieces' own mean RMS, for a recording the worker
    has not measured yet: every second of a piece gets the piece's value. A
    piece's mean hides a short cut inside it; only whole silent pieces show.
    """
    out = bytearray()
    for p in pieces:
        seconds = int(round(float(p.get("duration_seconds") or 0)))
        out.extend(bytes([level_byte(p.get("rms_mean"))]) * max(0, seconds))
    return bytes(out[:LONGEST])


def mmss(seconds: Optional[int]) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    return f"{s // 60}:{s % 60:02d}"


def short_words(row: Dict[str, Any]) -> Optional[str]:
    """The Microphone cell's words, or None when there is nothing to show."""
    worst = row.get("worst")
    # 1 Dec 2026: a recording with no sound at all is the worst case of all; it
    # was left to the "No sound" chip and looked like any other row (96 on the
    # real server, 74 of them Narayanganj's DESKTOP-66KK3L6).
    if worst == "no_sound":
        return "no sound at all"
    if worst == "to_end":
        return f"{mmss(row.get('lost_seconds'))} lost to the end"
    if worst == "cut":
        return f"{mmss(row.get('lost_seconds'))} cut"
    if worst == "short":
        return f"{mmss(row.get('lost_seconds'))} short drops"
    return None


# ============================================================ storage

def _pool():
    return api_v2._repo()._pool


async def save(conn, session_id: str, track: Optional[bytes], source: str,
               unavailable: Optional[str] = None, method: int = METHOD) -> Dict[str, Any]:
    s = summarise(track)
    worst = s["worst"] if track else "unavailable"
    await conn.execute("""
        INSERT INTO sound_maps (session_id, track, seconds, worst, lost_seconds, cuts,
                                short_drops, drops, to_end_seconds, first_lost_at, source,
                                unavailable, method, computed_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, now())
        ON CONFLICT (session_id) DO UPDATE SET
            track = EXCLUDED.track, seconds = EXCLUDED.seconds, worst = EXCLUDED.worst,
            lost_seconds = EXCLUDED.lost_seconds, cuts = EXCLUDED.cuts,
            short_drops = EXCLUDED.short_drops, drops = EXCLUDED.drops,
            to_end_seconds = EXCLUDED.to_end_seconds,
            first_lost_at = EXCLUDED.first_lost_at, source = EXCLUDED.source,
            unavailable = EXCLUDED.unavailable, method = EXCLUDED.method,
            computed_at = now()
    """, session_id, track, s["seconds"], worst, s["lost_seconds"], s["cuts"],
        s["short_drops"], s["drops"], s["to_end_seconds"], s["first_lost_at"],
        source if track else "none", (unavailable or None) and unavailable[:200], int(method))
    return {**s, "worst": worst}


def window_days() -> int:
    """How far back the worker maps recordings (the backfill): AIMS_SOUNDMAP_DAYS,
    60 by default - every recording either server holds (the first is 23 Oct)."""
    try:
        return max(1, min(365, int(os.getenv("AIMS_SOUNDMAP_DAYS", "60"))))
    except ValueError:
        return 60


# Said by a worker that also tried the cloud copy. A map stored "unavailable"
# without these words was made before the copy could be read, and is tried again.
COPY_TRIED = "no cloud copy could be read"
# 11 Dec 2026: an old map (method 1) whose audio could not be read again keeps
# its track, with these words, and is not asked for again.
NOT_REMEASURED = "not re-measured: "


async def _copies(session_id: str) -> List[Dict[str, Any]]:
    """
    The recording's cloud copies, one per patient file in order, each with a
    short-lived link and the binding the worker checks before decrypting -
    the same copy and check a dashboard download uses (downloads._the_copy).
    Empty when there is no copy (not confirmed, not yet copied).
    """
    import asyncio
    import downloads
    try:
        parts = await api_v2._repo().parts_for(session_id)
        wanted = [p["part_no"] for p in parts] if len(parts) > 1 else [None]
        found = [await downloads._the_copy(session_id, n) for n in wanted]
        store = api_v2._copy_bucket("audio")
        loop = asyncio.get_event_loop()
        out = []
        for c in found:
            url = await loop.run_in_executor(None, store.get_presigned_download_url,
                                             c["object_key"], 3600)
            out.append({"url": url, "expect": c["expect"],
                        "plain_sha256": c["plain_sha256"]})
        return out
    except Exception as exc:                         # no copy: the worker says so
        logger.info("No cloud copy for the sound map of %s: %s", session_id, exc)
        return []


# ============================================================ the worker's side

worker_router = APIRouter(prefix="/api/v2/archive/soundmap", tags=["sound map"])


@worker_router.get("/pending")
async def pending(limit: int = 10, _: None = Depends(require_worker)):
    """
    Closed recordings with no map yet, newest first, within AIMS_SOUNDMAP_DAYS.
    Refused ones are left out (their audio is erased). Each comes with its
    archive file's path, when it has one, and a download link for every piece
    still in the bucket: the worker reads whichever it has.

    11 Dec 2026: after them, maps made under the old line (method 1) that hold
    a "no signal" second, newest first, to be measured again (only those can
    change: method 2 only takes "no signal" away from hiss).
    """
    import asyncio
    limit = max(1, min(int(limit), 50))
    async with _pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT s.session_id, s.archive_relpath, COALESCE(s.parts_count, 0) AS parts_count
              FROM sessions s
              LEFT JOIN sound_maps m ON m.session_id = s.session_id
             WHERE s.closed_at IS NOT NULL
               AND s.closed_at < now() - interval '2 minutes'
               AND s.opened_at > now() - $1::interval
               AND s.confirmation IS DISTINCT FROM 'refused'
               AND EXISTS (SELECT 1 FROM segments g WHERE g.session_id = s.session_id)
               AND (m.session_id IS NULL
                    OR (m.worst = 'unavailable'
                        AND NOT (COALESCE(m.unavailable, '') LIKE '%' || $3 || '%'
                                 AND m.computed_at > now() - interval '7 days'))
                    OR (m.method < $4 AND m.track IS NOT NULL
                        AND position('\\xff'::bytea IN m.track) > 0
                        AND COALESCE(m.unavailable, '') NOT LIKE $5 || '%'))
             ORDER BY (m.session_id IS NOT NULL AND m.worst <> 'unavailable'), s.closed_at DESC
             LIMIT $2
        """, timedelta(days=window_days()), limit, COPY_TRIED, METHOD, NOT_REMEASURED)
        pieces: Dict[str, List[Dict[str, Any]]] = {}
        if rows:
            for p in await conn.fetch("""
                SELECT session_id, seq_no, object_key, bytes, duration_seconds, sha256,
                       object_deleted_at
                  FROM segments WHERE session_id = ANY($1::text[])
                 ORDER BY session_id, seq_no
            """, [r["session_id"] for r in rows]):
                pieces.setdefault(p["session_id"], []).append(dict(p))
    loop = asyncio.get_event_loop()
    out = []
    for r in rows:
        described = []
        for p in pieces.get(r["session_id"], []):
            url = None
            if p["object_deleted_at"] is None:
                try:
                    url = await loop.run_in_executor(
                        None, api_v2.ctx.minio.get_presigned_download_url, p["object_key"],
                        3600)
                except Exception as exc:              # the archive file may still do
                    logger.info("No link for %s: %s", p["object_key"], exc)
            described.append({"seq_no": p["seq_no"], "download_url": url,
                              "bytes": p["bytes"],
                              "duration_seconds": float(p["duration_seconds"] or 0),
                              "sha256": bytes(p["sha256"]).hex() if p["sha256"] else None})
        # 1 Dec 2026: pieces gone (purged after the copy) - the cloud copy instead.
        copies = (await _copies(r["session_id"])
                  if not described or any(d["download_url"] is None for d in described)
                  else [])
        out.append({"session_id": r["session_id"], "archive_relpath": r["archive_relpath"],
                    "parts_count": r["parts_count"], "segments": described,
                    "copies": copies})
    return {"sessions": out}


class TrackIn(BaseModel):
    session_id: str = Field(..., max_length=64)
    track_b64: Optional[str] = Field(None, max_length=LONGEST * 2)
    source: str = Field("pieces", pattern="^(archive|pieces)$")
    unavailable: Optional[str] = Field(None, max_length=200)
    # 11 Dec 2026: the worker's sound_measure.METHOD; a worker from before says nothing.
    method: int = Field(1, ge=1, le=METHOD)


@worker_router.post("")
async def store(body: TrackIn, _: None = Depends(require_worker)):
    track = base64.b64decode(body.track_b64) if body.track_b64 else None
    if track is not None and len(track) > LONGEST:
        raise HTTPException(status_code=413, detail="track longer than six hours")
    async with _pool().acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM sessions WHERE session_id = $1",
                                   body.session_id):
            raise HTTPException(status_code=404, detail="no such recording")
        why = None if track else (body.unavailable or "the audio could not be read")
        if track is None:
            # 11 Dec 2026: a map being measured again whose audio is gone keeps
            # the track it has; it says so, and is not asked for again.
            old = await conn.fetchrow("SELECT worst, lost_seconds FROM sound_maps "
                                      "WHERE session_id = $1 AND track IS NOT NULL",
                                      body.session_id)
            if old is not None:
                await conn.execute("UPDATE sound_maps SET unavailable = $2 "
                                   "WHERE session_id = $1", body.session_id,
                                   (NOT_REMEASURED + why)[:200])
                return {"status": "kept", "worst": old["worst"],
                        "lost_seconds": old["lost_seconds"]}
        s = await save(conn, body.session_id, track, body.source, why, body.method)
    return {"status": "stored", "worst": s["worst"], "lost_seconds": s["lost_seconds"]}


# ============================================================ the dashboard's side

view_router = APIRouter(prefix="/api/v2/dashboard", tags=["sound map"])


# What the recorder logged, as it is drawn on the map (manifest "event" -> words, kind).
EVENT_WORDS = {
    "microphone": ("microphone", "mic"),
    "microphone_switch": ("microphone switch", "mic"),
    "integrity_alert": ("recorder alert", "alert"),
    "sound_restored": ("sound back", "mic"),
    "doctor_mark": ("Stop pressed", "doctor"),
    "stop_pressed": ("Stop pressed", "doctor"),
    "sensitive_start": ("Pause", "doctor"),
    "sensitive_end": ("Pause ended", "doctor"),
    "recording_paused": ("recording paused", "doctor"),
    "api2_received": ("API 2 reached the PC", "cmed"),
    "api4_end": ("CMED closed the visit (API 4)", "cmed"),
    "session_held": ("recording held", "alert"),
    "session_unconfirmed": ("not confirmed", "alert"),
}
ALERT_WORDS = {"silent_session": "no sound (muted, or not working)",
               "microphone_switched": "microphone switched",
               "microphone_unavailable": "microphone could not be opened",
               "capture_failed": "audio capture failed",
               "capture_read_errors": "audio read errors",
               "resumed_after_restart": "resumed after a restart"}


def _moment(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def timeline(pieces: List[Dict[str, Any]],
             waiting: Iterable[int] = ()) -> Tuple[List[Dict[str, Any]], Any]:
    """
    Each piece's place in the audio (the pieces played one after another),
    the pieces that never arrived (a gap in the numbers, or still on the PC),
    and a function from a clock time to the second of the audio it fell in.
    """
    out: List[Dict[str, Any]] = []
    pos, prev = 0.0, None
    for p in sorted(pieces, key=lambda q: q["seq_no"]):
        if prev is not None:
            for gone in range(prev + 1, p["seq_no"]):
                out.append({"seq_no": gone, "start": round(pos, 1), "missing": True})
        seconds = float(p.get("duration_seconds") or 0)
        out.append({"seq_no": p["seq_no"], "start": round(pos, 1), "seconds": round(seconds, 1),
                    "silent": p.get("rms_mean") is not None and float(p["rms_mean"]) < ZERO_RMS,
                    "_from": p.get("captured_start_at"), "_to": p.get("captured_end_at")})
        pos += seconds
        prev = p["seq_no"]
    last = prev if prev is not None else 0
    for gone in sorted(set(int(n) for n in waiting or []) - {q["seq_no"] for q in out}):
        if gone > last:
            out.append({"seq_no": gone, "start": round(pos, 1), "missing": True})
    total = pos

    def audio_at(when: Any) -> Optional[float]:
        t = _moment(when)
        if t is None:
            return None
        for q in out:
            if q.get("missing") or q["_from"] is None or q["_to"] is None:
                continue
            if t < q["_from"]:
                return q["start"]
            if t <= q["_to"]:
                return min(q["start"] + q["seconds"],
                           q["start"] + (t - q["_from"]).total_seconds())
        return total if any(not q.get("missing") and q["_to"] for q in out) else None

    # When the audio began and ended on the clock: a log entry outside them
    # happened before or after the recording, not at its first or last second.
    held = [q for q in out if not q.get("missing") and q["_from"] and q["_to"]]
    audio_at.began = min((q["_from"] for q in held), default=None)
    audio_at.ended = max((q["_to"] for q in held), default=None)
    return out, audio_at


async def _log(conn, s: Dict[str, Any], audio_at) -> Tuple[List[Dict[str, Any]],
                                                           List[Dict[str, Any]]]:
    """The recorder's log on the audio's clock, and the doctor's pauses (chain)."""
    import json
    events: List[Dict[str, Any]] = []
    manifest = s["manifest"]
    if isinstance(manifest, str):
        try:
            manifest = json.loads(manifest)
        except ValueError:
            manifest = None
    listed = manifest.get("events") if isinstance(manifest, dict) else None
    told = set()
    for e in listed if isinstance(listed, list) else []:
        if not isinstance(e, dict) or e.get("event") not in EVENT_WORDS:
            continue
        what, kind = EVENT_WORDS[e["event"]]
        try:
            at = float(e["audio_seconds"]) if e.get("audio_seconds") is not None else None
        except (TypeError, ValueError):
            at = None
        if at is None:
            at = audio_at(e.get("at"))
        if at is None:
            continue
        told.add(kind)
        events.append({"at": round(at, 1), "what": what, "kind": kind,
                       "detail": str(e.get("detail") or "")[:140], "clock": e.get("at")})
    # Before the recording closes, its log is not here yet: the alerts that came live.
    if "alert" not in told:
        for a in await conn.fetch("""
            SELECT alert_type, raised_at FROM integrity_alerts
             WHERE session_id = $1 ORDER BY raised_at LIMIT 200
        """, s["session_id"]):
            at = audio_at(a["raised_at"])
            if at is not None and a["alert_type"] in ALERT_WORDS:
                events.append({"at": round(at, 1), "what": "recorder alert",
                               "kind": "mic" if "microphone" in a["alert_type"] else "alert",
                               "detail": ALERT_WORDS[a["alert_type"]],
                               "clock": a["raised_at"].isoformat()})
    pauses: List[Dict[str, Any]] = []
    for e in await conn.fetch("""
        SELECT entry_type, occurred_at FROM chain_entries
         WHERE session_id = $1 AND entry_type IN ('pause', 'resume')
         ORDER BY entry_no
    """, s["session_id"]):
        if e["occurred_at"] is None:
            continue
        if e["entry_type"] == "pause":
            pauses.append({"audio_seconds": int(audio_at(e["occurred_at"]) or 0),
                           "minutes": None, "_at": e["occurred_at"]})
        elif pauses and pauses[-1]["minutes"] is None:
            pauses[-1]["minutes"] = round(
                (e["occurred_at"] - pauses[-1]["_at"]).total_seconds() / 60, 1)
    for p in pauses:
        events.append({"at": float(p["audio_seconds"]), "what": "doctor paused",
                       "kind": "doctor", "clock": p["_at"].isoformat(),
                       "detail": (f"nothing recorded for {p['minutes']} min"
                                  if p["minutes"] is not None else
                                  "nothing recorded while paused")})
        p.pop("_at", None)
    # CMED's API 2 and API 3 reaching the server (18 Nov): where in the audio.
    if s["cmed_code"]:
        import dashboard
        times = (await dashboard._cmed_message_times([s])).get(s["session_id"], {})
        for name, words in (("api2_at", "API 2 (patient) reached the server"),
                            ("api3_at", "API 3 (prescription) reached the server")):
            if times.get(name):
                at = audio_at(times[name])
                if at is not None:
                    events.append({"at": round(at, 1), "what": words, "kind": "cmed",
                                   "detail": "", "clock": times[name]})
    began, ended = getattr(audio_at, "began", None), getattr(audio_at, "ended", None)
    for e in events:
        t = _moment(e.get("clock")) if e["kind"] != "doctor" else None
        e["phase"] = ("before" if t and began and t < began - timedelta(seconds=1) else
                      "after" if t and ended and t > ended + timedelta(seconds=1) else "during")
    events.sort(key=lambda e: e["at"])
    return events, pauses


@view_router.get("/recordings/{session_id}/sound-map")
async def sound_map(session_id: str, request: Request,
                    _: None = Depends(require_viewer),
                    scope: Any = Depends(collectors.hospital_scope)):
    """
    One recording's map: a level a second (dBFS, or null for no signal), the
    lost runs with their kind, where each piece starts (and any that never
    arrived), and what the recorder logged - all on the audio's own clock.
    From the worker's measurement when it has run; until then from the
    pieces (coarse).
    """
    if len(session_id) > 64:
        raise HTTPException(status_code=404, detail="no such recording")
    # 9 Dec 2026 (the owner): a data collector sees the sound graph of their own
    # hospitals' recordings too (hospital_scope below). Playing and downloading
    # stay refused to them by downloads.may_download, on the server.
    async with _pool().acquire() as conn:
        s = await conn.fetchrow("""
            SELECT s.session_id, s.hospital_id, s.doctor_id, s.patient_id, s.opened_at,
                   s.closed_at, s.manifest, s.pc_waiting_numbers,
                   (SELECT machine_name FROM devices d WHERE d.device_id = s.device_id) AS pc,
                   g.cmed_hospital_id AS cmed_code,
                   COALESCE(s.visit_id, g.visit_id) AS cmed_visit_id,
                   g.start_time AS cmed_start_time
              FROM sessions s
              LEFT JOIN grant_authorisations g
                     ON g.jti = s.grant_jti AND g.patient_id = s.patient_id
             WHERE s.session_id = $1
        """, session_id)
        allowed = collectors.narrow(scope, s["hospital_id"] if s else None)
        if s is None or allowed == []:
            raise HTTPException(status_code=404, detail="no such recording")
        row = await conn.fetchrow("SELECT * FROM sound_maps WHERE session_id = $1",
                                  session_id)
        pieces = [dict(p) for p in await conn.fetch("""
            SELECT seq_no, duration_seconds, rms_mean, captured_start_at, captured_end_at
              FROM segments WHERE session_id = $1 ORDER BY seq_no
        """, session_id)]
        if row is not None and row["track"]:
            track, source = bytes(row["track"]), row["source"]
        else:
            track, source = piece_track(pieces), "pieces_rms"
        laid, audio_at = timeline(pieces, s["pc_waiting_numbers"] or [])
        events, pauses = await _log(conn, s, audio_at)
    summary = summarise(track)
    return {
        "session_id": session_id, "hospital_id": s["hospital_id"],
        "doctor_id": s["doctor_id"], "patient_id": s["patient_id"], "pc": s["pc"],
        "opened_at": s["opened_at"].isoformat() if s["opened_at"] else None,
        "closed": s["closed_at"] is not None,
        "source": source,
        "computed_at": row["computed_at"].isoformat() if row is not None else None,
        "unavailable": row["unavailable"] if row is not None else None,
        "levels": [None if b == NO_SIGNAL else b - 100 for b in track],
        "summary": dict(summary),
        "words": WORDS.get(summary["worst"], summary["worst"]),
        "pieces": [{k: v for k, v in q.items() if not k.startswith("_")} for q in laid],
        "events": events,
        "pauses": pauses,
    }


# ============================================================ summaries

async def lost_by_doctor(conn, hospital_id: str, start: datetime,
                         end: datetime) -> List[Dict[str, Any]]:
    """Recordings with a cut or short drops in a window, per doctor and PC."""
    rows = await conn.fetch("""
        SELECT s.doctor_id, d.machine_name AS pc, count(*) AS recordings,
               sum(m.lost_seconds) AS lost_seconds,
               count(*) FILTER (WHERE m.worst = 'to_end') AS to_end
          FROM sound_maps m
          JOIN sessions s ON s.session_id = m.session_id
          LEFT JOIN devices d ON d.device_id = s.device_id
         WHERE s.hospital_id = $1 AND s.opened_at >= $2 AND s.opened_at < $3
           AND m.worst IN ('cut', 'to_end')
         GROUP BY 1, 2 ORDER BY sum(m.lost_seconds) DESC
    """, hospital_id, start, end)
    return [dict(r) for r in rows]


def summary_line(rows: List[Dict[str, Any]]) -> Optional[str]:
    """'Sound cuts: 5 recordings, 7 min lost · GP-Female 3' or None."""
    if not rows:
        return None
    n = sum(int(r["recordings"]) for r in rows)
    lost = sum(int(r["lost_seconds"] or 0) for r in rows)
    top = rows[0]
    who = top["pc"] or top["doctor_id"] or "?"
    minutes = max(1, round(lost / 60))
    return (f"Sound cuts: {n} recording{'s' if n != 1 else ''}, {minutes} min lost"
            + (f" · most on {who} ({int(top['recordings'])})" if len(rows) > 1 else
               f" · {who}"))
