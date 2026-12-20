"""
The hospital team: who adds the data collectors (30 Nov 2026).

The owner (an admin) keeps every power. Until now the owner also added every
one of the 22 data collectors by hand, and moved them between hospitals.

20 Dec 2026 (the owner): researchers run the whole Data collectors page, at
EVERY hospital, not only those they look after - collectors are shortlisted
for good and move between hospitals, and every move fell to the owner. A
researcher may now:

    * add a data collector at any hospital, with their DC ID (and name, phone);
    * move a data collector to another hospital;
    * take a data collector off;
    * correct a collector's official name, DC ID and phone.

A researcher may still never touch an admin, CMED staff or another
researcher. Every change is audited with who made it, and the owner gets one
short Telegram message for each change a researcher makes.

A collector is given a hospital, not a "place". Underneath, a hospital's
collectors share a place (its shift times, 036): the hospital's own place, or
one made for it here.

Admins (and the admin key) may do all of this for any hospital. Collectors and
CMED staff may do none of it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

import api_v2
import portal

logger = logging.getLogger(__name__)

# Under /api/v2/dashboard: the gateway already asks for the Google sign-in there.
router = APIRouter(prefix="/api/v2/dashboard/team", tags=["team"])

EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
ROLE_NAMES = {"admin": "an admin", "cmed": "CMED staff", "researcher": "a researcher"}


@dataclass(frozen=True)
class Lead:
    """Who is asking: an admin (every hospital) or a researcher (their own)."""
    email: str
    role: str
    hospitals: Optional[Set[str]]          # None: every hospital

    def may(self, hospital_ids) -> bool:
        if self.hospitals is None:
            return True
        hospital_ids = set(hospital_ids)
        return bool(hospital_ids) and hospital_ids <= self.hospitals


async def _lead(request: Request, x_admin_key: Optional[str]) -> Lead:
    if x_admin_key:
        api_v2._check_static_key(x_admin_key, "AIMS_ADMIN_KEY", "admin")
        return Lead("admin key", "admin", None)
    person = await portal.person_for(request)
    if person is None:
        raise HTTPException(status_code=401, detail="sign in first")
    portal.check_csrf(request)
    if person.role == "admin":
        return Lead(person.email, "admin", None)
    if person.role == "researcher":
        # 20 Dec 2026: every hospital (the owner's rule above).
        return Lead(person.email, "researcher", None)
    raise HTTPException(status_code=403,
                        detail="only admins and researchers look after data collectors")


def _pool():
    return portal._pool()


# ------------------------------------------------------------------ places

async def collector_hospitals(conn, place_id: Optional[int]) -> List[str]:
    """The hospitals a collector's place covers (none: an unplaced collector)."""
    if place_id is None:
        return []
    rows = await conn.fetch("SELECT hospital_id FROM place_hospitals WHERE place_id = $1 "
                            "AND removed_at IS NULL ORDER BY hospital_id", place_id)
    return [r["hospital_id"] for r in rows]


async def place_for_hospital(conn, hospital_id: str, by: str) -> Dict[str, Any]:
    """
    The hospital's own place - covering this hospital and no other - with the
    most collectors; made, with the usual shift times, when there is none.
    """
    row = await conn.fetchrow("""
        SELECT p.place_id, p.name FROM places p
         WHERE p.hidden_at IS NULL
           AND EXISTS (SELECT 1 FROM place_hospitals h WHERE h.place_id = p.place_id
                          AND h.hospital_id = $1 AND h.removed_at IS NULL)
           AND NOT EXISTS (SELECT 1 FROM place_hospitals h WHERE h.place_id = p.place_id
                              AND h.hospital_id <> $1 AND h.removed_at IS NULL)
         ORDER BY (SELECT count(*) FROM portal_people c WHERE c.place_id = p.place_id
                      AND c.role = 'collector' AND c.removed_at IS NULL) DESC, p.place_id
         LIMIT 1
    """, hospital_id)
    if row is not None:
        return dict(row)
    async with conn.transaction():
        name = hospital_id
        if await conn.fetchval("SELECT 1 FROM places WHERE name = $1", name):
            name = f"{hospital_id} (hospital)"
        place_id = await conn.fetchval("""
            INSERT INTO places (name, morning_start, morning_end, evening_start, evening_end,
                                created_by)
            VALUES ($1, '08:00', '14:00', '14:30', '20:30', $2) RETURNING place_id
        """, name, by)
        await conn.execute("INSERT INTO place_hospitals (place_id, hospital_id) VALUES ($1, $2)",
                           place_id, hospital_id)
    await portal._audit("collector.place_saved", by, {"place_id": place_id, "name": name,
                                                      "for_hospital": hospital_id})
    return {"place_id": place_id, "name": name}


