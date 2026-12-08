"""
The portal: who may open the dashboard and the database viewer.

Google says who someone is; this server decides whether they may come in.

    /auth/login      to Google (OpenID Connect, authorization code + PKCE)
    /auth/callback   Google's answer: the ID token's signature, audience,
                     issuer, nonce and verified email are checked, then the
                     email is looked up in portal_people. Allowed: a session
                     cookie (8 hours). Not on the list: refused, and logged
    /auth/check      what the gateway asks before /dashboard, /db/ and the
                     admin routes (Caddy forward_auth): 200 with the person's
                     email and role, a redirect to sign in, or 403
    /auth/me         who is signed in (the dashboard asks)
    /auth/logout     ends the session

Roles: admin (everything, and managing people) and researcher (look, never
change); cmed and collector (see 036, 049); auditor (056: the audit dashboard
on the gateway's :8444 door and nothing else - /auth/check-audit). Each person can also have their own read-only database login for
the viewer (r_<name>_<hash>), made here and usable only behind their own
Google sign-in: the gateway passes it on as X-Portal-Db-User, and the viewer
accepts no other name from them. Its password is shown once, never stored. The owner (AIMS_PORTAL_OWNER_EMAIL) is always an admin, so the portal
cannot lock its owner out. Removing a person ends their sessions at once.

A browser signed in by cookie must send X-AIMS-Portal on anything that is not
a GET: a page on another site can make a browser send the cookie, but not a
custom header, so a session can never be used to change something from
elsewhere. The admin key (X-Admin-Key) still works for the tools and the
loopback door; it never involves a browser.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import re
import logging
import os
import secrets
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

import environment
import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

router = APIRouter(tags=["portal"])

GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_KEYS = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ["https://accounts.google.com", "accounts.google.com"]

# The beta server (deploy/uiu/BETA_SERVER.md) is the same name on port 9443.
# A cookie ignores the port, so beta's must have a name of its own, or signing
# in to one would sign the browser out of the other.
COOKIE = os.getenv("AIMS_PORTAL_COOKIE", "").strip() or "aims_portal"
SESSION_SECONDS = 8 * 3600
LOGIN_MINUTES = 10
ROLES = ("admin", "cmed", "researcher", "collector", "auditor")
# 056 (1 Dec 2026): an auditor signs in with Google like everyone else but
# opens only the audit dashboard (the gateway's :8444 door, /auth/check-audit)
# and its transcripts. To every other part of the server an auditor is not
# signed in at all: person_for() never returns one.
AUDIT_ROLES = ("auditor", "admin")
CSRF_HEADER = "x-aims-portal"
ADMIN_PATHS = ("/api/v2/admin",)
# 036: what a data collector may never open - the database viewer and the
# admin routes. Downloads refuse them in downloads.py and bulk.py.
COLLECTOR_REFUSED = ("/db", "/api/v2/admin", "/api/v2/dashboard/bulk")
# 049 (23 Nov 2026): CMED staff see every hospital and download the clinical
# record (JSON), nothing else - no audio one at a time or in batches (a batch
# is audio only), no admin tools, no database viewer. downloads.py refuses
# them the audio and dashboard.py the CSV files as well.
CMED_REFUSED = ("/db", "/api/v2/admin", "/api/v2/dashboard/bulk")


@dataclass(frozen=True)
class Person:
    email: str
    role: str
    db_user: Optional[str] = None
    # 036: a data collector's place; None for admins and researchers.
    place_id: Optional[int] = None


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def configured() -> bool:
    return bool(_env("AIMS_GOOGLE_CLIENT_ID") and _env("AIMS_GOOGLE_CLIENT_SECRET")
                and _env("AIMS_PUBLIC_HOST"))


def owner_email() -> str:
    return _env("AIMS_PORTAL_OWNER_EMAIL").lower()


def _base() -> str:
    return "https://" + _env("AIMS_PUBLIC_HOST")


def redirect_uri() -> str:
    return _base() + "/auth/callback"


def _pool():
    import api_v2
    repo = api_v2.ctx.repo
    pool = getattr(repo, "_pool", None)
    if pool is None:
        raise HTTPException(status_code=503, detail="the portal needs the database")
    return pool


def _sha(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def safe_next(path: Optional[str]) -> str:
    """Only a path on this site: never another site, whatever was asked for."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path \
            or path.startswith("/auth/"):
        return "/dashboard"
    return path[:500]


