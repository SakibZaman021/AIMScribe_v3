"""
Resumable bulk downloads (2 Jan 2027).

The owner: a researcher downloaded at most 200 files a batch, in one ZIP made
while it was sent, so a dropped connection meant the whole batch again, and at
most 600 files a day. Now a researcher takes as much of their own hospitals as
they want, and nothing is downloaded twice:

  * A download ("job") is every file of a selection the person does not have
    yet - no batch size. POST /jobs makes it, or adds what is new to the one
    already open for the same selection.
  * The page fetches the files one by one, in byte ranges (GET .../files/...
    with a Range header), and writes them straight into a folder the person
    chose on their PC. A piece that breaks off is asked again from the byte it
    stopped at; a closed browser, a lost network or a pause continues from the
    last byte written.
  * Each file counts as downloaded only when the page reports the SHA-256 of
    what it wrote and it is the fingerprint kept when the recording was
    archived (POST .../done). A mismatch is downloaded again from the start.
  * Every try that failed is kept (portal_batch_parts: tries, the last error).
    After five the page sets the file aside; "Try the failed files again"
    puts them back (POST /jobs/{id}/retry).

What stays: only the hospitals the person may download from (asked at every
request), the download hours of AIMS_BULK_HOURS for researchers, and one
shared speed for every resumable download together, so the clinics' uploads
keep their bandwidth (AIMS_BULK_STREAM_MBPS x AIMS_BULK_AT_ONCE).

Audio is read through the archive worker's /range, as the dashboard's player
does: only the 4 MB chunks that hold the asked bytes are fetched and
decrypted, and nothing decrypted is written to the server's disk.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

import api_v2
import bulk
import downloads
import portal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2/dashboard/bulk", tags=["downloads"])

PIECE_MAX = 16 * 1024 * 1024     # the most one answer carries; the page asks 8 MB
GIVE_UP_AFTER = 5                # tries before the page sets a file aside
AT_ONCE_PER_PERSON = 4           # pieces being answered at once, per person
BUSY_TRIES = 20                  # the worker busy with players and other pieces
BUSY_WAIT = 1.5
CACHE_SECONDS = 120.0
RESUMED_AFTER = 30 * 60          # a pause this long: the next piece is audited again
KINDS = bulk.CONTENTS            # audio, prescription, transcript, ner

_jobs: Dict[int, Tuple[float, Any, Dict[int, Dict[str, Any]]]] = {}
_allowed: Dict[Tuple[str, Optional[str]], float] = {}
_fetching: Dict[str, int] = {}
_last_piece: Dict[int, float] = {}


class _Shared:
    """One speed for every resumable download together."""

    def __init__(self) -> None:
        self.free_at = 0.0

    async def after(self, n: int, rate: float) -> None:
        now = time.monotonic()
        self.free_at = max(self.free_at, now) + n / rate
        ahead = self.free_at - now - 0.25          # a quarter second may run ahead
        if ahead > 0:
            await asyncio.sleep(ahead)


_PACE = _Shared()


def _rate() -> float:
    lim = bulk.limits_for("researcher")
    return max(1.0, lim.stream_bytes_per_second * max(1, lim.at_once))


def _safe_path(name: str) -> str:
    """A path the page can make in a folder: safe characters, no empty or dot parts."""
    parts = [downloads._SAFE_NAME.sub("-", p).lstrip(".")[:120] for p in name.split("/")]
    return "/".join(p for p in parts if p) or "file"


def _kinds_of(f: Dict[str, Any], contents) -> List[str]:
    """The files of one recording this download carries: those that exist."""
    out = []
    for kind in contents:
        if kind == "audio" or (kind == "prescription" and f.get("json_key")) or \
                (kind in ("transcript", "ner") and f.get("lab_job")):
            out.append(kind)
    return out


def _plain_sha(f: Dict[str, Any], kind: str) -> Optional[str]:
    if kind == "audio":
        return bytes(f["plain_sha256"]).hex()
    if kind == "prescription" and f.get("json_sha256"):
        return bytes(f["json_sha256"]).hex()
    return None                                   # lab results: made from the database


# ------------------------------------------------------------------ the job

class JobRequest(BaseModel):
    hospital_id: Optional[str] = None
    from_date: str = Field(..., alias="from")
    to_date: str = Field(..., alias="to")
    doctors: Optional[List[str]] = None
    contents: List[str] = Field(default_factory=lambda: list(KINDS), min_length=1,
                                max_length=4)
    lab_only: bool = False


def _job_json(b, counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    def moment(v):
        return v.isoformat() if hasattr(v, "isoformat") else v
    out = {
        "id": b["id"], "email": b["email"], "hospital_id": b["hospital_id"],
        "from": moment(b["date_from"]), "to": moment(b["date_to"]),
        "doctors": list(b["doctors"]) if b["doctors"] else None,
        "contents": list(bulk._contents_of(b)), "lab_only": bool(bulk._get(b, "lab_only")),
        "recordings": b["files"], "recordings_done": b["files_done"],
        "bytes_estimate": b["bytes_estimate"], "bytes_done": b["bytes_sent"],
        "created_at": moment(b["created_at"]), "progress_at": moment(b["progress_at"]),
        "finished_at": moment(b["finished_at"]), "outcome": b["outcome"],
        "reason": b["reason"],
    }
    if counts is not None:
        out["files"] = counts
    return out


async def _counts(conn, job_id: int) -> Dict[str, int]:
    rows = await conn.fetch("SELECT outcome, count(*) AS n FROM portal_batch_parts "
                            "WHERE batch_id = $1 GROUP BY outcome", job_id)
    got = {r["outcome"]: int(r["n"]) for r in rows}
    return {"total": sum(got.values()), "sent": got.get("sent", 0),
            "waiting": got.get("waiting", 0), "failed": got.get("failed", 0)}


@router.post("/jobs")
async def create_job(body: JobRequest, request: Request):
    """
    Every file of the selection this person does not have yet, as one
    resumable download - or, if one for the same selection is open, that one
    with whatever has been confirmed and copied since added to its end.
    """
    person = await bulk._person(request, write=True)
    contents = [c for c in KINDS if c in set(body.contents)]
    if not contents or set(body.contents) - set(KINDS):
        bulk._refuse(400, "contents: choose from " + ", ".join(KINDS))
    sel = bulk.selection_of(body.hospital_id, body.from_date, body.to_date, body.doctors,
                            body.lab_only)
    await bulk._may_select(person, sel)
    async with portal._pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('portal-batch:' || $1))",
                               person.email)
            chosen = await bulk._files(conn, sel)
            mine = await bulk._mine(conn, person.email)
            job = await conn.fetchrow("""
                SELECT * FROM portal_batches
                 WHERE email = $1 AND mode = 'resumable' AND outcome = 'started'
                   AND selection_key = $2 AND contents = $3::text[]
                 ORDER BY id DESC LIMIT 1
            """, person.email, sel.key, contents)
            taken = set()
            if job is not None:
                taken = {(r["session_id"], r["part_no"]) for r in await conn.fetch(
                    "SELECT session_id, part_no FROM portal_batch_files WHERE batch_id = $1",
                    job["id"])}
            left = [f for f in chosen if (f["session_id"], f["part_no"]) not in mine
                    and (f["session_id"], f["part_no"]) not in taken
                    and _kinds_of(f, contents)]
            if job is None and not left:
                bulk._refuse(409, f"Nothing left to download: you already have all "
                                  f"{len(chosen)} recordings of this selection." if chosen
                             else "No downloadable recordings in this selection.")
            added = sum(int(f["bytes"] or 0) for f in left if "audio" in contents)
            if job is None:
                job = await conn.fetchrow("""
                    INSERT INTO portal_batches
                        (email, hospital_id, date_from, date_to, doctors, selection_key,
                         batch_no, first_no, last_no, selection_total, files, bytes_estimate,
                         address, contents, lab_only, mode, outcome, started_at, progress_at)
                    VALUES ($1, $2, $3, $4, $5, $6, 1, 1, $7, $8, $7, $9, $10, $11, $12,
                            'resumable', 'started', now(), now())
                    RETURNING *
                """, person.email, sel.hospital_id, sel.start, sel.end,
                    list(sel.doctors) if sel.doctors else None, sel.key, len(left),
                    len(chosen), added, request.client.host if request.client else None,
                    contents, sel.lab_only)
                first = 1
            else:
                first = int(await conn.fetchval(
                    "SELECT COALESCE(max(position), 0) + 1 FROM portal_batch_files "
                    "WHERE batch_id = $1", job["id"]))
                job = await conn.fetchrow("""
                    UPDATE portal_batches
                       SET files = files + $2, last_no = last_no + $2,
                           bytes_estimate = bytes_estimate + $3, selection_total = $4
                     WHERE id = $1 RETURNING *
                """, job["id"], len(left), added, len(chosen))
            await conn.executemany("""
                INSERT INTO portal_batch_files (batch_id, position, session_id, part_no, object_key)
                VALUES ($1, $2, $3, $4, $5)
            """, [(job["id"], n, f["session_id"], f["part_no"], f["object_key"])
                  for n, f in enumerate(left, start=first)])
            await conn.executemany("""
                INSERT INTO portal_batch_parts (batch_id, position, kind) VALUES ($1, $2, $3)
            """, [(job["id"], n, kind) for n, f in enumerate(left, start=first)
                  for kind in _kinds_of(f, contents)])
            counts = await _counts(conn, job["id"])
    _jobs.pop(job["id"], None)
    await api_v2._repo().audit(
        event_type="recordings.job_prepared", actor_type="admin", actor_id=person.email,
        detail={"job": job["id"], "added": len(left), "recordings": job["files"],
                "selection": sel.describe(), "contents": contents})
    return {**_job_json(job, counts), "added": len(left)}


@router.get("/jobs")
async def list_jobs(request: Request, limit: int = 20):
    """This person's resumable downloads, newest first."""
    person = await bulk._person(request)
    limit = max(1, min(int(limit), 100))
    async with portal._pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM portal_batches
             WHERE email = $1 AND mode = 'resumable' AND outcome <> 'abandoned'
             ORDER BY id DESC LIMIT $2
        """, person.email, limit)
        out = [_job_json(r, await _counts(conn, r["id"])) for r in rows]
    return {"jobs": out, "window": bulk.window_state(bulk.limits_for(person.role).window)}


async def _job(person: portal.Person, job_id: int, *, fresh: bool = False):
    """The job, if it is this person's, and its recordings by position."""
    held = _jobs.get(job_id)
    if fresh or held is None or held[0] < time.monotonic():
        async with portal._pool().acquire() as conn:
            batch, files = await bulk._load_batch(conn, job_id)
        if batch is None or bulk._get(batch, "mode", "zip") != "resumable":
            raise downloads._Refused(404, "No such download of yours.")
        held = (time.monotonic() + CACHE_SECONDS, batch, {f["position"]: f for f in files})
        _jobs[job_id] = held
        if len(_jobs) > 200:
            _jobs.clear()
    batch = held[1]
    if batch["email"] != person.email:
        raise downloads._Refused(404, "No such download of yours.")
    key = (person.email, batch["hospital_id"])
    if _allowed.get(key, 0.0) < time.monotonic():
        # 049: asked again, so a hospital no longer assigned stops the download.
        await downloads.may_download(person, "audio", batch["hospital_id"])
        _allowed[key] = time.monotonic() + 60.0
    return batch, held[2]


