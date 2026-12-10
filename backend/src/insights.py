"""
The Insights charts (2 Dec 2026, the owner's request): a donut of how each
recording sounded, one radar per hospital, recording length medians, the
busiest hours and sound by day.

Tried on the beta server first (2 Dec); on the real dashboard from 3 Dec 2026
at the owner's request - the Overview for every hospital, Data & Lab for the
hospital chosen there (insights.js).

Read-only, recordings database only, the same scope as the Overview: a data
collector sees their own hospitals, a researcher may ask for "mine".
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

import collectors
import dashboard
from api_v2 import require_viewer

router = APIRouter(prefix="/api/v2/dashboard", tags=["dashboard"])

# Below this mean level a piece is digital silence: the recorder's own line,
# as the dashboard's "No sound" filter (dashboard.RECORDING_STATES, 1 Dec 2026).
SILENT_RMS = 4
# 11 Dec 2026: "partial" is a piece of zeros (muted or blocked) in a recording
# with sound; a piece of hiss under the line above is a quiet room, not lost
# (sound_map.py, method 2). A recording whose every piece is under the line
# above still has no sound.
ZERO_RMS = 0.05

# How each recording sounded - one slice each, checked in this order.
KINDS = ("jabra", "pc_mic", "partial", "no_sound", "unknown")

_NOT_JABRA = ("EXISTS (SELECT 1 FROM unnest(s.microphones) m WHERE "
              "m NOT ILIKE '%jabra%' AND m NOT ILIKE 'echo cancelling speakerphone (j%')")


def _share(part: int, whole: int) -> Optional[float]:
    """A percentage, or None when there is nothing to divide by."""
    return round(100.0 * part / whole, 1) if whole else None


def _quartiles(values: List[float]) -> Dict[str, Optional[float]]:
    if not values:
        return {"median": None, "p25": None, "p75": None}
    if len(values) == 1:
        v = round(values[0], 1)
        return {"median": v, "p25": v, "p75": v}
    q = statistics.quantiles(values, n=4, method="inclusive")
    return {"median": round(q[1], 1), "p25": round(q[0], 1), "p75": round(q[2], 1)}


@router.get("/insights")
async def insights(from_date: Optional[str] = Query(None, alias="from"),
                   to_date: Optional[str] = Query(None, alias="to"),
                   hospital_id: Optional[str] = None,
                   _: None = Depends(require_viewer),
                   scope: Any = Depends(collectors.hospital_scope)):
    today = dashboard.clinic_today()
    start = dashboard._day(from_date, today)
    end = dashboard._day(to_date, today)
    if end < start:
        start, end = end, start
    clinic = collectors.narrow(scope, dashboard._clinic(hospital_id))
    zone = collectors.zone().key

    async with dashboard._pool().acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT s.hospital_id, s.session_date,
                   extract(hour FROM s.opened_at AT TIME ZONE $4)::int AS hour,
                   COALESCE(s.total_duration_seconds, 0) AS seconds,
                   s.confirmation,
                   {dashboard._stopped_early("s.")} AS stopped_early,
                   cardinality(s.microphones) > 0 AS mic_known,
                   {_NOT_JABRA} AS not_jabra,
                   p.n AS pieces, p.z AS silent, p.zz AS zeros
              FROM sessions s
              CROSS JOIN LATERAL (
                    SELECT count(*) AS n,
                           count(*) FILTER (WHERE q.rms_mean < {SILENT_RMS}) AS z,
                           count(*) FILTER (WHERE q.rms_mean < {ZERO_RMS}) AS zz
                      FROM segments q WHERE q.session_id = s.session_id) p
             WHERE s.session_date BETWEEN $1 AND $2
               AND ($3::text[] IS NULL OR s.hospital_id = ANY($3::text[]))
               AND s.confirmation <> 'refused'
        """, start, end, clinic, zone)

        notices = await conn.fetch("""
            SELECT n.hospital_id, count(*) AS sent,
                   count(*) FILTER (WHERE n.claimed_by_jti IS NOT NULL) AS recorded
              FROM confirmation_notices n
             WHERE n.visit_date BETWEEN $1 AND $2
               AND ($3::text[] IS NULL OR n.hospital_id = ANY($3::text[]))
               AND n.hospital_id IS NOT NULL
               AND n.received_at < now() - interval '15 minutes'
             GROUP BY n.hospital_id
        """, start, end, clinic)

    return build(rows, {r["hospital_id"]: dict(r) for r in notices},
                 start.isoformat(), end.isoformat())