async def _audit(event: str, actor: str, detail: Dict[str, Any]) -> None:
    try:
        import api_v2
        await api_v2._repo().audit(event_type=event, actor_type="admin", actor_id=actor,
                                   detail=detail)
    except Exception as exc:                       # never fails a sign-in
        logger.warning("Could not audit %s: %s", event, exc)


# ------------------------------------------------------------------ sessions

async def person_for(request: Request) -> Optional[Person]:
    """The signed-in person behind this request's cookie, or None. Never an
    auditor: an auditor's session opens the audit dashboard and nothing else."""
    person = await _session_person(request)
    return person if person is not None and person.role != "auditor" else None


async def auditor_for(request: Request) -> Optional[Person]:
    """The signed-in person, if they may open the audit dashboard (auditor or admin)."""
    person = await _session_person(request)
    return person if person is not None and person.role in AUDIT_ROLES else None


def audit_url() -> str:
    """Where the audit dashboard is: AIMS_AUDIT_URL, or this host on port 8444."""
    return _env("AIMS_AUDIT_URL") or \
        "https://" + _env("AIMS_PUBLIC_HOST").split(":", 1)[0] + ":8444/"


async def _session_person(request: Request) -> Optional[Person]:
    token = request.cookies.get(COOKIE) or ""
    if not token or len(token) > 200:
        return None
    try:
        pool = _pool()
    except HTTPException:
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT p.email, p.role, p.db_user, p.place_id FROM portal_sessions s
              JOIN portal_people p ON p.email = s.email
             WHERE s.token_sha256 = $1 AND s.ended_at IS NULL AND s.expires_at > now()
               AND p.removed_at IS NULL
        """, _sha(token))
    return Person(row["email"], row["role"], row["db_user"], row["place_id"]) if row else None


def check_csrf(request: Request) -> None:
    if request.method not in ("GET", "HEAD", "OPTIONS") and \
            request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(status_code=403,
                            detail="a signed-in browser must send X-AIMS-Portal: 1")


def _wants_page(request: Request) -> bool:
    return "text/html" in (request.headers.get("accept") or "")


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(status_code=status, content=(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(environment.title(title))} - AIMScribe</title></head>"
        f"<body>{environment.banner_html()}<h1>{html.escape(title)}</h1>{body}</body></html>"))


# ------------------------------------------------------------------ sign-in

@router.get("/auth/login")
async def login(request: Request, next: str = "/dashboard"):
    if not configured():
        return _page("Google sign-in is not set up",
                     "<p>This server has no Google client yet "
                     "(<code>AIMS_GOOGLE_CLIENT_ID</code>, <code>AIMS_GOOGLE_CLIENT_SECRET</code>)."
                     " The administrator sets it once.</p>", status=503)
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    async with _pool().acquire() as conn:
        await conn.execute("DELETE FROM portal_logins WHERE created_at < now() - make_interval(mins => $1)",
                           LOGIN_MINUTES)
        await conn.execute("INSERT INTO portal_logins (state, nonce, verifier, next_path) "
                           "VALUES ($1, $2, $3, $4)", state, nonce, verifier, safe_next(next))
    query = urlencode({
        "client_id": _env("AIMS_GOOGLE_CLIENT_ID"), "redirect_uri": redirect_uri(),
        "response_type": "code", "scope": "openid email profile", "state": state,
        "nonce": nonce, "prompt": "select_account",
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256"})
    return RedirectResponse(f"{GOOGLE_AUTHORIZE}?{query}", status_code=302)


_keys: Optional[jwt.PyJWKClient] = None


def _verify_id_token(token: str, nonce: str) -> Dict[str, Any]:
    """Google's signature, this client as the audience, Google as the issuer."""
    global _keys
    if _keys is None:
        _keys = jwt.PyJWKClient(GOOGLE_KEYS, cache_keys=True, lifespan=3600)
    key = _keys.get_signing_key_from_jwt(token).key
    claims = jwt.decode(token, key, algorithms=["RS256"],
                        audience=_env("AIMS_GOOGLE_CLIENT_ID"), issuer=GOOGLE_ISSUERS,
                        options={"require": ["exp", "iat", "aud", "iss", "sub"]},
                        leeway=60)
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise jwt.InvalidTokenError("nonce does not match this sign-in")
    if claims.get("email_verified") is not True or not claims.get("email"):
        raise jwt.InvalidTokenError("Google has not verified this email")
    return claims


