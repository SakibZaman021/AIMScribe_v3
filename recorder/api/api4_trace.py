"""
Every call CMED's page makes to end a visit (API 4), kept and reported.

3.9.14 (10 Dec 2026). CMED said API 4 went live at Aalo on 8 Dec; by 10 Dec
not one recording had been ended by it, and the server could not say why.
Up to 3.9.13 two outcomes left no trace at all, not even in agent.log:

    - the browser's permission check (the CORS preflight) refused, so the
      request itself was never sent;
    - an API 4 that came after the next patient had already ended the
      recording (answered VISIT_ALREADY_ENDED).

Every other refusal was one line in agent.log, which only someone at the PC
could read. Now every call - accepted, refused, late, blocked at the browser
check, or sent to an address this recorder does not have - is one line in
agent.log and one entry in the health log, which reaches the server at once
when it can and later when it cannot ("api4_call", shown per PC on the
dashboard's CMED tab).

What is kept: how it came (http / websocket), the page's address, the answer
given, and the visit, doctor and end_time CMED sent - the identifiers the
recording's own manifest already carries. Never the patient's ID.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

# A page that loops cannot fill the health log: past this many in one day
# (UTC), calls are counted in agent.log only.
DAILY_CAP = 300

# The address CMED's page calls for API 4.
END_PATH = "/api/v1/session/end"


def _text(value: Any, limit: int) -> Optional[str]:
    if value is None or value == "":
        return None
    return str(value)[:limit]


class Api4Trace:
    def __init__(self, sink: Optional[Callable[[Dict[str, Any]], None]] = None):
        self._sink = sink
        self._lock = threading.Lock()
        self._day = ""
        self._count = 0

    def set_sink(self, sink: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Where a call goes after agent.log: the runtime's health log."""
        self._sink = sink

    def note(self, *, channel: str, code: str, origin: Optional[str] = None,
             message: Optional[str] = None, path: Optional[str] = None,
             sent: Optional[Dict[str, Any]] = None, session_id: Optional[str] = None,
             asked: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        One call. `sent` is CMED's "end" object as it arrived (anything);
        `asked` is what a refused browser check asked for (method, headers).
        Never raises: a report must not change the answer CMED gets.
        """
        try:
            sent = sent if isinstance(sent, dict) else {}
            record = {
                "channel": _text(channel, 16),
                "code": _text(code, 40),
                "origin": _text(origin, 200),
                "message": _text(message, 300),
                "path": _text(path, 120),
                "visit_id": _text(sent.get("visit_id"), 64),
                "doctor_id": _text(sent.get("doctor_id"), 64),
                "end_time": _text(sent.get("end_time"), 40),
                "session_id": _text(session_id, 64),
                "asked": _text(asked, 300),
            }
            record = {k: v for k, v in record.items() if v is not None}
            logger.info("API 4 call: %s", " ".join(f"{k}={v!r}" for k, v in record.items()))
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            with self._lock:
                if today != self._day:
                    self._day, self._count = today, 0
                self._count += 1
                over = self._count > DAILY_CAP
            if over:
                if self._count == DAILY_CAP + 1:
                    logger.warning("More than %s API 4 calls today: the rest are in this "
                                   "log only", DAILY_CAP)
                return record
            if self._sink is not None:
                self._sink(record)
            return record
        except Exception as exc:          # never let a report break the answer
            logger.warning("Could not keep an API 4 call: %s", exc)
            return None