# ------------------------------------------------------------------ telling the owner

async def tell_owner(text: str) -> None:
    """One quiet Telegram message to the owner, when they have connected it. Never raises."""
    owner = portal.owner_email()
    if not owner:
        return
    try:
        async with _pool().acquire() as conn:
            chat = await conn.fetchval("SELECT chat_id FROM collector_telegram WHERE email = $1",
                                       owner)
        if chat is None:
            return
        import collectors
        await collectors.send_telegram_message(int(chat), text, silent=True)
    except Exception as exc:
        logger.warning("Could not tell the owner (%s): %s", text[:80], exc)


# ------------------------------------------------------------------ reading

@router.get("")
async def team(request: Request, x_admin_key: Optional[str] = Header(None)):
    """
    Each hospital the asker looks after (an admin: every working hospital),
    with its data collectors and its researchers. An admin also sees the
    collectors whose place covers no hospital - they see and hear nothing.
    """
    lead = await _lead(request, x_admin_key)
    async with _pool().acquire() as conn:
        hospitals = await conn.fetch(
            "SELECT hospital_id, name FROM hospitals WHERE active ORDER BY hospital_id")
        links = await conn.fetch("SELECT place_id, hospital_id FROM place_hospitals "
                                 "WHERE removed_at IS NULL")
        people = await conn.fetch("""
            SELECT p.email, p.role, p.display_name, p.official_name, p.collector_code,
                   p.phone, p.place_id, p.added_by, p.added_at, p.last_signed_in,
                   (t.email IS NOT NULL) AS telegram,
                   (SELECT s.shift FROM collector_shifts s WHERE s.email = p.email
                       AND s.ended_at IS NULL ORDER BY s.started_at DESC LIMIT 1) AS on_shift
              FROM portal_people p LEFT JOIN collector_telegram t ON t.email = p.email
             WHERE p.removed_at IS NULL AND p.role IN ('collector', 'researcher')
             ORDER BY lower(coalesce(p.official_name, p.display_name, p.email))
        """)
        watching = await conn.fetch("SELECT email, hospital_id FROM researcher_hospitals "
                                    "WHERE removed_at IS NULL")
    covers: Dict[int, List[str]] = {}
    for r in links:
        covers.setdefault(r["place_id"], []).append(r["hospital_id"])
    names = {p["email"]: p for p in people}

    def collector(p) -> Dict[str, Any]:
        return {"email": p["email"], "display_name": p["display_name"],
                "official_name": p["official_name"], "collector_code": p["collector_code"],
                "phone": p["phone"], "telegram": p["telegram"], "on_shift": p["on_shift"],
                "added_by": p["added_by"],
                "added_at": p["added_at"].isoformat() if p["added_at"] else None,
                "last_signed_in": p["last_signed_in"].isoformat() if p["last_signed_in"] else None,
                "hospitals": covers.get(p["place_id"], [])}

    collectors = [p for p in people if p["role"] == "collector"]
    out = []
    for h in hospitals:
        hid = h["hospital_id"]
        if not lead.may([hid]):
            continue
        out.append({
            "hospital_id": hid, "name": h["name"],
            "collectors": [collector(p) for p in collectors
                           if hid in covers.get(p["place_id"], [])],
            "researchers": [{"email": r["email"],
                             "name": (names.get(r["email"]) or {}).get("display_name")}
                            for r in watching if r["hospital_id"] == hid
                            and (names.get(r["email"]) or {}).get("role") == "researcher"]})
    answer: Dict[str, Any] = {"role": lead.role, "hospitals": out,
                              # 20 Dec 2026: researchers place these too.
                              "unplaced": [collector(p) for p in collectors
                                           if not covers.get(p["place_id"])]}
    if lead.role == "admin":
        answer["added_by_count"] = {}
        for p in collectors:
            answer["added_by_count"][p["added_by"] or ""] = \
                answer["added_by_count"].get(p["added_by"] or "", 0) + 1
    return answer


# ------------------------------------------------------------------ changing

class AddRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254, pattern=EMAIL)
    hospital_id: str = Field(..., min_length=1, max_length=64)
    # 20 Dec 2026: the DC ID (and name, phone) come with the collector.
    collector_code: Optional[str] = Field(None, max_length=60)
    official_name: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=40)


class MoveRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    hospital_id: str = Field(..., min_length=1, max_length=64)


class WhoRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


class DetailsRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    official_name: Optional[str] = Field(None, max_length=200)
    collector_code: Optional[str] = Field(None, max_length=60)
    phone: Optional[str] = Field(None, max_length=40)


async def _collector(conn, email: str, lead: Lead) -> Dict[str, Any]:
    """A data collector this asker may change, with the hospitals they cover."""
    row = await conn.fetchrow("SELECT email, role, place_id FROM portal_people "
                              "WHERE email = $1 AND removed_at IS NULL", email)
    if row is None:
        raise HTTPException(status_code=404, detail="no such person")
    if row["role"] != "collector":
        raise HTTPException(status_code=403,
                            detail=f"{email} is {ROLE_NAMES.get(row['role'], row['role'])}, "
                                   "not a data collector; only the owner changes that")
    hospitals = await collector_hospitals(conn, row["place_id"])
    if not lead.may(hospitals):
        raise HTTPException(status_code=403,
                            detail=f"{email} is a data collector at "
                                   f"{', '.join(hospitals) or 'no hospital'}, "
                                   "which you do not look after")
    return {**dict(row), "hospitals": hospitals}


async def _hospital_name(conn, hospital_id: str) -> str:
    return await conn.fetchval("SELECT coalesce(name, hospital_id) FROM hospitals "
                               "WHERE hospital_id = $1", hospital_id) or hospital_id


@router.post("/collectors")
async def add_collector(body: AddRequest, request: Request,
                        x_admin_key: Optional[str] = Header(None)):
    """Give a Google account a data collector's access, at one hospital."""
    lead = await _lead(request, x_admin_key)
    email = body.email.strip().lower()
    hospital_id = body.hospital_id.strip()
    if email == portal.owner_email():
        raise HTTPException(status_code=409, detail="the owner is always an admin")
    async with _pool().acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM hospitals WHERE hospital_id = $1 AND active",
                                   hospital_id):
            raise HTTPException(status_code=404, detail="no such hospital")
        if not lead.may([hospital_id]):
            raise HTTPException(status_code=403,
                                detail=f"you do not look after {hospital_id}; "
                                       "the owner assigns hospitals to researchers")
        existing = await conn.fetchrow("SELECT role, place_id FROM portal_people "
                                       "WHERE email = $1 AND removed_at IS NULL", email)
        moved_from: List[str] = []
        if existing is not None:
            if existing["role"] != "collector":
                raise HTTPException(
                    status_code=409,
                    detail=f"{email} is {ROLE_NAMES.get(existing['role'], existing['role'])}; "
                           "only the owner changes that (People page)")
            moved_from = await collector_hospitals(conn, existing["place_id"])
            if moved_from and not lead.may(moved_from):
                raise HTTPException(
                    status_code=403,
                    detail=f"{email} is already a data collector at {', '.join(moved_from)}; "
                           "ask the owner or that hospital's researcher")
        if body.collector_code and body.collector_code.strip():
            import watchers
            try:
                code = watchers.clean_code(body.collector_code)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            holder = await conn.fetchval(
                "SELECT email FROM portal_people WHERE removed_at IS NULL AND email <> $1 "
                "AND upper(collector_code) = upper($2)", email, code)
            if holder:
                raise HTTPException(status_code=409,
                                    detail=f"DC ID {code} already belongs to {holder}")
        place = await place_for_hospital(conn, hospital_id, lead.email)
        await conn.execute("""
            INSERT INTO portal_people (email, role, added_by, place_id)
            VALUES ($1, 'collector', $2, $3)
            ON CONFLICT (email) DO UPDATE
               SET role = 'collector', added_by = EXCLUDED.added_by, added_at = now(),
                   place_id = EXCLUDED.place_id, removed_at = NULL, removed_by = NULL,
                   collector_code = CASE WHEN EXISTS (
                       SELECT 1 FROM portal_people o
                        WHERE o.email <> portal_people.email AND o.removed_at IS NULL
                          AND upper(o.collector_code) = upper(portal_people.collector_code))
                       THEN NULL ELSE portal_people.collector_code END
        """, email, lead.email, place["place_id"])
        details = None
        if any(v is not None and str(v).strip() for v in
               (body.collector_code, body.official_name, body.phone)):
            import watchers
            details = await watchers.save_details(
                conn, email,
                body.official_name if body.official_name and body.official_name.strip() else None,
                body.collector_code if body.collector_code and body.collector_code.strip() else None,
                body.phone if body.phone and body.phone.strip() else None)
        hospital = await _hospital_name(conn, hospital_id)
    await portal._audit("portal.person_added", lead.email, {
        "email": email, "role": "collector", "place_id": place["place_id"],
        "hospital_id": hospital_id, "by_role": lead.role, "via": "team",
        "moved_from": moved_from or None,
        "id": (details or {}).get("collector_code")})
    invited, invite_error = await portal._invite(email, "collector", lead.email, hospital)
    if lead.role != "admin":
        await tell_owner(f"\U0001F465 {lead.email} added data collector {email} at {hospital}"
                         + (f" (moved from {', '.join(moved_from)})" if moved_from else ""))
    answer = {"status": "added", "email": email, "hospital_id": hospital_id,
              "place_id": place["place_id"], "invited": invited,
              "link": portal._base() + "/dashboard", **(details or {})}
    if not invited:
        answer["invite_error"] = invite_error
    return answer


