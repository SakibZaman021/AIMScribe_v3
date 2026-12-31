"""
The Data & Lab page (2 Dec 2026, the owner's request).

What reached the lab and what came back, for the hospitals a person may see:
an admin every hospital, a researcher the hospitals assigned to them
(researcher_hospitals, 038). Read only: downloads stay in bulk.py, where every
file a person takes is recorded under their name.

    GET /api/v2/dashboard/lab/summary      each hospital today, and the lab machine
    GET /api/v2/dashboard/lab/recordings   one row per recording: each step's state,
                                           its archive folder, and whether you
                                           downloaded it

A recording's steps: recorded -> confirmed by CMED -> archived (the audio and
the prescription copied) -> at the lab -> transcript + NER filed -> downloaded.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request

import bulk
import collectors
import dashboard
import portal
import watchers

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2/dashboard/lab", tags=["data-lab"])

HELD = "held by the owner: backlog before the switch on 2 Dec 2026"
RELEASED = "backlog released at night"
SILENT_AFTER = timedelta(minutes=30)
STATES = ("all", "finished", "at_lab", "waiting", "failed", "not_archived", "not_mine")


async def _who(request: Request) -> portal.Person:
    person = await portal.person_for(request)
    if person is None:
        raise HTTPException(status_code=401, detail="Sign in with Google to see the lab.")
    if person.role not in ("admin", "researcher"):
        raise HTTPException(status_code=403, detail="The Data & Lab page is for admins and "
                                                    "the researchers of each hospital.")
    return person


async def _hospitals(conn, person: portal.Person, asked: Optional[str]) -> Optional[List[str]]:
    """The hospitals this person may see here (None: every hospital, for an admin)."""
    clinic = dashboard._clinic(asked)
    if person.role == "admin":
        return [clinic] if clinic else None
    mine = await watchers.watched_hospitals(person.email, conn)
    if not mine:
        raise HTTPException(status_code=403, detail=(
            "No hospital is assigned to you yet. An admin assigns hospitals on the "
            "People page."))
    if clinic:
        if clinic not in mine:
            raise HTTPException(status_code=403, detail=(
                f"Not your hospital: {clinic}. Yours: " + ", ".join(mine) + "."))
        return [clinic]
    return mine


def _midnight() -> datetime:
    """Today's start where the clinics are."""
    now = datetime.now(collectors.zone())
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