def kind_of(row) -> str:
    """One slice per recording: silence first, then the microphone."""
    pieces, silent = int(row["pieces"] or 0), int(row["silent"] or 0)
    if pieces and silent == pieces:
        return "no_sound"
    # A row from before 11 Dec without "zeros": the old reading.
    if int(row.get("zeros", silent) or 0):
        return "partial"
    if not row["mic_known"]:
        return "unknown"
    return "pc_mic" if row["not_jabra"] else "jabra"


def build(rows, notices: Dict[str, Dict[str, Any]], start: str, end: str) -> Dict[str, Any]:
    """The answer, from plain rows - kept apart from the query so it is testable alone."""
    per: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
        "recordings": 0, "seconds": 0.0, "minutes": [], "days": defaultdict(int),
        "kinds": dict.fromkeys(KINDS, 0), "confirmed": 0, "decided": 0,
        "stopped_early": 0, "mic_known": 0, "jabra_only": 0, "with_pieces": 0,
        "hours": [0] * 24})
    total_kinds = dict.fromkeys(KINDS, 0)
    all_minutes: List[float] = []
    by_day: Dict[str, Dict[str, int]] = defaultdict(lambda: {"recordings": 0, "full_sound": 0})

    for r in rows:
        h = per[r["hospital_id"]]
        minutes = float(r["seconds"] or 0) / 60.0
        h["recordings"] += 1
        h["seconds"] += float(r["seconds"] or 0)
        day = r["session_date"].isoformat() if r["session_date"] else "undated"
        h["days"][day] += 1
        if 0 <= int(r["hour"] if r["hour"] is not None else -1) < 24:
            h["hours"][int(r["hour"])] += 1
        if r["confirmation"] in ("confirmed", "unconfirmed", "expired"):
            h["decided"] += 1
            h["confirmed"] += r["confirmation"] == "confirmed"
        h["stopped_early"] += bool(r["stopped_early"])
        if r["mic_known"]:
            h["mic_known"] += 1
            h["jabra_only"] += not r["not_jabra"]
        if int(r["pieces"] or 0) == 0:
            continue                      # nothing arrived yet: not judged for sound
        h["with_pieces"] += 1
        kind = kind_of(r)
        h["kinds"][kind] += 1
        total_kinds[kind] += 1
        if minutes > 0:
            h["minutes"].append(minutes)
            all_minutes.append(minutes)
        by_day[day]["recordings"] += 1
        by_day[day]["full_sound"] += kind in ("jabra", "pc_mic", "unknown")

    hospitals = []
    for hid in sorted(set(per) | set(notices)):
        h = per[hid]
        sent = int(notices.get(hid, {}).get("sent") or 0)
        recorded = int(notices.get(hid, {}).get("recorded") or 0)
        silentish = h["kinds"]["no_sound"] + h["kinds"]["partial"]
        per_day = list(h["days"].values())
        hospitals.append({
            "hospital_id": hid,
            "recordings": h["recordings"],
            "hours": round(h["seconds"] / 3600.0, 1),
            "minutes": _quartiles(h["minutes"]),
            "days_recorded": len(per_day),
            "per_day": _quartiles([float(n) for n in per_day]),
            "kinds": h["kinds"],
            "hours_of_day": h["hours"],
            "cmed": {"sent": sent, "recorded": recorded},
            # The radar: five shares, 0-100, bigger is better; None = no data.
            "measures": {
                "patients_recorded": _share(recorded, sent),
                "confirmed": _share(h["confirmed"], h["decided"]),
                "sound": _share(h["with_pieces"] - silentish, h["with_pieces"]),
                "jabra": _share(h["jabra_only"], h["mic_known"]),
                "ended_normally": _share(h["recordings"] - h["stopped_early"], h["recordings"]),
            },
        })

    judged = sum(total_kinds.values())
    sent_all = sum(int(n.get("sent") or 0) for n in notices.values())
    recorded_all = sum(int(n.get("recorded") or 0) for n in notices.values())
    decided = sum(h["decided"] for h in per.values())
    return {
        "from": start, "to": end,
        "totals": {
            "recordings": sum(h["recordings"] for h in per.values()),
            "hours": round(sum(h["seconds"] for h in per.values()) / 3600.0, 1),
            "minutes": _quartiles(all_minutes),
            "kinds": total_kinds,
            "full_sound": _share(total_kinds["jabra"] + total_kinds["pc_mic"]
                                 + total_kinds["unknown"], judged),
            "confirmed": _share(sum(h["confirmed"] for h in per.values()), decided),
            "patients_recorded": _share(recorded_all, sent_all),
        },
        "hospitals": hospitals,
        "sound_by_day": [{"date": d, **v, "full_sound_pct": _share(v["full_sound"], v["recordings"])}
                         for d, v in sorted(by_day.items())],
    }


__all__ = ["router", "build", "kind_of", "KINDS", "SILENT_RMS", "ZERO_RMS"]
