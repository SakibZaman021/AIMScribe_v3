"""
Channel B - CMED's server to this server (SRS 3.2 §6.2).

Three endpoints. The caller is proven per hospital (cmed_auth.py): a
five-minute bearer token got with a signed assertion, or - during the switch
only - a static key issued for named hospitals. Either way a message is
accepted only for a hospital that credential may speak for.

    POST /api/v2/clinical/patient-information   API 2, when a patient is opened
    POST /api/v2/clinical/prescription          API 3, when the prescription is built
    GET  /api/v2/clinical/patient/{id}/visits   what is held, so CMED sends only
                                                the history that is missing

The same messages arrive in FHIR R4 form at /fhir/r4 (fhir.py), are turned
into these bodies, and go through `process` below - one set of rules.

Every reply carries `status` and `code` (§6.2.4). The body is stored before the
reply is sent, so a `202 ACCEPTED` means the record is safe here.

Bodies go to the clinical database, aims_clinical (clinical_store.py). Only the
five fields of an API 2 are kept on the recordings side, for matching, so a
role that can search recordings never sees a patient's name (SRS-DBA-20).
"""
from __future__ import annotations

import base64
import json
import uuid
import logging
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import api_v2
import cmed_auth
import security
import clinical_model as cm
import confirmation as conf
import integrity
from confirmation import FieldError, Visit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2/clinical", tags=["clinical"])

MAX_BODY_BYTES = 1_000_000                     # §6.2.1

MESSAGES = {
    "ACCEPTED": "Stored.",
    "ALREADY_RECEIVED": "This exact request was already stored.",
    "OK": "",
    "MALFORMED_JSON": "The body is not a JSON object.",
    "MISSING_FIELD": "A required field is missing or not in the expected format.",
    "INVALID_IDENTIFIER": "An identifier contains characters that are not allowed.",
    "INVALID_KEY": "The CMED key is missing or not valid.",
    "INVALID_TOKEN": "The access token is missing, unknown or expired.",
    "KEY_NOT_BOUND": "This key names no hospital.",
    "INSUFFICIENT_SCOPE": "This credential may not make this request.",
    "HOSPITAL_NOT_ALLOWED": "This credential may not send data for that hospital.",
    "TOO_LARGE": "The request is larger than 1 MB.",
    "SCHEMA_INVALID": "Stored in quarantine: some fields are not in the expected form.",
}


class _Refusal(Exception):
    def __init__(self, status: int, code: str, message: Optional[str] = None, **extra):
        super().__init__(message or MESSAGES.get(code, code))
        self.status = status
        self.code = code
        self.extra = extra


def _reply(status: int, code: str, message: Optional[str] = None, *,
           headers: Optional[Dict[str, str]] = None, **extra) -> JSONResponse:
    # Every reply names its request id, so a failure can be quoted to us and
    # found in our logs in one step.
    return JSONResponse(status_code=status, headers=headers, content={
        "status": status, "code": code,
        "message": message if message is not None else MESSAGES.get(code, ""),
        "request_id": security.request_id(),
        **extra,
    })


def key_digest(key: str) -> bytes:
    return integrity.sha256_bytes(key.encode("utf-8"))


async def _authenticate(request: Request, scope: str) -> cmed_auth.Principal:
    """Tokens and keys are looked up by their hash; neither is stored (SRS-CHB-02)."""
    try:
        return await cmed_auth.authenticate(request, scope)
    except cmed_auth.AuthError as exc:
        raise _Refusal(exc.status, exc.code, str(exc))


async def check_hospital(principal: cmed_auth.Principal, visit: Visit, kind: str) -> None:
    """
    A credential speaks for its own hospitals only. Anything else is refused
    and raised as an alert: it is either a CMED mistake or a stolen credential
    being tried against another hospital, and both need a person to look.
    """
    if principal.may_write_for(visit.cmed_hospital_id):
        return
    await api_v2._repo().raise_alert(
        alert_type="cmed_hospital_mismatch", severity="critical",
        detail={"client": principal.client_id, "kind": kind,
                "cmed_hospital_id": visit.cmed_hospital_id,
                "allowed": sorted(principal.hospitals)})
    raise _Refusal(403, "HOSPITAL_NOT_ALLOWED", fields=["hospital_id"])