@router.get("/summary")
async def summary(request: Request, hospital_id: Optional[str] = None):
    person = await _who(request)
    async with portal._pool().acquire() as conn:
        hospitals = await _hospitals(conn, person, hospital_id)
        since = _midnight()
        rows = await conn.fetch("""
            WITH jobs AS (
                SELECT s.hospital_id,
                       count(*) FILTER (WHERE j.state = 'done' AND j.done_at >= $2)
                           AS transcribed_today,
                       count(*) FILTER (WHERE j.state = 'leased' OR (j.state = 'ready'
                           AND j.last_error IS DISTINCT FROM $4
                           AND j.last_error IS DISTINCT FROM $5)) AS at_lab,
                       count(*) FILTER (WHERE j.state = 'ready' AND j.last_error IN ($4, $5))
                           AS old_waiting,
                       count(*) FILTER (WHERE j.state = 'parked') AS failed,
                       count(*) FILTER (WHERE j.state = 'done') AS transcribed_total
                  FROM pipeline_jobs j JOIN sessions s ON s.session_id = j.session_id
                 WHERE j.kind = 'lab' AND ($1::text[] IS NULL OR s.hospital_id = ANY($1))
                 GROUP BY 1
            ),
            copied AS (
                SELECT s.hospital_id, count(DISTINCT c.session_id) AS n
                  FROM cloud_copies c JOIN sessions s ON s.session_id = c.session_id
                 WHERE c.kind = 'audio' AND c.uploaded_at >= $2 AND c.removed_at IS NULL
                   AND ($1::text[] IS NULL OR s.hospital_id = ANY($1))
                 GROUP BY 1
            ),
            recorded AS (
                SELECT hospital_id, count(*) AS n,
                       count(*) FILTER (WHERE confirmation = 'confirmed') AS confirmed
                  FROM sessions
                 WHERE session_date = $3 AND ($1::text[] IS NULL OR hospital_id = ANY($1))
                 GROUP BY 1
            ),
            names AS (
                SELECT hospital_id FROM recorded UNION SELECT hospital_id FROM jobs
                UNION SELECT hospital_id FROM copied
                UNION SELECT unnest(coalesce($1::text[], ARRAY[]::text[]))
            )
            SELECT n.hospital_id,
                   coalesce(r.n, 0) AS recorded_today,
                   coalesce(r.confirmed, 0) AS confirmed_today,
                   coalesce(c.n, 0) AS archived_today,
                   coalesce(j.transcribed_today, 0) AS transcribed_today,
                   coalesce(j.at_lab, 0) AS at_lab,
                   coalesce(j.old_waiting, 0) AS old_waiting,
                   coalesce(j.failed, 0) AS failed,
                   coalesce(j.transcribed_total, 0) AS transcribed_total
              FROM names n
              LEFT JOIN recorded r ON r.hospital_id = n.hospital_id
              LEFT JOIN copied c ON c.hospital_id = n.hospital_id
              LEFT JOIN jobs j ON j.hospital_id = n.hospital_id
             WHERE n.hospital_id IS NOT NULL
             ORDER BY n.hospital_id
        """, hospitals, since, dashboard.clinic_today(), HELD, RELEASED)
        finished = await conn.fetch("""
            SELECT s.hospital_id, j.session_id, coalesce(j.part_no, 0) AS part_no
              FROM pipeline_jobs j JOIN sessions s ON s.session_id = j.session_id
             WHERE j.kind = 'lab' AND j.state = 'done'
               AND ($1::text[] IS NULL OR s.hospital_id = ANY($1))
        """, hospitals)
        mine = await bulk._mine(conn, person.email)
        machine = await conn.fetchrow("""
            SELECT name, last_seen_at, last_address FROM pipeline_machines
             WHERE role = 'lab' AND revoked_at IS NULL ORDER BY enrolled_at DESC LIMIT 1
        """)
        pace = await conn.fetchrow("""
            SELECT count(*) AS done_hour,
                   (SELECT count(*) FROM pipeline_jobs WHERE kind = 'lab' AND state = 'leased')
                       AS working,
                   (SELECT count(*) FROM pipeline_jobs WHERE kind = 'lab' AND state = 'parked'
                       AND updated_at >= $1) AS failed_today,
                   (SELECT count(*) FROM pipeline_jobs WHERE kind = 'lab' AND state = 'ready'
                       AND next_try_at <= now()) AS waiting
              FROM pipeline_jobs WHERE kind = 'lab' AND state = 'done'
               AND done_at > now() - interval '1 hour'
        """, since)

    not_mine: Dict[str, int] = {}
    for r in finished:
        if (r["session_id"], r["part_no"]) not in mine:
            not_mine[r["hospital_id"]] = not_mine.get(r["hospital_id"], 0) + 1
    last = machine["last_seen_at"] if machine else None
    silent = last is None or datetime.now(last.tzinfo) - last > SILENT_AFTER
    if machine is None:
        state = "none"
    elif silent and (pace["waiting"] or 0) > 0:
        state = "stopped"
    elif (pace["working"] or 0) > 0 or (pace["done_hour"] or 0) > 0:
        state = "working"
    else:
        state = "idle"
    return {
        "hospitals": [{**dict(r), "not_downloaded_by_you": not_mine.get(r["hospital_id"], 0)}
                      for r in rows],
        "lab": {
            "state": state,
            "machine": machine["name"] if machine else None,
            "last_call": last.isoformat() if last else None,
            "working_now": int(pace["working"] or 0),
            "done_last_hour": int(pace["done_hour"] or 0),
            "failed_today": int(pace["failed_today"] or 0),
            "waiting": int(pace["waiting"] or 0),
        },
        "you": {"role": person.role, "hospitals": hospitals},
    }