async def _exchange(code: str, verifier: str) -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=15) as client:
        reply = await client.post(GOOGLE_TOKEN, data={
            "code": code, "client_id": _env("AIMS_GOOGLE_CLIENT_ID"),
            "client_secret": _env("AIMS_GOOGLE_CLIENT_SECRET"),
            "redirect_uri": redirect_uri(), "grant_type": "authorization_code",
            "code_verifier": verifier})
    if reply.status_code != 200:
        raise HTTPException(status_code=502, detail="Google did not accept the sign-in code")
    return reply.json()


@router.get("/auth/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
    if error or not code or not state:
        return _page("Sign-in was not completed",
                     "<p><a href='/auth/login'>Try again</a></p>", status=400)
    async with _pool().acquire() as conn:
        flow = await conn.fetchrow("""
            DELETE FROM portal_logins
             WHERE state = $1 AND created_at > now() - make_interval(mins => $2)
         RETURNING nonce, verifier, next_path
        """, state, LOGIN_MINUTES)
    if flow is None:
        return _page("This sign-in has expired",
                     "<p><a href='/auth/login'>Sign in again</a></p>", status=400)

    tokens = await _exchange(code, flow["verifier"])
    try:
        claims = await asyncio.to_thread(_verify_id_token, tokens.get("id_token", ""),
                                         flow["nonce"])
    except jwt.PyJWTError as exc:
        logger.warning("A Google sign-in failed verification: %s", exc)
        return _page("Sign-in could not be verified",
                     "<p><a href='/auth/login'>Try again</a></p>", status=401)

    email = str(claims["email"]).lower()
    name = str(claims.get("name") or "")[:200]
    import security
    address = security.client_ip(request)
    async with _pool().acquire() as conn:
        if email == owner_email():
            await conn.execute("""
                INSERT INTO portal_people (email, role, added_by, display_name)
                VALUES ($1, 'admin', 'the server (AIMS_PORTAL_OWNER_EMAIL)', $2)
                ON CONFLICT (email) DO UPDATE
                   SET role = 'admin', removed_at = NULL, removed_by = NULL
            """, email, name)
        person = await conn.fetchrow(
            "SELECT email, role FROM portal_people WHERE email = $1 AND removed_at IS NULL", email)
        if person is None:
            await _audit("portal.refused", email, {"address": address,
                                                   "reason": "not on the access list"})
            return _page("You have not been given access",
                         f"<p>{html.escape(email)} is not on this server's access list. "
                         "Ask the AIMScribe administrator to add you.</p>", status=403)
        token = secrets.token_urlsafe(32)
        await conn.execute("""
            INSERT INTO portal_sessions (token_sha256, email, expires_at, address, user_agent)
            VALUES ($1, $2, now() + make_interval(secs => $3), $4, $5)
        """, _sha(token), email, SESSION_SECONDS, address,
            (request.headers.get("user-agent") or "")[:300])
        await conn.execute("UPDATE portal_people SET last_signed_in = now(), "
                           "display_name = COALESCE(NULLIF($2, ''), display_name) "
                           "WHERE email = $1", email, name)
    await _audit("portal.signed_in", email, {"role": person["role"], "address": address})
    reply = RedirectResponse(safe_next(flow["next_path"]), status_code=302)
    reply.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, path="/", secure=True,
                     httponly=True, samesite="lax")
    return reply