@router.get("/jobs/{job_id}")
async def job_manifest(job_id: int, request: Request):
    """Every file of the download: where it goes in the folder, its fingerprint, and
    whether it arrived."""
    person = await bulk._person(request)
    try:
        batch, files = await _job(person, job_id, fresh=True)
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    async with portal._pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT position, kind, outcome, attempts, bytes, last_error
              FROM portal_batch_parts WHERE batch_id = $1 ORDER BY position, kind
        """, job_id)
        counts = await _counts(conn, job_id)
    order = {k: n for n, k in enumerate(KINDS)}
    items = []
    for r in sorted(rows, key=lambda r: (r["position"], order.get(r["kind"], 9))):
        f = files.get(r["position"]) or {"missing": True}
        entry = {"p": r["position"], "k": r["kind"], "o": r["outcome"], "a": r["attempts"],
                 "e": r["last_error"], "b": r["bytes"]}
        if not f.get("missing"):
            entry["path"] = _safe_path(bulk.archive_names(f)[r["kind"]])
            entry["sha256"] = _plain_sha(f, r["kind"])
            if r["kind"] == "audio" and entry["b"] is None:
                entry["est"] = int(f["bytes"] or 0)
        else:
            entry["gone"] = True
        items.append(entry)
    return {**_job_json(batch, counts), "items": items,
            "window": bulk.window_state(bulk.limits_for(person.role).window),
            "give_up_after": GIVE_UP_AFTER}


# ------------------------------------------------------------------ one file, in pieces

def _closed(person: portal.Person) -> Optional[JSONResponse]:
    """The download hours, for a researcher: a pause, said with when they open."""
    state = bulk.window_state(bulk.limits_for(person.role).window)
    if state["open"]:
        return None
    return JSONResponse(status_code=423, content={
        "detail": bulk._window_message(state), "window": state})


async def _worker_range(client: httpx.AsyncClient, copy: Dict[str, Any], start: int,
                        end: Optional[int]):
    """downloads._window, waiting while the worker is busy playing or sending."""
    last: Optional[downloads._Gone] = None
    for _ in range(BUSY_TRIES):
        try:
            return await downloads._window(client, copy, start, end)
        except downloads._Gone as gone:
            if gone.status != 503:
                raise
            last = gone
            await asyncio.sleep(BUSY_WAIT)
    raise last or downloads._Gone(503, "the archive worker was busy")


async def _small_body(f: Dict[str, Any], kind: str) -> bytes:
    """A prescription or a lab result, whole: they are a few kilobytes."""
    if kind == "prescription":
        client, answer, problem = await bulk._open_copy(f, "json")
        if answer is None:
            raise downloads._Gone(502, problem or "the prescription could not be read")
        try:
            body = await answer.aread()
        finally:
            await answer.aclose()
            await client.aclose()
        size = int(answer.headers.get("content-length") or 0)
        if size and len(body) != size:
            raise downloads._Gone(502, "the prescription arrived cut short from the worker")
        return body
    found = (await bulk._lab_results([f])).get((f.get("lab_job"), kind))
    if found is None:
        raise downloads._Gone(410, f"the lab's {kind} of this recording is no longer there")
    return json.dumps(found, ensure_ascii=False, indent=1).encode("utf-8")


def _range_of(request: Request) -> Tuple[int, Optional[int]]:
    asked = request.headers.get("range")
    if not asked:
        return 0, None
    wanted = downloads._asked_range(asked, None)
    if wanted is None or wanted[0] == "suffix":
        raise HTTPException(status_code=416, detail="Ask for one range: bytes=start-end.")
    return wanted


@router.get("/jobs/{job_id}/files/{position}/{kind}")
async def job_file(job_id: int, position: int, kind: str, request: Request):
    """Bytes of one file of the download, from the byte asked for."""
    person = await bulk._person(request)
    if (request.headers.get("sec-fetch-site") or "same-origin") not in ("same-origin", "none"):
        raise HTTPException(status_code=403, detail="Downloads start from the dashboard only.")
    if kind not in KINDS:
        raise HTTPException(status_code=404, detail="No such kind of file.")
    if not downloads._decrypt_url():
        raise HTTPException(status_code=503, detail="Downloads are not set up on this "
                                                    "server (AIMS_DECRYPT_URL).")
    try:
        batch, files = await _job(person, job_id)
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    if batch["outcome"] == "abandoned":
        raise HTTPException(status_code=410, detail="This download was stopped.")
    closed = _closed(person)
    if closed is not None:
        return closed
    f = files.get(position)
    if f is None or f.get("missing") or kind not in _kinds_of(f, bulk._contents_of(batch)):
        raise HTTPException(status_code=410, detail=(
            "This file is no longer as it was when the download was made (a newer copy, or "
            "the recording was cut again). Start the download again to take it as it is now."))
    if _fetching.get(person.email, 0) >= AT_ONCE_PER_PERSON:
        raise HTTPException(status_code=429, detail="Too many pieces at once in your name.")
    start, end = _range_of(request)
    now = time.monotonic()
    if _last_piece.get(job_id, -1e9) < now - RESUMED_AFTER:
        try:
            await api_v2._repo().audit(
                event_type="recordings.job_downloading", actor_type="admin",
                actor_id=person.email, session_id=f["session_id"],
                detail={"job": job_id, "position": position, "kind": kind,
                        "from_byte": start})
        except Exception as exc:                  # never stops the download itself
            logger.warning("Could not log download %s: %s", job_id, exc)
    _last_piece[job_id] = now
    if len(_last_piece) > 2000:
        _last_piece.clear()
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store",
               "X-Content-Type-Options": "nosniff"}

    if kind != "audio":
        try:
            body = await _small_body(f, kind)
        except downloads._Gone as gone:
            raise HTTPException(status_code=gone.status, detail=gone.message)
        size = len(body)
        if start >= size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        last = size - 1 if end is None else min(end, size - 1)
        return Response(body[start:last + 1], status_code=206, media_type="application/json",
                        headers={**headers, "Content-Range": f"bytes {start}-{last}/{size}",
                                 "X-Content-Sha256": hashlib.sha256(body).hexdigest()})

    copy = {"object_key": f["object_key"], "expect": bulk._expect_of(f, "audio")}
    if end is None or end - start + 1 > PIECE_MAX:
        end = start + PIECE_MAX - 1
    client = downloads._client()
    try:
        size, first, upto, block = await _worker_range(client, copy, start, end)
    except downloads._Gone as gone:
        await client.aclose()
        if gone.status == 416:
            size = downloads._listen_sizes.get(f["object_key"], 0)
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        raise HTTPException(status_code=gone.status, detail=gone.message)
    last = min(end, size - 1)
    rate = _rate()

    async def body():
        _fetching[person.email] = _fetching.get(person.email, 0) + 1
        try:
            yield block
            await _PACE.after(len(block), rate)
            following = upto + 1
            while following <= last:
                _, _, got_to, more = await _worker_range(client, copy, following, last)
                yield more
                await _PACE.after(len(more), rate)
                following = got_to + 1
        except downloads._Gone as gone:
            # Cut short: the page sees fewer bytes than it was told and asks again
            # from the byte it has.
            logger.warning("Download %s/%s stopped: %s", job_id, position, gone.message)
            raise
        finally:
            _fetching[person.email] = max(0, _fetching.get(person.email, 1) - 1)
            await client.aclose()

    return StreamingResponse(body(), status_code=206, media_type="application/octet-stream",
                             headers={**headers, "Content-Length": str(last - start + 1),
                                      "Content-Range": f"bytes {start}-{last}/{size}"})


# ------------------------------------------------------------------ what arrived

class Arrived(BaseModel):
    sha256: str = Field(..., min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    bytes: int = Field(..., ge=0)


class Failed(BaseModel):
    error: str = Field("", max_length=400)
    gave_up: bool = False


async def _settle(conn, job_id: int) -> Any:
    """Recordings whose every file arrived count as downloaded; the job is
    finished when nothing is left. just_finished: by this call."""
    before = await conn.fetchval(
        "SELECT outcome FROM portal_batches WHERE id = $1 FOR UPDATE", job_id)
    await conn.execute("""
        UPDATE portal_batch_files bf SET outcome = 'sent'
         WHERE bf.batch_id = $1 AND bf.outcome <> 'sent'
           AND EXISTS (SELECT 1 FROM portal_batch_parts p
                        WHERE p.batch_id = bf.batch_id AND p.position = bf.position)
           AND NOT EXISTS (SELECT 1 FROM portal_batch_parts p
                            WHERE p.batch_id = bf.batch_id AND p.position = bf.position
                              AND p.outcome <> 'sent')
    """, job_id)
    return await conn.fetchrow("""
        UPDATE portal_batches b SET
               files_done = (SELECT count(*) FROM portal_batch_files
                              WHERE batch_id = b.id AND outcome = 'sent'),
               files_failed = (SELECT count(DISTINCT position) FROM portal_batch_parts
                                WHERE batch_id = b.id AND outcome = 'failed'),
               bytes_sent = (SELECT COALESCE(sum(bytes), 0) FROM portal_batch_parts
                              WHERE batch_id = b.id AND outcome = 'sent'),
               progress_at = now(),
               outcome = CASE WHEN b.outcome = 'started' AND NOT EXISTS (
                                  SELECT 1 FROM portal_batch_parts
                                   WHERE batch_id = b.id AND outcome <> 'sent')
                              THEN 'completed' ELSE b.outcome END,
               finished_at = CASE WHEN b.outcome = 'started' AND NOT EXISTS (
                                  SELECT 1 FROM portal_batch_parts
                                   WHERE batch_id = b.id AND outcome <> 'sent')
                              THEN now() ELSE b.finished_at END
         WHERE id = $1
     RETURNING *, (outcome = 'completed' AND $2::text = 'started') AS just_finished
    """, job_id, before)


@router.post("/jobs/{job_id}/files/{position}/{kind}/done")
async def file_arrived(job_id: int, position: int, kind: str, body: Arrived,
                       request: Request):
    """The page wrote the whole file: it counts once its fingerprint is the archived one."""
    person = await bulk._person(request, write=True)
    try:
        batch, files = await _job(person, job_id)
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    f = files.get(position)
    if f is None or f.get("missing") or kind not in KINDS:
        raise HTTPException(status_code=410, detail="No longer part of this download.")
    want = _plain_sha(f, kind)
    if want is None:                              # a lab result: as the server makes it now
        try:
            want = hashlib.sha256(await _small_body(f, kind)).hexdigest()
        except downloads._Gone as gone:
            raise HTTPException(status_code=gone.status, detail=gone.message)
    ok = body.sha256 == want
    async with portal._pool().acquire() as conn:
        async with conn.transaction():
            part = await conn.fetchrow("""
                UPDATE portal_batch_parts SET
                       outcome = CASE WHEN $4 THEN 'sent'
                                      WHEN attempts + 1 >= $6 THEN 'failed'
                                      ELSE 'waiting' END,
                       attempts = attempts + CASE WHEN $4 THEN 0 ELSE 1 END,
                       bytes = CASE WHEN $4 THEN $5 ELSE bytes END,
                       last_error = CASE WHEN $4 THEN NULL
                                         ELSE 'the file written did not match its '
                                              'fingerprint; downloaded again from the start'
                                    END,
                       updated_at = now()
                 WHERE batch_id = $1 AND position = $2 AND kind = $3
             RETURNING outcome, attempts
            """, job_id, position, kind, ok, body.bytes, GIVE_UP_AFTER)
            if part is None:
                raise HTTPException(status_code=404, detail="No such file in this download.")
            job = await _settle(conn, job_id)
            counts = await _counts(conn, job_id)
    if job is not None and job["just_finished"]:
        await api_v2._repo().audit(
            event_type="recordings.job_downloaded", actor_type="admin", actor_id=person.email,
            detail={"job": job_id, "recordings": job["files_done"],
                    "bytes": job["bytes_sent"]})
    return {"ok": ok, "outcome": part["outcome"], "attempts": part["attempts"],
            "job": _job_json(job, counts) if job is not None else None}


@router.post("/jobs/{job_id}/files/{position}/{kind}/failed")
async def file_failed(job_id: int, position: int, kind: str, body: Failed,
                      request: Request):
    """One try that did not work, kept with its reason; gave_up sets the file aside."""
    person = await bulk._person(request, write=True)
    try:
        await _job(person, job_id)
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    async with portal._pool().acquire() as conn:
        async with conn.transaction():
            part = await conn.fetchrow("""
                UPDATE portal_batch_parts
                   SET attempts = attempts + 1, last_error = NULLIF($4, ''),
                       outcome = CASE WHEN $5 OR attempts + 1 >= $6 THEN 'failed'
                                      ELSE outcome END,
                       updated_at = now()
                 WHERE batch_id = $1 AND position = $2 AND kind = $3 AND outcome <> 'sent'
             RETURNING outcome, attempts
            """, job_id, position, kind, body.error.strip()[:400], body.gave_up,
                GIVE_UP_AFTER)
            await _settle(conn, job_id)
    if part is None:
        return {"ok": True, "outcome": "sent"}
    return {"ok": True, "outcome": part["outcome"], "attempts": part["attempts"]}


@router.post("/jobs/{job_id}/retry")
async def retry_failed(job_id: int, request: Request):
    """The files set aside go back in the queue, with their tries from nought."""
    person = await bulk._person(request, write=True)
    try:
        await _job(person, job_id)
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    async with portal._pool().acquire() as conn:
        async with conn.transaction():
            n = await conn.fetchval("""
                WITH back AS (
                    UPDATE portal_batch_parts SET outcome = 'waiting', attempts = 0,
                                                  updated_at = now()
                     WHERE batch_id = $1 AND outcome = 'failed' RETURNING 1)
                SELECT count(*) FROM back
            """, job_id)
            await conn.execute("""
                UPDATE portal_batches SET outcome = 'started', finished_at = NULL
                 WHERE id = $1 AND outcome = 'completed' AND $2 > 0
            """, job_id, n)
            await _settle(conn, job_id)
    _jobs.pop(job_id, None)
    return {"ok": True, "back": int(n)}


@router.post("/jobs/{job_id}/stop")
async def stop_job(job_id: int, request: Request):
    """The person no longer wants this download. What arrived stays theirs; nothing
    is deleted on the PC or the server."""
    person = await bulk._person(request, write=True)
    try:
        await _job(person, job_id, fresh=True)
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    async with portal._pool().acquire() as conn:
        await conn.execute("""
            UPDATE portal_batches SET outcome = 'abandoned', finished_at = now(),
                                      reason = 'stopped by the person'
             WHERE id = $1 AND outcome = 'started'
        """, job_id)
    _jobs.pop(job_id, None)
    await api_v2._repo().audit(
        event_type="recordings.job_stopped", actor_type="admin", actor_id=person.email,
        detail={"job": job_id})
    return {"ok": True}


__all__ = ["router"]