def _no_constants(name: str):
    raise ValueError(f"{name} is not JSON")


async def _read_json(request: Request) -> tuple:
    """
    One JSON object of at most 1 MB, in strict JSON: NaN and Infinity (which
    Python accepts and PostgreSQL does not), unpaired surrogates and NUL
    characters are refused here as MALFORMED_JSON rather than failing later
    as a 500 that a sender's outbox would retry for ever.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() \
            and int(declared) > MAX_BODY_BYTES:
        raise _Refusal(413, "TOO_LARGE")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise _Refusal(413, "TOO_LARGE")
    try:
        text = raw.decode("utf-8")
        body = json.loads(text, parse_constant=_no_constants)
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError, RecursionError):
        raise _Refusal(400, "MALFORMED_JSON")
    if not isinstance(body, dict):
        raise _Refusal(400, "MALFORMED_JSON")
    if "\x00" in text or "\\u0000" in text:
        raise _Refusal(400, "MALFORMED_JSON", "The body contains a NUL character.")
    return body, text


# ------------------------------------------------------------------ validation

def _problem(field: str, text: str) -> Dict[str, str]:
    return {"field": field, "problem": text}


def _is_day(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def problems_with(kind: str, body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    What in this message was converted, read in another form, or could not be
    used - each one a warning in the reply ({"field", "sent", "note"}).

    None of them refuses the message. Only the five fields can, because they
    tie it to its recording. A message refused for one odd value would leave
    its recording unconfirmed, and an unconfirmed recording is erased after
    its grace period: a whole consultation lost over a capital F. So a value
    is read however a clinic writes it (clinical_model), one that cannot be
    read is kept as sent, and the sender is told - and the message, stored
    exactly as received, is accepted.
    """
    return cm.quality_notes(kind, body)


# ------------------------------------------------------------------ endpoints

@router.post("/patient-information")
async def patient_information(request: Request):
    """API 2. Sent at the moment the patient is opened (SRS-CNF-01)."""
    return await receive(request, "patient_information")


@router.post("/prescription")
async def prescription(request: Request):
    """API 3, part two. Sent when the prescription is built (SRS-CRI-03)."""
    return await receive(request, "prescription")


async def receive(request: Request, kind: str) -> JSONResponse:
    try:
        principal = await _authenticate(request, cmed_auth.WRITE)
        body, raw = await _read_json(request)
    except _Refusal as exc:
        return _reply(exc.status, exc.code, str(exc), **exc.extra)
    status, code, message, extra = await process(kind, body, raw, principal)
    headers = cmed_auth.legacy_headers() if principal.via == "legacy_key" else None
    return _reply(status, code, message, headers=headers, **extra)


