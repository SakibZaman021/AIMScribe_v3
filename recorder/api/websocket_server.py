"""
WebSocket control channel for the CMED page (Channel A, SRS 3.2 §6.1).

Admission is unchanged, and is checked before the socket is accepted, in order:

1. `Origin` must be in the configured allowlist. Absent or "null" is rejected.
2. `Host` must be an expected loopback authority. This is the DNS-rebinding
   defence: `http://evil.example` can resolve to 127.0.0.1, and only the Host
   header distinguishes it.
3. The peer address must actually be loopback.

What v3 changes is what the page sends. It no longer signs a grant or holds a
key: it sends five plain fields (API 1), and the recorder asks the AIMS LAB
server for the grant. The page cannot choose the clinic - that is this PC's
enrolment - and it cannot end a consultation early: a new trigger is refused
until `prescription_built` (API 3) has armed the gate. From 3.9.8 the page may
end one in a single way, API 4 (`end`): only the visit being recorded, named by
its patient, doctor and visit_id, and the recording is kept whole.

Every command gets exactly one reply carrying `request_id`, `status` and `code`
(api/protocol.py). Pages act on `code`, never on `message`.

The socket can never erase anything. Origin is a header any local program can
write, so whatever connects is treated as no more trusted than a web page: the
patient's refusal - the one action that deletes a consultation - exists only on
the recorder's own on-screen control, which calls the controller directly. A
`stop` arriving here closes the recording and keeps every second of it.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional, Set, Tuple

from fastapi import WebSocket

from api import protocol
from api.api4_trace import Api4Trace
from api.protocol import ProtocolError, Trigger
from core import crypto
# GrantGuard lives with the other grant code now; re-exported for older imports.
from core.crypto import GrantError, GrantGuard  # noqa: F401
from core.session_controller import REFUSAL_REASON, SessionError

logger = logging.getLogger(__name__)

# Close codes reported to the browser. 4403 is our "policy refused".
CLOSE_POLICY = 4403
CLOSE_INTERNAL = 4500

MAX_MESSAGE_BYTES = 64 * 1024

# A CMED page sends a handful of messages per patient. Far beyond that is a
# runaway script or a local program hammering the recorder: answered "not
# ready" until it slows down, without touching the recording.
MESSAGES_PER_SECOND = 10.0
MESSAGE_BURST = 30
# One CMED tab, perhaps two, plus a test page. A flood of sockets is refused.
MAX_CONNECTIONS = 16

# What a `stop` over the socket may say. None of them deletes anything; any
# other reason - the refusal above all - is recorded as an ordinary stop.
SOCKET_STOP_REASONS = frozenset({"doctor_stopped", "consultation_finished",
                                 "patient_left", "urgent_interruption",
                                 "technical_problem", "software_update"})



def origin_refusal(origin: str) -> Dict[str, Any]:
    """What a page at an address not on the list is told, by socket or by HTTP."""
    return {
        "event": "error", "command": "connect", "status": 403,
        "code": "ORIGIN_NOT_ALLOWED", "origin": origin,
        "message": (f"This page ({origin}) is not allowed to control the AIMScribe recorder. "
                    "AIMS LAB adds the page's address on its dashboard (CMED > Trusted EHR "
                    "addresses); every recorder takes it within a minute."),
        "timestamp": crypto.iso_utc(datetime.now(timezone.utc)),
    }

class _Bucket:
    """Token bucket: `rate` messages a second on average, `burst` at once."""

    def __init__(self, rate: float = MESSAGES_PER_SECOND, burst: int = MESSAGE_BURST):
        self.rate, self.burst = rate, float(burst)
        self.tokens, self.at = float(burst), time.monotonic()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens < 1.0:
            return False
        self.tokens -= 1.0
        return True


def _same_windows_session(conn) -> bool:
    """A page in another signed-in user's session must not drive this recorder."""
    from core.peer_session import same_session
    client = getattr(conn, "client", None)
    server = (getattr(conn, "scope", None) or {}).get("server") or (None, None)
    return same_session(getattr(client, "host", "") or "", getattr(client, "port", 0) or 0,
                        server[1] or 0)