@router.get("/auth/logout")
@router.post("/auth/logout")
async def logout(request: Request):
    token = request.cookies.get(COOKIE) or ""
    if token:
        try:
            async with _pool().acquire() as conn:
                await conn.execute("UPDATE portal_sessions SET ended_at = now() "
                                   "WHERE token_sha256 = $1 AND ended_at IS NULL", _sha(token))
        except HTTPException:
            pass
    reply = _page("Signed out", "<p><a href='/auth/login'>Sign in again</a></p>")
    reply.delete_cookie(COOKIE, path="/")
    return reply


@router.get("/auth/me")
async def me(request: Request):
    person = await person_for(request)
    if person is None:
        return JSONResponse(status_code=401, content={"signed_in": False,
                                                      "google": configured()})
    answer = {"signed_in": True, "email": person.email, "role": person.role,
              "place_id": person.place_id}
    if person.role == "researcher":
        # 049: a researcher downloads only the hospitals assigned to them.
        import watchers
        answer["download_hospitals"] = await watchers.watched_hospitals(person.email)
    if person.role in ("admin", "researcher"):
        # 9 Dec 2026 (the owner): the link to Dibya's consultation audit system,
        # under People, for admins and researchers only.
        answer["audit_url"] = audit_url()
    return answer


@router.get("/auth/check")
async def check(request: Request):
    """
    Caddy's forward_auth, before every portal path. The original path comes
    as X-Forwarded-Uri; the person's email and role go back as headers, which
    the gateway hands on (the viewer reads the role).
    """
    uri = request.headers.get("x-forwarded-uri") or "/"
    person = await person_for(request)
    if person is None and await auditor_for(request) is not None:
        detail = f"an auditor opens the audit dashboard only: {audit_url()}"
        if _wants_page(request):
            return _page("The audit dashboard is elsewhere",
                         f"<p>Your login opens the audit dashboard: <a href='{html.escape(audit_url())}'>"
                         f"{html.escape(audit_url())}</a></p>", status=403)
        return JSONResponse(status_code=403, content={"detail": detail})
    if person is None:
        if _wants_page(request):
            return RedirectResponse("/auth/login?next=" + quote(safe_next(uri), safe="/"),
                                    status_code=302)
        return JSONResponse(status_code=401, content={"detail": "sign in first"})
    if uri.startswith(ADMIN_PATHS) and person.role != "admin":
        return JSONResponse(status_code=403, content={"detail": "this needs an administrator"})
    if person.role == "collector" and uri.startswith(COLLECTOR_REFUSED):
        return JSONResponse(status_code=403, content={"detail": "a data collector views only"})
    if person.role == "cmed" and uri.startswith(CMED_REFUSED):
        return JSONResponse(status_code=403,
                            content={"detail": "CMED staff download the clinical record only"})
    headers = {"X-Portal-Email": person.email, "X-Portal-Role": person.role}
    if person.db_user:
        headers["X-Portal-Db-User"] = person.db_user
    return JSONResponse(content={"ok": True}, headers=headers)


@router.get("/auth/check-audit")
async def check_audit(request: Request):
    """
    The gateway's forward_auth before everything on the audit door (:8444):
    an auditor or an admin, signed in, passes with their email (the gateway
    hands it to the audit dashboard as X-Portal-Email, after dropping any the
    browser sent). Not signed in: to this server's Google sign-in, which comes
    back to the audit door. Anyone else signed in: 403.
    """
    person = await auditor_for(request)
    if person is None:
        if await _session_person(request) is not None:
            return JSONResponse(status_code=403,
                                content={"detail": "the audit dashboard is for auditors; "
                                                   "ask the AIMScribe owner"})
        if _wants_page(request):
            return RedirectResponse(_base() + "/auth/login?next=/api/v2/pipeline/audit/open",
                                    status_code=302)
        return JSONResponse(status_code=401, content={"detail": "sign in first"})
    return JSONResponse(content={"ok": True},
                        headers={"X-Portal-Email": person.email, "X-Portal-Role": person.role})