async def process(kind: str, body: Dict[str, Any], raw: str,
                  principal: cmed_auth.Principal) -> tuple:
    """
    One API 2 or API 3 body, whichever form it came in. Returns
    (status, code, message or None, extra reply fields).
    """
    try:
        try:
            visit = conf.parse_visit(body, strict_date=True)
        except FieldError as exc:
            raise _Refusal(400, exc.code, str(exc), fields=[exc.field])
        await check_hospital(principal, visit, kind)
    except _Refusal as exc:
        return exc.status, exc.code, str(exc), exc.extra
    label = principal.actor

    repo = api_v2._repo()

    store = api_v2._clinical()

    # Name, phone and address are not kept: removed before anything is stored.
    dropped: List[str] = []
    if kind == "patient_information":
        body, dropped = cm.minimise(body)

    # Accepted whatever the values say; what was adjusted goes back as warnings.
    warnings = problems_with(kind, body)
    if dropped:
        warnings.append({"field": "demographics", "sent": dropped,
                         "note": "not needed and not stored: send only sex and date of "
                                 "birth (or age)"})
    noted = {"warnings": warnings} if warnings else {}
    if warnings:
        logger.info("%s from %s accepted with %d warning(s): %s", kind, principal.actor,
                    len(warnings), ", ".join(w["field"] for w in warnings))

    # The patient refused to be recorded: keep nothing from this visit, and
    # answer as usual so CMED needs no special handling (SRS-CNS-04).
    if await repo.refused_visit(visit.digest()):
        logger.info("Dropped %s for a refused consultation", kind)
        return 202, "ACCEPTED", None, {"record_id": None, "received_at": _now_iso()}

    hospital_id = await repo.hospital_for_cmed_id(visit.cmed_hospital_id)
    if hospital_id is None and await repo.hospital_exists(visit.cmed_hospital_id):
        # CMED already uses our code for this clinic (the dummy, or a site set up
        # that way). Anything else is unmapped: stored, but it confirms nothing.
        hospital_id = visit.cmed_hospital_id
    if hospital_id is None:
        await repo.raise_alert(alert_type="unmapped_clinic", severity="warning",
                               detail={"cmed_hospital_id": visit.cmed_hospital_id,
                                       "kind": kind})

    # The same message written two ways (10:14:32+06:00, 04:14:32.000Z) is one
    # message: the fingerprint is taken with the five fields in their one form.
    digest = integrity.sha256_bytes(integrity.canonical_json(
        {**body, "start_time": visit.start_time, "date": visit.visit_date}))
    record_id, duplicate, version = await store.receive(
        kind=kind, visit=visit, hospital_id=hospital_id, body=body, body_sha256=digest)
    if duplicate:
        extra = {"version": version} if kind == "prescription" else {}
        if kind == "patient_information":
            extra["previous_visit"] = await _previous_outcome(store, body, record_id,
                                                              repeat=True)
        return 200, "ALREADY_RECEIVED", None, {
            "record_id": str(record_id) if record_id is not None else None, **extra, **noted}

    # Into the tables now. A load that fails keeps the body and is tried again
    # by the sweep; it never fails the request (SRS-CRI-04).
    await store.load(record_id)

    if hospital_id is not None:
        # CMED's server is talking to us for this clinic: not an outage, so its
        # unconfirmed recordings may be erased when their time comes.
        await repo.cmed_heard_from(hospital_id)
        # API 2 confirms the recording; so does API 3, when API 2 was lost or is
        # still on its way. Both are CMED's server naming the same five fields,
        # and they share one notice per visit.
        notice_id = await repo.record_notice(visit, hospital_id=hospital_id,
                                             clinical_record_id=record_id,
                                             latest=kind == "patient_information")
        await confirm_waiting(visit, hospital_id, notice_id)
    if hospital_id is not None:
        # An unmapped clinic's records attach to nothing: which recording they
        # belong to cannot be known without knowing whose clinic they came from.
        await attach_to_recording(visit, hospital_id)

    logger.info("Stored %s %s from %s", kind, record_id, label)
    extra = {"version": version} if kind == "prescription" else {}
    if kind == "patient_information":
        extra["previous_visit"] = await _previous_outcome(store, body, record_id)
    return 202, "ACCEPTED", None, {"record_id": str(record_id), "received_at": _now_iso(),
                                   **extra, **noted}


async def _previous_outcome(store, body: Dict[str, Any], record_id, *,
                            repeat: bool = False) -> Dict[str, Any]:
    """
    What became of previous_visit, so CMED knows whether that history is now
    held: ALREADY_STORED means it was here already and nothing was added.
    Never fails the request - an answer that cannot be worked out is PENDING.
    """
    if not isinstance(body.get("previous_visit"), dict):
        return {"status": "NOT_SENT"}
    issue = cm.previous_visit_issue(body)
    if issue:
        # Set aside, never the reason today's information is refused.
        return {"status": "NOT_USED", "reason": issue}
    try:
        outcome = await store.previous_visit_outcome(int(record_id))
    except Exception as exc:
        logger.warning("Could not report previous_visit for record %s: %s", record_id, exc)
        return {"status": "PENDING"}
    if repeat and outcome.get("status") in ("STORED", "UPDATED"):
        # This exact API 2 stored it the first time; this time nothing was added.
        outcome = dict(outcome, status="ALREADY_STORED")
    return outcome