class WebSocketManager:
    """Tracks connected CMED pages and answers their commands."""

    def __init__(self, cfg, *, controller=None, grant_guard: Optional[GrantGuard] = None):
        self.cfg = cfg
        self._controller = controller
        self._guard = grant_guard or GrantGuard()
        self._connections: Set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._uploader = None
        self._hospital_id = ""
        self._buckets: Dict[int, _Bucket] = {}
        # 3.9.14: every API 4 call, kept and reported (api/api4_trace.py).
        self.api4 = Api4Trace()

    # ---- wiring ----

    def set_controller(self, controller) -> None:
        self._controller = controller

    def set_register_source(self, uploader, hospital_id: str) -> None:
        """Where the doctor list comes from: the backend, via the uploader's
        device-authenticated client, for this machine's hospital."""
        self._uploader = uploader
        self._hospital_id = hospital_id or ""

    @property
    def client_count(self) -> int:
        return len(self._connections)

    # ---- connection ----

    async def connect(self, websocket: WebSocket) -> bool:
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host")
        peer = websocket.client.host if websocket.client else None

        if not self.cfg.security.origin_allowed(origin):
            logger.warning("Rejected WebSocket: origin %r is not allowed", origin)
            if origin and self.cfg.security.host_allowed(host) \
                    and peer in ("127.0.0.1", "::1"):
                # A browser cannot read why a socket was refused before it opened:
                # the page saw only "connection failed". So a page at an address
                # not on the list is told, in one message, and the socket closed -
                # no command is ever read from it (16 Nov).
                await websocket.accept()
                await self._send(websocket, origin_refusal(origin))
            await websocket.close(code=CLOSE_POLICY, reason="origin not allowed")
            return False

        if not self.cfg.security.host_allowed(host):
            logger.warning("Rejected WebSocket: host %r is not allowed (possible DNS rebinding)",
                           host)
            await websocket.close(code=CLOSE_POLICY, reason="host not allowed")
            return False

        if peer not in ("127.0.0.1", "::1"):
            logger.warning("Rejected WebSocket from non-loopback peer %r", peer)
            await websocket.close(code=CLOSE_POLICY, reason="loopback only")
            return False

        if not _same_windows_session(websocket):
            logger.warning("Rejected WebSocket from another Windows user's session")
            await websocket.close(code=CLOSE_POLICY, reason="other windows session")
            return False

        if len(self._connections) >= MAX_CONNECTIONS:
            logger.warning("Rejected WebSocket: already %s connections", len(self._connections))
            await websocket.close(code=CLOSE_POLICY, reason="too many connections")
            return False

        await websocket.accept()
        async with self._lock:
            self._connections.add(websocket)
        logger.info("CMED connected from %s (%s client(s))", origin, len(self._connections))

        await self._send(websocket, self._status_event())
        return True

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(websocket)
            self._buckets.pop(id(websocket), None)
        logger.info("CMED disconnected (%s client(s) remain)", len(self._connections))

    # ---- dispatch ----

    async def handle_message(self, websocket: WebSocket, raw: str, *,
                             origin: Optional[str] = None, channel: str = "websocket",
                             is_end: bool = False) -> Dict[str, Any]:
        """
        One command, one reply. An API 4 - the "end" command, anything sent to
        the HTTP end address (`is_end`), or an unknown command naming "end" -
        is also kept with its answer (3.9.14), whatever that answer is.
        """
        reply = await self._answer(websocket, raw, origin=origin)
        command = str(reply.get("command") or "")
        if is_end or command == "end" or (
                reply.get("code") == "UNKNOWN_COMMAND" and "end" in command):
            try:
                message = json.loads(raw)
            except (TypeError, ValueError):
                message = None
            sent = message.get("end") if isinstance(message, dict) else None
            data = reply.get("data") if isinstance(reply.get("data"), dict) else {}
            self.api4.note(channel=channel, code=str(reply.get("code") or ""),
                           origin=self._origin or None, message=reply.get("message"),
                           sent=sent, session_id=data.get("session_id"),
                           path=None if command in ("end", "") else f"command {command}")
        return reply

    async def _answer(self, websocket: WebSocket, raw: str, *,
                      origin: Optional[str] = None) -> Dict[str, Any]:
        # The page this came from: the HTTP routes pass it, a socket carries it.
        if origin is None:
            headers = getattr(websocket, "headers", None)
            origin = headers.get("origin") if headers is not None else None
        self._origin = origin or ""
        bucket = self._buckets.setdefault(id(websocket), _Bucket())
        if not bucket.take():
            return self._stamp(protocol.reply("", "AGENT_NOT_READY",
                                              message="Too many messages. Slow down."))
        if len(raw) > MAX_MESSAGE_BYTES:
            return self._stamp(protocol.reply("", "MALFORMED_MESSAGE",
                                              message="The message is too large."))
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            return self._stamp(protocol.reply("", "MALFORMED_MESSAGE"))
        if not isinstance(message, dict):
            return self._stamp(protocol.reply("", "MALFORMED_MESSAGE",
                                              message="Expected a JSON object."))

        command = str(message.get("command", "")).lower()
        request_id = protocol.request_id_of(message)

        handler = self._handlers().get(command)
        if handler is None:
            return self._stamp(protocol.reply(
                command, "UNKNOWN_COMMAND", request_id=request_id,
                message=f"Unknown command: {command or '(none)'}"))
        if self._controller is None:
            return self._stamp(protocol.reply(command, "AGENT_NOT_READY",
                                              request_id=request_id))

        try:
            code, data = await handler(message)
            return self._stamp(protocol.reply(command, code, request_id=request_id, data=data))
        except ProtocolError as exc:
            logger.info("Command %s refused: %s", command, exc)
            return self._stamp(protocol.reply(command, exc.code, request_id=request_id,
                                              message=str(exc)))
        except SessionError as exc:
            # Expected refusals: the message is safe to show the doctor verbatim.
            logger.info("Command %s refused: %s", command, exc)
            code = self._contract_code(command, exc.code)
            return self._stamp(protocol.reply(command, code, request_id=request_id,
                                              message=str(exc)))
        except GrantError as exc:
            logger.warning("Command %s rejected: %s", command, exc)
            return self._stamp(protocol.reply(command, "AUTHORISATION_FAILED",
                                              request_id=request_id))
        except Exception as exc:
            logger.error("Command %s failed: %s", command, exc, exc_info=True)
            return self._stamp(protocol.reply(command, "AGENT_NOT_READY",
                                              request_id=request_id,
                                              message="The recorder hit an internal error."))

    def _handlers(self) -> Dict[str, Callable[[Dict[str, Any]],
                                              Awaitable[Tuple[str, Dict[str, Any]]]]]:
        return {
            "start": self._start,
            "prescription_built": self._prescription_built,
            "end": self._end,
            "stop": self._stop,
            "pause": self._pause,
            "resume": self._resume,
            "status": self._status,
            "doctors": self._doctors,
        }

    @staticmethod
    def _contract_code(command: str, code: str) -> str:
        """Keep CMED's two commands inside Appendix A (SRS-IF1-10)."""
        if command in protocol.CMED_COMMANDS and code in ("OK", "REFUSED"):
            return "AGENT_NOT_READY"
        return code if code in protocol.CODES else "REFUSED"

    # ---- CMED's commands ----

    async def _start(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        API 1. Five fields in. The recorder starts at once and asks the AIMS LAB
        server for the grant alongside (SRS-GRT-07): 200 when the server has
        already said yes, 202 RECORDING_PROVISIONAL while it is still being asked.
        """
        trigger = protocol.parse_trigger(message)
        if getattr(self, "_origin", ""):
            trigger = dataclasses.replace(trigger, origin=self._origin)
        grant = None if self.cfg.security.require_grant else self._development_grant(trigger)
        result = await self._controller.open_session(trigger, grant=grant)
        code = ("RECORDING_STARTED" if result.get("authorisation") == "granted"
                else "RECORDING_PROVISIONAL")
        data = {
            "session_id": result["session_id"],
            "started_at": result["started_at"],
            "armed": False,
            "supersedes": result.get("previous_session_id"),
            "authorisation": result.get("authorisation"),
            "confirmation": result.get("confirmation"),
        }
        # Opened while a recording runs unarmed: accepted the same way, so
        # CMED's page carries on as for any start and sends this patient's
        # API 2. The recording continues; `session_id` is the running one.
        if result.get("continued"):
            data["continued"] = True
        # Interface 4: the visit now recording, and the one this start closed.
        if trigger.visit_id:
            data["visit_id"] = result.get("visit_id") or trigger.visit_id
            data["continued"] = bool(result.get("continued"))
            data["closed_previous"] = ({"session_id": result["previous_session_id"],
                                        "visit_id": result.get("previous_visit_id"),
                                        "ended_at": result.get("previous_ended_at")}
                                       if result.get("previous_session_id") else None)
        return code, data

    @staticmethod
    def _development_grant(trigger: Trigger) -> crypto.Grant:
        """Development only; config.production_warnings() surfaces this loudly."""
        logger.warning("Starting a session WITHOUT server authorisation (development mode)")
        return crypto.Grant(
            jti=f"dev-{time.time_ns()}",
            doctor_id=trigger.doctor_id,
            doctor_name="",
            hospital_id="",          # the controller files under this PC's clinic
            patient_ref=trigger.patient_id,
            consent_obtained=True,
            consent_method="reception",
            expires_at=int(time.time()) + 60,
            raw="",
        )

    async def _prescription_built(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        API 3, part one. Arms the gate; the recording keeps running until the
        next patient, or the counselling limit. Built for any patient opened
        during the recording; the server works out the labels from it.
        """
        built = protocol.parse_prescription_built(message)
        result = await self._controller.arm(patient_id=built.patient_id,
                                            session_id=built.session_id)
        code = "GATE_ALREADY_ARMED" if result.get("already") else "GATE_ARMED"
        return code, {"session_id": result["session_id"], "armed": True}

    async def _end(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        API 4 (3.9.8): CMED closed the visit. Ends the recording when it is
        this visit's, and keeps every second of it; a late or repeated API 4
        for a visit already ended is answered VISIT_ALREADY_ENDED, and one for
        another visit VISIT_MISMATCH, the recording carrying on.
        """
        end = protocol.parse_end(message)
        result = await self._controller.end_visit(end)
        # 25 Nov: the reply is CMED's assurance. It is sent only after the
        # microphone has stopped and the last of the audio is written on this
        # PC; it says so, with the stop time and CMED's own end_time.
        if result.get("status") == "continues":
            # 25 Nov: this clinic ends recordings two minutes after API 3.
            return "RECORDING_CONTINUES", {
                "session_id": result.get("session_id"), "visit_id": end.visit_id or None,
                "recording_stopped": False, "end_time": result.get("end_time"),
                "ends": "two minutes after API 3"}
        if result.get("status") == "already_ended":
            return "VISIT_ALREADY_ENDED", {
                "session_id": result.get("session_id"), "visit_id": end.visit_id or None,
                "recording_stopped": True, "stopped_at": result.get("stopped_at"),
                "end_time": result.get("end_time")}
        return "RECORDING_ENDED", {
            "session_id": result.get("session_id"), "visit_id": end.visit_id or None,
            "recording_stopped": True, "stopped_at": result.get("stopped_at"),
            "end_time": end.end_time,
            "duration_seconds": result.get("duration_seconds"),
            # The audio is safe on this PC (False only while a full disk holds
            # the last seconds in memory); it uploads to AIMS LAB by itself.
            "audio_saved": not result.get("waiting_for_disk", False),
            "segment_count": result.get("segment_count")}

    # ---- commands CMED does not use ----

    def _doctor_only(self) -> None:
        """
        Stop, pause and resume belong to the doctor, on the recorder itself.
        The page in the browser may start a recording (API 1) and arm it
        (prescription_built), never end or silence one: a reload, a crashed
        tab or a script on the page must not touch a consultation. Allowed in
        developer mode only, for the bench's manual-test page.
        """
        if not getattr(self.cfg.security, "developer_mode", False):
            raise ProtocolError(
                "REFUSED", "A recording ends with CMED's API 4 (end) or when the next "
                "patient is opened.")

    async def _stop(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        Ends the recording and keeps it. The patient's refusal, which erases a
        consultation (SRS 3.2 §7.8a), is taken only from the on-screen control:
        a local program can forge this socket's Origin, and used to be able to
        delete a consultation by sending that one reason.
        """
        self._doctor_only()
        asked = str(message.get("reason") or "doctor_stopped")[:64]
        reason = asked if asked in SOCKET_STOP_REASONS else "doctor_stopped"
        if asked == REFUSAL_REASON:
            logger.warning("A refusal sent over the socket was recorded as an ordinary "
                           "stop; only the on-screen control can erase a consultation")
        elif reason != asked:
            logger.info("Stop reason %r over the socket recorded as %r", asked, reason)
        return "OK", await self._controller.stop_session(reason=reason)

    async def _pause(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """Supervised pause. Reason is mandatory; long pauses need a supervisor."""
        self._doctor_only()
        return "OK", await self._controller.pause_session(
            reason=str(message.get("reason", "")),
            reason_detail=str(message.get("reason_detail", ""))[:500],
            authorised_by=str(message.get("authorised_by", ""))[:120],
            expected_seconds=int(message.get("expected_seconds", 0) or 0),
        )

    async def _resume(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        self._doctor_only()
        return "OK", await self._controller.resume_session()

    async def _status(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        return "OK", self._controller.status()

    async def _doctors(self, message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        """
        Doctors seen at this hospital before, as typing suggestions only.

        Not a permission list: CMED decides who is consulting. An empty list is
        normal at a new site and must never block the clinic.
        """
        register = None
        if self._uploader is not None and self._hospital_id:
            register = await self._uploader.fetch_doctors(self._hospital_id)
        return "OK", {"hospital_id": self._hospital_id or None, "doctors": register or []}

    # ---- outbound ----

    def _status_event(self) -> Dict[str, Any]:
        status = self._controller.status() if self._controller else {"state": "starting"}
        return self._stamp({"event": "status", **status,
                            "connected_clients": len(self._connections)})

    async def send_event(self, event_type: str, data: Dict[str, Any]) -> None:
        await self.broadcast(self._stamp({"event": event_type, **data}))

    async def broadcast(self, message: Dict[str, Any]) -> None:
        """
        Fan out to every client concurrently.

        The set is snapshotted and sends run in parallel outside the lock, so one
        wedged client cannot block every broadcast and every connect.
        """
        async with self._lock:
            targets = list(self._connections)
        if not targets:
            return

        results = await asyncio.gather(
            *(self._send(socket, message) for socket in targets),
            return_exceptions=True,
        )
        dead = {socket for socket, outcome in zip(targets, results)
                if isinstance(outcome, Exception) or outcome is False}
        if dead:
            async with self._lock:
                self._connections -= dead

    @staticmethod
    async def _send(websocket: WebSocket, message: Dict[str, Any]) -> bool:
        try:
            await websocket.send_json(message)
            return True
        except Exception:
            return False

    # ---- helpers ----

    @staticmethod
    def _stamp(payload: Dict[str, Any]) -> Dict[str, Any]:
        payload.setdefault("timestamp", crypto.iso_utc(datetime.now(timezone.utc)))
        return payload


__all__ = ["WebSocketManager", "GrantGuard", "CLOSE_POLICY", "SOCKET_STOP_REASONS",
           "MAX_CONNECTIONS"]
