"""
Listening progress and a content rating, per recording (12 Dec 2026).

The owner asked for two things on the dashboard's Recordings panel:

* Fully heard. The player reports which seconds of a recording a person has
  actually played (not skipped past). Once 95% of them have been played, the
  recording's patient ID is marked for that person, so the team can see what
  is still to be listened to.
* Content. A researcher (their own hospitals) or an admin rates what a
  recording holds: Good, Mediocre or Bad content. One rating per recording,
  the latest wins; every rating, change and clearing is kept in a log.

Who may do either is who may play the recording (downloads.may_download):
admins, and researchers for the hospitals assigned to them. Data collectors
and CMED staff see neither. Additions only (migration 060): nothing else on
the server reads or changes because of these tables.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import api_v2

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2/dashboard", tags=["dashboard"])

RATINGS = ("good", "mediocre", "bad")
REVIEWERS = ("admin", "researcher")
# Heard to the end: this share of the recording's seconds played.
FULLY_HEARD = 0.95
MAX_SECONDS = 14400                     # 4 hours; the table refuses more
MAX_RANGES = 500

# The Recordings panel's "Review" menu (dashboard.recordings, review=).
REVIEW_FILTERS = ("unheard", "heard", "good", "mediocre", "bad", "unrated")


def part_key(part: Optional[int]) -> int:
    """The patient file played: its number when there are several, else 0."""
    return int(part) if part else 0


# ------------------------------------------------------------------ the heard bits

def _empty(seconds: int) -> bytearray:
    return bytearray((seconds + 7) // 8)


def mark(bits: bytearray, start: int, end: int) -> None:
    """Seconds start .. end-1 heard."""
    for i in range(max(0, start), min(end, len(bits) * 8)):
        bits[i >> 3] |= 0x80 >> (i & 7)


def count(bits: bytes) -> int:
    return sum(bin(b).count("1") for b in bits)


def merge(old: Optional[bytes], old_seconds: int, seconds: int,
          ranges: List[Tuple[int, int]]) -> Tuple[int, bytearray]:
    """The recording's length (the longer of the two reports) and its heard
    bits: what was kept, with these ranges added."""
    length = max(int(old_seconds or 0), seconds)
    bits = _empty(length)
    if old:
        bits[:len(old)] = old[:len(bits)]
    for start, end in ranges:
        mark(bits, start, min(end, length))
    return length, bits


def is_fully_heard(heard_seconds: int, seconds: int) -> bool:
    return seconds > 0 and heard_seconds >= math.ceil(seconds * FULLY_HEARD - 1e-9)


# ------------------------------------------------------------------ who

async def reviewer(request: Request):
    """The signed-in admin or researcher behind a change; refused otherwise."""
    import portal
    person = await portal.person_for(request)
    if person is None:
        raise HTTPException(status_code=401,
                            detail="Sign in with Google to rate or mark recordings.")
    if person.role not in REVIEWERS:
        raise HTTPException(status_code=403,
                            detail="Rating and listening are for researchers and admins.")
    portal.check_csrf(request)
    return person


async def _may_review(person, session_id: str) -> Tuple[str, Dict[str, Any]]:
    """The recording's ID and row, after checking this person may play it."""
    import downloads
    sid = api_v2._sid(session_id)
    session = await api_v2._repo().get_session(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="No such recording.")
    try:
        await downloads.may_download(person, "audio", session.get("hospital_id"))
    except downloads._Refused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message)
    return sid, session


def _pool():
    repo = api_v2._repo()
    pool = getattr(repo, "_pool", None)
    if pool is None:
        raise HTTPException(status_code=503, detail="this needs the database")
    return pool


# ------------------------------------------------------------------ routes

class HeardReport(BaseModel):
    part: Optional[int] = Field(None, ge=0, le=999)
    # The audio's length as the player knows it.
    seconds: float = Field(..., gt=0, le=MAX_SECONDS)
    # Whole seconds played since the last report: [start, end) pairs.
    ranges: List[Tuple[int, int]] = Field(default_factory=list, max_length=MAX_RANGES)