@router.get("/patient/{patient_id}/visits")
async def patient_visits(patient_id: str, request: Request):
    """
    The visits held for one patient, with a fingerprint of each one's newest
    prescription. CMED asks before sending previous_visit, so its decision
    rests on what is held here rather than on its own memory of what it sent.
    """
    try:
        principal = await _authenticate(request, cmed_auth.READ)
        try:
            patient_id = integrity.safe_identifier(patient_id, field="patient_id")
        except ValueError:
            raise _Refusal(400, "INVALID_IDENTIFIER", fields=["patient_id"])
        limit_text = request.query_params.get("limit", "50")
        if not (limit_text.isascii() and limit_text.isdigit()) \
                or not 1 <= int(limit_text) <= 200:
            raise _Refusal(400, "MISSING_FIELD", "'limit' must be 1 to 200.",
                           fields=["limit"])
        before_text = request.query_params.get("before")
        if before_text is not None and not _is_day(before_text):
            raise _Refusal(400, "MISSING_FIELD", "'before' must be YYYY-MM-DD.",
                           fields=["before"])
        cursor = request.query_params.get("cursor")
        after_key = _read_cursor(cursor) if cursor else None
    except _Refusal as exc:
        return _reply(exc.status, exc.code, str(exc), **exc.extra)

    visits, cursor = await list_visits(principal, patient_id, int(limit_text),
                                       date.fromisoformat(before_text) if before_text else None,
                                       after_key)
    return _reply(200, "OK", patient_id=patient_id, visits=visits, next_cursor=cursor)


async def list_visits(principal: cmed_auth.Principal, patient_id: str, limit: int,
                      before: Optional[date], after_key) -> tuple:
    """
    Only visits at the hospitals this credential speaks for: a credential
    for one hospital never learns where else a patient has been seen.
    """
    visits = await api_v2._clinical().visits_for(patient_id, actor=principal.actor,
                                                 limit=limit, before=before,
                                                 after_key=after_key,
                                                 hospitals=sorted(principal.hospitals))
    keys = [v.pop("_key") for v in visits]
    more = len(visits) == limit
    return visits, (_write_cursor(keys[-1]) if more else None)