@router.post("/collectors/move")
async def move_collector(body: MoveRequest, request: Request,
                         x_admin_key: Optional[str] = Header(None)):
    """
    20 Dec 2026: move a data collector to another hospital. Their account, DC
    ID, phone and Telegram stay; from now on they see and hear that hospital.
    """
    lead = await _lead(request, x_admin_key)
    email = body.email.strip().lower()
    hospital_id = body.hospital_id.strip()
    async with _pool().acquire() as conn:
        found = await _collector(conn, email, lead)
        if not await conn.fetchval("SELECT 1 FROM hospitals WHERE hospital_id = $1 AND active",
                                   hospital_id):
            raise HTTPException(status_code=404, detail="no such hospital")
        if found["hospitals"] == [hospital_id]:
            raise HTTPException(status_code=409, detail=f"{email} is already at {hospital_id}")
        place = await place_for_hospital(conn, hospital_id, lead.email)
        await conn.execute("UPDATE portal_people SET place_id = $2 "
                           "WHERE email = $1 AND removed_at IS NULL", email, place["place_id"])
        hospital = await _hospital_name(conn, hospital_id)
    await portal._audit("portal.person_moved", lead.email, {
        "email": email, "role": "collector", "from": found["hospitals"],
        "hospital_id": hospital_id, "place_id": place["place_id"],
        "by_role": lead.role, "via": "team"})
    if lead.role != "admin":
        await tell_owner(f"\U0001F465 {lead.email} moved data collector {email} from "
                         f"{', '.join(found['hospitals']) or 'no hospital'} to {hospital}")
    return {"status": "moved", "email": email, "hospital_id": hospital_id,
            "from": found["hospitals"], "place_id": place["place_id"]}


@router.post("/collectors/remove")
async def remove_collector(body: WhoRequest, request: Request,
                           x_admin_key: Optional[str] = Header(None)):
    """Take a data collector off: their access ends now, on every device (marked, kept)."""
    lead = await _lead(request, x_admin_key)
    email = body.email.strip().lower()
    async with _pool().acquire() as conn:
        found = await _collector(conn, email, lead)
        async with conn.transaction():
            await conn.execute("UPDATE portal_people SET removed_at = now(), removed_by = $2 "
                               "WHERE email = $1 AND removed_at IS NULL", email, lead.email)
            await conn.execute("UPDATE portal_sessions SET ended_at = now() "
                               "WHERE email = $1 AND ended_at IS NULL", email)
    await portal._audit("portal.person_removed", lead.email, {
        "email": email, "role": "collector", "hospitals": found["hospitals"],
        "by_role": lead.role, "via": "team"})
    if lead.role != "admin":
        await tell_owner(f"\U0001F465 {lead.email} took data collector {email} off "
                         f"{', '.join(found['hospitals'])}")
    return {"status": "removed", "email": email}


@router.post("/collectors/details")
async def collector_details(body: DetailsRequest, request: Request,
                            x_admin_key: Optional[str] = Header(None)):
    """Correct a data collector's official name, lab ID or phone (None: leave as is)."""
    lead = await _lead(request, x_admin_key)
    email = body.email.strip().lower()
    import watchers
    async with _pool().acquire() as conn:
        await _collector(conn, email, lead)
        saved = await watchers.save_details(conn, email, body.official_name,
                                            body.collector_code, body.phone)
    await portal._audit("person.details", lead.email, {
        "email": email, "id": saved["collector_code"], "by_role": lead.role, "via": "team"})
    return {"status": "saved", **saved}


__all__ = ["router", "Lead", "place_for_hospital", "collector_hospitals", "tell_owner"]