_RECORDINGS = """
WITH f AS (
    SELECT s.session_id, COALESCE(p.part_no, 0) AS part_no,
           COALESCE(p.file_stem, s.file_stem) AS stem, s.hospital_id,
           COALESCE(p.doctor_id, s.doctor_id) AS doctor_id, s.session_date,
           COALESCE(p.local_start, s.local_start) AS local_start, s.opened_at,
           s.confirmation, s.copied_at
      FROM sessions s
      LEFT JOIN consultation_parts p ON p.session_id = s.session_id
     WHERE s.session_date BETWEEN $1 AND $2
       AND ($3::text[] IS NULL OR s.hospital_id = ANY($3))
), r AS (
    SELECT f.*, c.object_key, (js.object_key IS NOT NULL) AS has_prescription,
           lab.job_id, lab.state AS job_state, lab.last_error, lab.done_at,
           lab.waiting_since,
           length(t.body->>'text') AS transcript_chars,
           CASE WHEN n.body IS NULL THEN NULL
                ELSE jsonb_array_length(coalesce(n.body->'entities', '[]'::jsonb)) END
               AS ner_entities,
           (t.copied_at IS NOT NULL AND n.copied_at IS NOT NULL) AS filed
      FROM f
      LEFT JOIN LATERAL (
        SELECT c.object_key FROM cloud_copies c
         WHERE c.session_id = f.session_id AND c.kind = 'audio' AND c.removed_at IS NULL
           AND regexp_replace(c.object_key, '^.*/', '') = f.stem || '.v' || c.version || '.wav.enc'
         ORDER BY c.version DESC LIMIT 1) c ON true
      LEFT JOIN LATERAL (
        SELECT j.object_key FROM cloud_copies j
         WHERE j.session_id = f.session_id AND j.kind = 'json' AND j.removed_at IS NULL
           AND regexp_replace(j.object_key, '^.*/', '') = f.stem || '.v' || j.version || '.json.enc'
         ORDER BY j.version DESC LIMIT 1) js ON true
      LEFT JOIN LATERAL (
        SELECT p.job_id, p.state, p.last_error, p.done_at, p.waiting_since
          FROM pipeline_jobs p
         WHERE p.kind = 'lab' AND p.copy_object_key = c.object_key
         ORDER BY p.run DESC LIMIT 1) lab ON true
      LEFT JOIN pipeline_results t ON t.job_id = lab.job_id AND t.kind = 'transcript'
      LEFT JOIN pipeline_results n ON n.job_id = lab.job_id AND n.kind = 'ner'
), s AS (
    SELECT r.*,
           CASE WHEN r.confirmation IS DISTINCT FROM 'confirmed' THEN 'not_confirmed'
                WHEN r.object_key IS NULL THEN 'archiving'
                WHEN r.job_id IS NULL THEN 'queued'
                WHEN r.job_state = 'done' THEN 'finished'
                WHEN r.job_state = 'parked' THEN 'failed'
                WHEN r.job_state = 'skipped' THEN 'skipped'
                WHEN r.job_state = 'leased' THEN 'at_lab'
                WHEN r.job_state = 'review' OR r.waiting_since IS NOT NULL THEN 'approval'
                WHEN r.last_error IN ($4, $5) THEN 'old'
                ELSE 'waiting' END AS lab
      FROM r
     WHERE $6::text IS NULL
        OR r.session_id ILIKE '%' || $6 || '%' OR r.stem ILIKE '%' || $6 || '%'
        OR r.object_key ILIKE '%' || $6 || '%' OR r.doctor_id ILIKE '%' || $6 || '%'
)
SELECT * FROM s
 WHERE $7::text = 'all' OR $7 = 'not_mine'
    OR ($7 = 'finished' AND lab = 'finished')
    OR ($7 = 'at_lab' AND lab = 'at_lab')
    OR ($7 = 'waiting' AND lab IN ('waiting', 'queued', 'old', 'approval'))
    OR ($7 = 'failed' AND lab = 'failed')
    OR ($7 = 'not_archived' AND lab IN ('not_confirmed', 'archiving'))
 ORDER BY session_date DESC, local_start DESC NULLS LAST, session_id, part_no
"""