def _write_cursor(key) -> str:
    """Where a page ended, opaque to CMED: pass it back as `cursor` unchanged."""
    day, start_time, encounter_id = key
    raw = json.dumps([day.isoformat(), start_time, str(encounter_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _read_cursor(cursor: str):
    try:
        day, start_time, encounter_id = json.loads(
            base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return date.fromisoformat(day), str(start_time), uuid.UUID(encounter_id)
    except Exception:
        raise _Refusal(400, "MISSING_FIELD", "'cursor' is not one this server gave.",
                       fields=["cursor"])


async def attach_to_recording(visit: Visit, hospital_id: Optional[str] = None
                              ) -> Optional[str]:
    """
    API 2 and API 3 may arrive hours or days after the recording closed, or
    after it was archived; they enrich it, they never decide whether it is
    kept. A late record is tied to its recording by the shared file name, and
    an archived recording's JSON is written again. Best effort: this never
    fails the request, and the sweep and the next record try again.
    """
    repo = api_v2._repo()
    try:
        found = await repo.session_for_visit(visit, hospital_id)
        if found is None:
            return None
        # A prescription arriving late is evidence of who was consulted: the
        # recording's parts are decided again (and linked) before anything else.
        parts = await api_v2.relabel_session(found["session_id"])
        session = await repo.get_session(found["session_id"]) or {}
        clinical_store = api_v2._clinical()
        if parts is not None and len(parts) > 1:
            pass                                    # each part linked by the relabel
        elif session.get("file_stem") and clinical_store is not None:
            await clinical_store.link_session(visit, session_id=found["session_id"],
                                              file_stem=session["file_stem"],
                                              hospital_id=session.get("hospital_id"))
        return await mark_json_for_rewrite(visit, hospital_id)
    except Exception as exc:
        logger.warning("Could not attach a late clinical record to its recording: %s", exc)
        return None


async def confirm_waiting(visit: Visit, hospital_id: str, notice_id: int) -> Optional[str]:
    """
    A late API 2: find the grant it belongs to and confirm that recording
    (SRS-CNF-07, SRS-CNF-09). Returns the session confirmed, if any.
    """
    repo = api_v2._repo()
    since = datetime.now(timezone.utc) - conf.UNCONFIRMED_LIFETIME
    if await api_v2._visit_contested(visit, hospital_id):
        return None                         # two PCs claim it: an administrator decides
    grant = await repo.find_waiting_authorisation(visit, hospital_id=hospital_id, since=since)
    if grant is None:
        return None                         # a grant may still ask for it (5 minutes)
    if not await repo.claim_notice(notice_id, grant["jti"]):
        return None

    # Read the grant again now the notice is claimed. The recording may have
    # opened in the moment between finding the grant and claiming it, and the
    # copy read earlier would still say there is no session - which is how a
    # recording used to end up pending for ever, with each side waiting for
    # the other (found by the 14-room simulation).
    fresh = await repo.get_authorisation(grant["jti"])
    session_id = (fresh or {}).get("session_id") or grant.get("session_id")
    if not session_id:
        # Still nothing: the session opens next, sees the claimed notice, and
        # opens confirmed. If it crosses even that, the sweep reconciles it.
        return None
    row = await repo.session_confirmation(session_id)
    if row and row.get("grant_jti") not in (None, grant["jti"]):
        # The recording was moved to another patient (a wrong profile picked
        # at the start). This API 2 is the wrong patient's; it confirms nothing.
        return None
    if row and row["confirmation"] in conf.WAITING:
        await repo.set_session_confirmation(session_id, "confirmed")
        await repo.audit(event_type="session.confirmed", actor_type="service",
                         actor_id="channel-b", session_id=session_id,
                         detail={"late": True, "was": row["confirmation"]})
        logger.info("Session %s confirmed by a late API 2", session_id)
        await api_v2.confirm_continuations(session_id)
        return session_id
    return None


async def rematch_waiting(limit: int = 500) -> List[str]:
    """
    Confirm recordings a clinic set-up mistake left waiting, once a person has
    put the set-up right. Returns the sessions confirmed.

    Found on the live server on 17 Nov 2026: CMED's PC was enrolled at our
    clinic TEST (code CMED-TEST, used with Postman), while CMED's own system
    named its clinic Susastho-Clinic-Test-1. Every grant was filed under TEST
    (a clinic mismatch, decision D1) and every API 2 under the clinic that
    code is linked to - or, before it was linked, under none, leaving no
    notice at all. The five fields matched to the second; the clinics never
    did, so nothing was confirmed, and putting the set-up right afterwards
    changed nothing for the recordings already waiting.

    So: for each waiting recording whose PC now sits at the clinic its CMED
    code names (db_v2.waiting_at_cmed_clinic), find CMED's message for the
    same five fields - a notice at that clinic, or the stored API 2/3 itself
    when it arrived before the code was linked - file the recording at that
    clinic, and confirm it. Another clinic's API 2 still confirms nothing
    while the PC is elsewhere (AT-63); one notice still confirms one grant,
    the newest; a visit two PCs claim still waits for an administrator.
    """
    repo = api_v2._repo()
    store = api_v2._clinical()
    since = datetime.now(timezone.utc) - conf.UNCONFIRMED_LIFETIME
    confirmed: List[str] = []
    for row in await repo.waiting_at_cmed_clinic(limit):
        try:
            clinic = row["clinic"]
            visit = api_v2._visit_from_grant(row)
            if await api_v2._visit_contested(visit, clinic):
                continue
            notice_id = await repo.find_unclaimed_notice(visit, hospital_id=clinic, since=since)
            if notice_id is None and store is not None:
                intake = await store.intake_for_visit(visit)
                if intake is None:
                    continue
                notice_id = await repo.record_notice(
                    visit, hospital_id=clinic, clinical_record_id=int(intake["id"]),
                    latest=intake["kind"] == "patient_information")
                # Claimed already (by the grant of another recording of this
                # visit): the record_notice above found that notice, not a new one.
            if notice_id is None:
                continue
            if not await repo.claim_notice(notice_id, row["jti"]):
                continue
            was = row["grant_hospital"]
            if was != clinic:
                await repo.refile_session(row["session_id"], row["jti"], clinic)
            await repo.set_session_confirmation(row["session_id"], "confirmed")
            await repo.audit(event_type="session.confirmed", actor_type="service",
                             actor_id="channel-b", session_id=row["session_id"],
                             detail={"rematched": True, "clinic": clinic,
                                     "filed_at_before": was})
            await api_v2.confirm_continuations(row["session_id"])
            if was != clinic and row.get("closed_at") is not None:
                await api_v2._record_file_name(row["session_id"])   # the name carries the clinic
            await attach_to_recording(visit, clinic)
            if store is not None:
                await store.link_visit_recording(
                    cmed_hospital_id=visit.cmed_hospital_id, visit_id=row.get("visit_id"),
                    patient_id=visit.patient_id, session_id=row["session_id"])
            confirmed.append(row["session_id"])
            logger.info("Session %s confirmed once its clinic was set right (%s -> %s)",
                        row["session_id"], was, clinic)
        except Exception as exc:                    # one row never stops the others
            logger.warning("Could not rematch %s: %s", row.get("session_id"), exc)
    return confirmed


async def confirm_same_visit(limit: int = 500) -> List[str]:
    """
    Confirm every recording of a visit CMED has confirmed, from the same PC.

    A doctor who stops and starts again for the same patient makes a new
    recording each time, under a grant of its own, and one API 2 confirms one
    grant - so on 16 Nov the longest recordings of VIS-T-31492 (16 and 10
    pieces) waited to be erased while a 2-piece one was kept. CMED's message
    proves the consultation took place; the same PC recording the same five
    fields is that consultation. So is the clinic's other PC recording them
    (30 Nov 2026: the visit opened first on one consultation PC, then on the
    other). Not when the patient refused it, and not when a PC of another
    clinic also asked for it (an administrator decides those).
    Filed where the confirmed recording is.

    The proof may also be the PC's own grant that took CMED's message and
    never became a recording (21 Nov 2026, db_v2.waiting_same_visit).
    """
    repo = api_v2._repo()
    confirmed: List[str] = []
    for row in await repo.waiting_same_visit(limit):
        try:
            visit = api_v2._visit_from_grant(row)
            if await repo.refused_visit(visit.digest()):
                continue
            if row["clinic"] and row["clinic"] != row["hospital_id"]:
                await repo.refile_session(row["session_id"], row["jti"], row["clinic"])
            await repo.set_session_confirmation(row["session_id"], "confirmed")
            if row.get("confirmed_by"):
                why = {"same_visit_as": row["confirmed_by"], "clinic": row["clinic"]}
                if row.get("other_pc"):
                    # 30 Nov 2026: recorded on the clinic's other PC.
                    why["other_pc"] = True
            else:
                # CMED's message went to this PC's grant that never became a
                # recording (VIS-T-31509, 21 Nov 2026).
                why = {"notice_used_by_unused_grant": row.get("notice_grant"),
                       "clinic": row["clinic"]}
            await repo.audit(event_type="session.confirmed", actor_type="service",
                             actor_id="channel-b", session_id=row["session_id"],
                             detail=why)
            await api_v2.confirm_continuations(row["session_id"])
            if row["clinic"] != row["hospital_id"] and row.get("closed_at") is not None:
                await api_v2._record_file_name(row["session_id"])   # the name carries the clinic
            confirmed.append(row["session_id"])
            logger.info("Session %s confirmed: the same visit as %s", row["session_id"],
                        row.get("confirmed_by") or f"grant {row.get('notice_grant')}")
        except Exception as exc:                    # one row never stops the others
            logger.warning("Could not confirm %s with its visit: %s", row.get("session_id"), exc)
    return confirmed


async def mark_json_for_rewrite(visit: Visit, hospital_id: Optional[str] = None
                                ) -> Optional[str]:
    """
    A prescription for a consultation that is already archived: the JSON file
    beside the audio is now out of date, so it is written again and uploaded to
    the copy bucket as a new object (SRS-ARC-13). The archive worker picks this
    up on its next pass.
    """
    repo = api_v2._repo()
    session = await repo.session_for_visit(visit, hospital_id)
    if session is None or session.get("archived_at") is None:
        return None                         # not archived yet: the JSON is written
    if await repo.mark_json_stale(session["session_id"]):    # with the audio anyway
        logger.info("Clinical record arrived after archiving; %s needs its JSON again",
                    session["session_id"])
        return session["session_id"]
    return None


def _now_iso() -> str:
    return integrity.iso_utc(datetime.now(timezone.utc))


__all__ = ["router", "receive", "process", "list_visits", "check_hospital",
           "confirm_waiting", "rematch_waiting", "confirm_same_visit", "mark_json_for_rewrite",
           "attach_to_recording", "patient_visits",
           "problems_with", "key_digest", "MAX_BODY_BYTES"]