# ------------------------------------------------------------------ people (admins)

class PersonRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254,
                       pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    role: str = Field("researcher", pattern=r"^(admin|cmed|researcher|collector|auditor)$")
    # 036: required for a data collector, ignored for the other roles.
    place_id: Optional[int] = None


class RemoveRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


async def _actor(request: Request) -> str:
    person = await person_for(request)
    return person.email if person else "admin key"


def _admin():
    import api_v2
    return Depends(api_v2.require_admin)


@router.get("/api/v2/admin/people")
async def list_people(_: None = _admin()):
    async with _pool().acquire() as conn:
        rows = await conn.fetch("""
            SELECT p.email, p.role, p.display_name, p.added_by, p.added_at, p.last_signed_in,
                   p.db_user, p.db_password_set_at, p.place_id, pl.name AS place,
                   (t.email IS NOT NULL) AS telegram, p.alert_mode, p.phone,
                   p.official_name, p.collector_code,
                   (SELECT array_agg(r.hospital_id ORDER BY r.hospital_id)
                      FROM researcher_hospitals r
                     WHERE r.email = p.email AND r.removed_at IS NULL) AS watching
              FROM portal_people p LEFT JOIN places pl ON pl.place_id = p.place_id
              LEFT JOIN collector_telegram t ON t.email = p.email
             WHERE p.removed_at IS NULL ORDER BY p.role, p.email
        """)
    owner = owner_email()
    return {"people": [{**{k: (v.isoformat() if hasattr(v, "isoformat") else v)
                           for k, v in dict(r).items()},
                        "owner": r["email"] == owner} for r in rows],
            "google": configured(), "mail": _mail_configured(), "mail_status": _mail_status()}


@router.post("/api/v2/admin/people")
async def add_person(body: PersonRequest, request: Request, _: None = _admin()):
    email = body.email.strip().lower()
    by = await _actor(request)
    place_id = body.place_id if body.role == "collector" else None
    if email == owner_email() and body.role != "admin":
        raise HTTPException(status_code=409, detail="the owner is always an admin")
    async with _pool().acquire() as conn:
        if body.role == "collector":
            if place_id is None or not await conn.fetchval(
                    "SELECT 1 FROM places WHERE place_id = $1", place_id):
                raise HTTPException(status_code=422,
                                    detail="a data collector needs a place (Places panel)")
        await conn.execute("""
            INSERT INTO portal_people (email, role, added_by, place_id) VALUES ($1, $2, $3, $4)
            ON CONFLICT (email) DO UPDATE
               SET role = EXCLUDED.role, added_by = EXCLUDED.added_by, added_at = now(),
                   place_id = EXCLUDED.place_id, removed_at = NULL, removed_by = NULL,
                   collector_code = CASE WHEN EXISTS (
                       SELECT 1 FROM portal_people o
                        WHERE o.email <> portal_people.email AND o.removed_at IS NULL
                          AND upper(o.collector_code) = upper(portal_people.collector_code))
                       THEN NULL ELSE portal_people.collector_code END
        """, email, body.role, by, place_id)
    await _audit("portal.person_added", by, {"email": email, "role": body.role,
                                             "place_id": place_id})
    place_name = None
    if place_id is not None:
        async with _pool().acquire() as conn:
            place_name = await conn.fetchval("SELECT name FROM places WHERE place_id = $1",
                                             place_id)
    invited, invite_error = await _invite(email, body.role, by, place_name)
    answer = {"status": "added", "email": email, "role": body.role, "invited": invited,
              "link": _base() + "/dashboard"}
    if not invited:
        answer["invite_error"] = invite_error
    if body.role == "researcher":
        # A researcher's own read-only login, from the start.
        try:
            answer["db_login"] = await _set_db_login(email, by)
        except HTTPException as exc:
            answer["db_login_error"] = exc.detail
    return answer