@router.get("/recordings")
async def recordings(request: Request,
                     hospital_id: Optional[str] = None,
                     from_date: Optional[str] = Query(None, alias="from"),
                     to_date: Optional[str] = Query(None, alias="to"),
                     state: str = "all",
                     find: Optional[str] = None,
                     limit: int = 100, offset: int = 0):
    """One row per recording (a recording cut into patient files: one per file)."""
    person = await _who(request)
    if state not in STATES:
        raise HTTPException(status_code=400, detail="state: one of " + ", ".join(STATES))
    today = dashboard.clinic_today()
    last = dashboard._day(to_date, today)
    first = dashboard._day(from_date, last - timedelta(days=6))
    if last < first:
        raise HTTPException(status_code=400, detail="'to' is before 'from'")
    if (last - first).days > 92:
        raise HTTPException(status_code=400, detail="choose at most 92 days at a time")
    text = (find or "").strip() or None
    if text is not None and (len(text) > 80 or any(ch in text for ch in "%_\\")):
        raise HTTPException(status_code=400, detail="find: an ID or part of a file name")
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    async with portal._pool().acquire() as conn:
        hospitals = await _hospitals(conn, person, hospital_id)
        rows = [dict(r) for r in await conn.fetch(_RECORDINGS, first, last, hospitals, HELD,
                                                   RELEASED, text, state)]
        mine = await bulk._mine(conn, person.email)
    for r in rows:
        r["downloaded_by_you"] = (r["session_id"], r["part_no"]) in mine
    if state == "not_mine":
        rows = [r for r in rows if not r["downloaded_by_you"] and r["lab"] == "finished"]
    total = len(rows)
    page = rows[offset:offset + limit]

    def out(r: Dict[str, Any]) -> Dict[str, Any]:
        folder = bulk.archive_folder(r) + "/" if r["object_key"] else None
        visit = folder.rstrip("/").rsplit("/", 1)[-1] if folder else None
        return {
            "session_id": r["session_id"], "part_no": r["part_no"],
            "hospital_id": r["hospital_id"], "doctor_id": r["doctor_id"],
            "date": r["session_date"].isoformat() if r["session_date"] else None,
            "start": r["local_start"].strftime("%H:%M") if r["local_start"] else None,
            "visit": visit, "confirmed": r["confirmation"] == "confirmed",
            "archived": r["object_key"] is not None,
            "prescription": bool(r["has_prescription"]),
            "lab": r["lab"],
            "done_at": r["done_at"].isoformat() if r["done_at"] else None,
            "transcript_chars": r["transcript_chars"], "ner_entities": r["ner_entities"],
            "filed": bool(r["filed"]),
            "downloaded_by_you": r["downloaded_by_you"],
            "folder": (os.getenv("AIMS_COPY_BUCKET", "aimscribe-archive") + "/" + folder)
                      if folder else None,
            "audio_file": r["object_key"].rsplit("/", 1)[-1] if r["object_key"] else None,
        }

    return {"from": first.isoformat(), "to": last.isoformat(), "state": state,
            "total": total, "offset": offset, "recordings": [out(r) for r in page]}


__all__ = ["router", "summary", "recordings", "STATES"]