@router.post("/recordings/{session_id}/heard")
async def report_heard(session_id: str, body: HeardReport, request: Request):
    """The player's report of what this person has just listened to."""
    person = await reviewer(request)
    sid, _ = await _may_review(person, session_id)
    part = part_key(body.part)
    seconds = max(1, min(MAX_SECONDS, int(math.ceil(body.seconds))))
    ranges = [(max(0, int(a)), min(seconds, int(b))) for a, b in body.ranges if b > a]
    async with _pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO recording_listens (session_id, part_no, email, seconds, heard)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (session_id, part_no, email) DO NOTHING
            """, sid, part, person.email, seconds, bytes(_empty(seconds)))
            row = await conn.fetchrow("""
                SELECT seconds, heard, fully_heard_at FROM recording_listens
                 WHERE session_id = $1 AND part_no = $2 AND email = $3 FOR UPDATE
            """, sid, part, person.email)
            length, bits = merge(row["heard"], row["seconds"], seconds, ranges)
            heard = count(bits)
            done = row["fully_heard_at"]
            row = await conn.fetchrow("""
                UPDATE recording_listens
                   SET seconds = $4, heard = $5, heard_seconds = $6, updated_at = now(),
                       fully_heard_at = COALESCE(fully_heard_at,
                                                 CASE WHEN $7 THEN now() END)
                 WHERE session_id = $1 AND part_no = $2 AND email = $3
             RETURNING fully_heard_at
            """, sid, part, person.email, length, bytes(bits), heard,
                is_fully_heard(heard, length))
    full_at = row["fully_heard_at"]
    if full_at is not None and done is None:
        logger.info("%s heard %s (part %s) to the end", person.email, sid, part)
    return {"session_id": sid, "part": part, "seconds": length, "heard_seconds": heard,
            "heard_pct": round(100 * heard / length) if length else 0,
            "fully_heard_at": full_at.isoformat() if full_at else None}


class RatingChoice(BaseModel):
    rating: Optional[str] = Field(None, pattern=r"^(good|mediocre|bad)$")


@router.put("/recordings/{session_id}/rating")
async def set_rating(session_id: str, body: RatingChoice, request: Request):
    """Good, Mediocre or Bad content - or none (rating null clears it)."""
    person = await reviewer(request)
    sid, _ = await _may_review(person, session_id)
    async with _pool().acquire() as conn:
        async with conn.transaction():
            if body.rating:
                row = await conn.fetchrow("""
                    INSERT INTO recording_ratings (session_id, rating, email)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (session_id) DO UPDATE
                       SET rating = EXCLUDED.rating, email = EXCLUDED.email, rated_at = now()
                 RETURNING rating, email, rated_at
                """, sid, body.rating, person.email)
            else:
                row = None
                await conn.execute("DELETE FROM recording_ratings WHERE session_id = $1", sid)
            await conn.execute("""
                INSERT INTO recording_rating_log (session_id, rating, email) VALUES ($1, $2, $3)
            """, sid, body.rating, person.email)
    return {"session_id": sid, "review": _review(row)}


def _review(row) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {"rating": row["rating"], "by": row["email"],
            "at": row["rated_at"].isoformat() if row["rated_at"] else None}


# ------------------------------------------------------------------ the Recordings panel

def heard_by_me(me: str) -> str:
    """SQL, true when the person whose email is the parameter `me` (written
    as a placeholder like $5) has heard every patient file of recording s to
    the end - the whole recording when it was not cut."""
    return f"""(CASE WHEN (SELECT count(*) FROM consultation_parts cp
                            WHERE cp.session_id = s.session_id) > 1
        THEN NOT EXISTS (SELECT 1 FROM consultation_parts cp
                          WHERE cp.session_id = s.session_id
                            AND NOT EXISTS (SELECT 1 FROM recording_listens l
                                             WHERE l.session_id = s.session_id
                                               AND l.part_no = cp.part_no AND l.email = {me}::text
                                               AND l.fully_heard_at IS NOT NULL))
        ELSE EXISTS (SELECT 1 FROM recording_listens l
                      WHERE l.session_id = s.session_id AND l.part_no = 0
                        AND l.email = {me}::text AND l.fully_heard_at IS NOT NULL) END)"""


def rated(rating: Optional[str]) -> str:
    """SQL: recording s has this rating (None: has none)."""
    if rating is None:
        return ("NOT EXISTS (SELECT 1 FROM recording_ratings rr "
                "WHERE rr.session_id = s.session_id)")
    assert rating in RATINGS
    return ("EXISTS (SELECT 1 FROM recording_ratings rr WHERE rr.session_id = s.session_id "
            f"AND rr.rating = '{rating}')")


def filter_clause(review: Optional[str], me: Optional[str]) -> Optional[str]:
    """The Review menu's choice as SQL, or None when it does not apply. `me`
    is the placeholder of the viewer's email; "heard" needs a signed-in person."""
    if review in RATINGS:
        return rated(review)
    if review == "unrated":
        return rated(None)
    if review in ("heard", "unheard") and me:
        clause = heard_by_me(me)
        return clause if review == "heard" else f"(NOT {clause})"
    return None


def count_columns(me: Optional[str]) -> str:
    """SQL select-list: how many of the chosen recordings are in each Review state."""
    cols = [f"count(*) FILTER (WHERE {rated(r)}) AS review_{r}" for r in RATINGS]
    cols.append(f"count(*) FILTER (WHERE {rated(None)}) AS review_unrated")
    if me:
        cols.append(f"count(*) FILTER (WHERE {heard_by_me(me)}) AS review_heard")
    return ", ".join(cols)


async def fields_for(conn, ids: List[str], me: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """
    Per recording: `review` (its rating, by whom, when), `heard` (this
    person's progress per patient file: {"0": {"pct", "full_at"}}) and
    `heard_by` (everyone who has heard a file of it to the end).
    """
    out: Dict[str, Dict[str, Any]] = {sid: {"review": None, "heard": {}, "heard_by": []}
                                      for sid in ids}
    if not ids:
        return out
    for row in await conn.fetch("""
        SELECT session_id, rating, email, rated_at FROM recording_ratings
         WHERE session_id = ANY($1::text[])
    """, ids):
        out[row["session_id"]]["review"] = _review(row)
    for row in await conn.fetch("""
        SELECT session_id, part_no, email, seconds, heard_seconds, fully_heard_at
          FROM recording_listens WHERE session_id = ANY($1::text[])
         ORDER BY fully_heard_at NULLS LAST
    """, ids):
        entry = out[row["session_id"]]
        full_at = row["fully_heard_at"].isoformat() if row["fully_heard_at"] else None
        if me and row["email"] == me:
            entry["heard"][str(row["part_no"])] = {
                "pct": round(100 * row["heard_seconds"] / row["seconds"]) if row["seconds"] else 0,
                "full_at": full_at}
        if full_at:
            entry["heard_by"].append({"by": row["email"], "part": row["part_no"],
                                      "at": full_at})
    return out


def without_review(row: Dict[str, Any]) -> Dict[str, Any]:
    """Data collectors and CMED staff see none of it."""
    return {k: v for k, v in row.items() if k not in ("review", "heard", "heard_by")}