@router.post("/api/v2/admin/people/remove")
async def remove_person(body: RemoveRequest, request: Request, _: None = _admin()):
    email = body.email.strip().lower()
    if email == owner_email():
        raise HTTPException(status_code=409, detail="the owner cannot be removed")
    by = await _actor(request)
    async with _pool().acquire() as conn:
        async with conn.transaction():
            done = await conn.execute("""
                UPDATE portal_people SET removed_at = now(), removed_by = $2
                 WHERE email = $1 AND removed_at IS NULL
            """, email, by)
            await conn.execute("UPDATE portal_sessions SET ended_at = now() "
                               "WHERE email = $1 AND ended_at IS NULL", email)
            db_user = await conn.fetchval("SELECT db_user FROM portal_people WHERE email = $1",
                                          email)
    if not done.endswith("1"):
        raise HTTPException(status_code=404, detail="no such person")
    if db_user:
        await _drop_db_login(email, db_user)
    await _audit("portal.person_removed", by, {"email": email, "db_user": db_user})
    return {"status": "removed", "email": email}


# ------------------------------------------------------------------ own database logins

def db_user_for(email: str) -> str:
    """r_<the address's name, simplified>_<6 hex of the whole address>: stable, unique."""
    local = re.sub(r"[^a-z0-9]+", "_", email.split("@", 1)[0].lower()).strip("_")[:24] or "user"
    return f"r_{local}_{hashlib.sha256(email.encode('utf-8')).hexdigest()[:6]}"


def scram_verifier(password: str, iterations: int = 4096) -> str:
    """
    What PostgreSQL stores for a SCRAM-SHA-256 password (RFC 5802/7677), made
    here so the password itself never reaches the database or its log.
    """
    salt = secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()
    b64 = lambda raw: base64.b64encode(raw).decode("ascii")    # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


async def _set_db_login(email: str, by: str) -> Dict[str, str]:
    """Make, or give a new password to, this person's read-only login."""
    db_user = db_user_for(email)
    password = secrets.token_urlsafe(18)
    try:
        async with _pool().acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT portal_db_login_set($1, $2)",
                                   db_user, scram_verifier(password))
                await conn.execute("""
                    UPDATE portal_people SET db_user = $2, db_password_set_at = now()
                     WHERE email = $1 AND removed_at IS NULL
                """, email, db_user)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("The database login for %s could not be set: %s", email, exc)
        raise HTTPException(status_code=503, detail="the database login could not be set; "
                                                    "the server's role setup may be missing "
                                                    "(postgres/migrate.sh)")
    await _audit("portal.db_login_set", by, {"email": email, "db_user": db_user})
    return {"db_user": db_user, "password": password}


async def _drop_db_login(email: str, db_user: str) -> None:
    try:
        async with _pool().acquire() as conn:
            await conn.execute("SELECT portal_db_login_drop($1)", db_user)
            await conn.execute("UPDATE portal_people SET db_user = NULL, db_password_set_at = NULL "
                               "WHERE email = $1", email)
    except Exception as exc:                       # the person is removed either way
        logger.error("The database login %s could not be removed: %s", db_user, exc)


@router.post("/api/v2/admin/people/db-login")
async def set_db_login(body: RemoveRequest, request: Request, _: None = _admin()):
    """A person's own read-only database login: made, or given a new password."""
    email = body.email.strip().lower()
    async with _pool().acquire() as conn:
        known = await conn.fetchval("SELECT 1 FROM portal_people WHERE email = $1 "
                                    "AND removed_at IS NULL", email)
    if not known:
        raise HTTPException(status_code=404, detail="no such person")
    async with _pool().acquire() as conn:
        role = await conn.fetchval("SELECT role FROM portal_people WHERE email = $1", email)
    if role in ("collector", "cmed", "auditor"):
        raise HTTPException(status_code=409, detail="a data collector, a CMED staff member or "
                                                    "an auditor has no database login")
    return {"email": email, **await _set_db_login(email, await _actor(request))}


# ------------------------------------------------------------------ the invitation

def _mail_status() -> Dict[str, Any]:
    import collectors
    return collectors.mail_status()


def _mail_configured() -> bool:
    """Mail can leave this server: through Resend (DigitalOcean), or plain SMTP elsewhere."""
    return bool(_env("AIMS_RESEND_API_KEY")
                or (_env("AIMS_SMTP_HOST") and _env("AIMS_SMTP_FROM")))


def _invitation_text(email: str, role: str, by: str, place: Optional[str]) -> str:
    link = f"{_base()}/dashboard"
    if role == "collector":
        return (f"{by} has made you a data collector for AIMScribe"
                + (f" at {place}" if place else "") + ".\n\n"
                f"Open {link} and sign in with this Google account ({email}).\n\n"
                "First, on your phone: install Telegram, open My shift in the dashboard and "
                "press Connect Telegram, then Start in Telegram. Alerts reach your phone at "
                "once that way.\n\n"
                "When you arrive for your shift, open My shift and press Start my shift. "
                "While you are on shift you are alerted whenever the Jabra is unplugged, a "
                "patient is recorded without the Jabra, a recording has a problem, or a PC "
                "stops reporting. Recordings that finish normally are on the dashboard; you "
                "get no message for them. "
                "Press End my shift when you leave: your shifts are recorded for your salary, "
                "and the shift's summary is emailed to you.\n\n"
                "You can see the recordings of your place's hospitals, but not download "
                "or play them.\n\n"
                "If you did not expect this, you can ignore this email.\n")
    if role == "cmed":
        return (f"{by} has given you CMED access to the AIMScribe portal.\n\n"
                f"Open {link} and sign in with this Google account ({email}).\n\n"
                "You can see every hospital's recordings and download the clinical record "
                "(JSON) of any of them. Audio is not downloaded or played from this "
                "account.\n\n"
                "If you did not expect this, you can ignore this email.\n")
    return (f"{by} has given you {role} access to the AIMScribe research portal.\n\n"
            f"Open {link} and sign in with this Google account ({email}).\n\n"
            "If you did not expect this, you can ignore this email.\n")


async def _invite(email: str, role: str, by: str,
                  place: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """
    An email like a shared document's: who gave access, and the link. Sent
    through Resend when the server has its key (DigitalOcean closes the SMTP
    ports), else by SMTP. Returns whether it went, and why not.
    """
    subject = ("You are an AIMScribe data collector" if role == "collector"
               else "You have been given access to AIMScribe")
    text = _invitation_text(email, role, by, place)
    if _env("AIMS_RESEND_API_KEY"):
        import collectors
        ok, error = await collectors.send_mail(email, subject, text)
        if not ok:
            logger.warning("The invitation to %s was not sent: %s", email, error)
        return ok, error
    if not (_env("AIMS_SMTP_HOST") and _env("AIMS_SMTP_FROM")):
        return False, "mail is not set up on this server (AIMS_RESEND_API_KEY)"
    message = EmailMessage()
    message["From"] = _env("AIMS_SMTP_FROM")
    message["To"] = email
    message["Subject"] = subject
    message.set_content(text)

    def send() -> None:
        port = int(_env("AIMS_SMTP_PORT") or "587")
        with smtplib.SMTP(_env("AIMS_SMTP_HOST"), port, timeout=20) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if _env("AIMS_SMTP_USER"):
                smtp.login(_env("AIMS_SMTP_USER"), _env("AIMS_SMTP_PASSWORD"))
            smtp.send_message(message)

    try:
        await asyncio.to_thread(send)
        return True, None
    except Exception as exc:
        logger.warning("The invitation to %s was not sent: %s", email, exc)
        return False, f"SMTP: {exc}"[:300]


__all__ = ["router", "person_for", "check_csrf", "Person", "configured", "safe_next",
           "db_user_for", "scram_verifier"]
