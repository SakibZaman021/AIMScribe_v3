"""
3.9.14 (10 Dec 2026): every API 4 call is kept with its answer - including
the two that left nothing at all before: a browser check (preflight) that was
refused, and an API 4 that came after the next patient had ended the
recording. The answer CMED gets does not change.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx

from api.api4_trace import DAILY_CAP, Api4Trace
from tests.test_api4_and_marks import api4_ctl, end_message, visit


def _app(monkeypatch, spool, device_key, make_security):
    from api import websocket_server
    from api.trigger_server import create_app
    from api.websocket_server import WebSocketManager

    monkeypatch.setattr(websocket_server, "_same_windows_session", lambda request: True)
    ctl = api4_ctl(monkeypatch, spool, device_key)
    security = make_security()
    origin = sorted(security.allowed_origins)[0]
    cfg = SimpleNamespace(security=security, app_version="3.9.14")
    ws = WebSocketManager(cfg)
    ws.set_controller(ctl)
    kept = []
    ws.api4.set_sink(kept.append)

    async def nothing():
        return None

    runtime = SimpleNamespace(cfg=cfg, ws=ws, controller=ctl, startup=nothing,
                              shutdown=nothing, health=lambda: {"status": "ok"})
    return create_app(runtime), ctl, origin, kept


def _body():
    body = json.loads(end_message())
    del body["command"]
    return body


async def test_every_api4_over_http_is_kept_with_its_answer(monkeypatch, spool, device_key,
                                                           make_security):
    app, ctl, origin, kept = _app(monkeypatch, spool, device_key, make_security)
    url = "/api/v1/session/end"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://127.0.0.1:5050") as http:
        # Nothing recording yet.
        r = await http.post(url, json=_body(), headers={"Origin": origin})
        assert r.json()["code"] == "NO_ACTIVE_SESSION"
        await ctl.open_session(visit("VIS-A"))
        # A field missing: refused, the recording carries on.
        bad = _body()
        del bad["end"]["end_time"]
        r = await http.post(url, json=bad, headers={"Origin": origin})
        assert r.status_code == 400 and r.json()["code"] == "MISSING_FIELD"
        assert ctl.state == "recording"
        # In time: ends the recording - the same answer as before.
        r = await http.post(url, json=_body(), headers={"Origin": origin})
        assert r.status_code == 200 and r.json()["code"] == "RECORDING_ENDED"
        # Late (or sent twice): answered, and now kept too.
        r = await http.post(url, json=_body(), headers={"Origin": origin})
        assert r.json()["code"] == "VISIT_ALREADY_ENDED"
        # From a page not on the list, and from no page at all.
        r = await http.post(url, json=_body(), headers={"Origin": "https://elsewhere.example"})
        assert r.status_code == 403
        r = await http.post(url, json=_body())
        assert r.status_code == 403
        # Not JSON at all.
        r = await http.post(url, content=b"end please",
                            headers={"Origin": origin, "Content-Type": "text/plain"})
        assert r.status_code == 400
    await ctl.close()

    codes = [k["code"] for k in kept]
    assert codes == ["NO_ACTIVE_SESSION", "MISSING_FIELD", "RECORDING_ENDED",
                     "VISIT_ALREADY_ENDED", "ORIGIN_NOT_ALLOWED", "ORIGIN_NOT_ALLOWED",
                     "MALFORMED_MESSAGE"]
    assert all(k["channel"] == "http" for k in kept)
    ended = kept[2]
    assert ended["origin"] == origin and ended["visit_id"] == "VIS-A"
    assert ended["end_time"] and ended["session_id"]
    assert "end_time" in kept[1]["message"]
    assert kept[4]["origin"] == "https://elsewhere.example"
    # Never the patient's ID.
    assert not any("patient" in key for k in kept for key in k)
    assert not any("P1" in json.dumps(k) for k in kept)


async def test_the_browser_check_lets_any_header_through_for_a_trusted_page(
        monkeypatch, spool, device_key, make_security):
    app, ctl, origin, kept = _app(monkeypatch, spool, device_key, make_security)
    url = "/api/v1/session/end"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://127.0.0.1:5050") as http:
        # 3.9.13 refused this ("Disallowed CORS headers") and logged nothing.
        r = await http.options(url, headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,authorization,x-request-id",
            "Access-Control-Request-Private-Network": "true"})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == origin
        assert r.headers.get("access-control-allow-private-network") == "true"
        # A method the recorder does not take is still refused - and now kept.
        r = await http.options(url, headers={
            "Origin": origin, "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "content-type"})
        assert r.status_code == 400
        # A page that is not trusted: its check passes only so that it can read
        # the refusal that follows (16 Nov), and the old narrow header list is
        # all it is offered. Kept as a refused page.
        r = await http.options(url, headers={
            "Origin": "https://elsewhere.example", "Access-Control-Request-Method": "POST"})
        assert r.headers["access-control-allow-headers"] == "Content-Type, X-API-Key"
        # The page called an address the recorder does not have.
        r = await http.post("/api/v1/session/close", json=_body(), headers={"Origin": origin})
        assert r.status_code in (404, 405)
        # A page's ordinary call is not an API 4: nothing kept.
        r = await http.get("/health", headers={"Origin": origin})
    await ctl.close()

    assert [k["code"] for k in kept] == ["PREFLIGHT_REFUSED", "ORIGIN_NOT_ALLOWED",
                                         "UNKNOWN_ADDRESS"]
    assert kept[0]["asked"] == "PUT content-type"
    assert kept[2]["path"] == "POST /api/v1/session/close"


async def test_api4_over_the_socket_is_kept_too(monkeypatch, spool, device_key):
    from api import websocket_server
    from api.websocket_server import WebSocketManager

    ctl = api4_ctl(monkeypatch, spool, device_key)
    ws = WebSocketManager(SimpleNamespace(security=None))
    ws.set_controller(ctl)
    kept = []
    ws.api4.set_sink(kept.append)
    socket = SimpleNamespace(headers={"origin": "https://karail.example"})
    await ctl.open_session(visit("VIS-A"))
    reply = await ws.handle_message(socket, end_message())
    assert reply["code"] == "RECORDING_ENDED"
    # A command that is not an API 4 is not kept; one that names "end" wrongly is.
    await ws.handle_message(socket, json.dumps({"command": "status"}))
    await ws.handle_message(socket, json.dumps({"command": "end_visit"}))
    await ctl.close()
    assert [(k["channel"], k["code"]) for k in kept] == [
        ("websocket", "RECORDING_ENDED"), ("websocket", "UNKNOWN_COMMAND")]
    assert kept[0]["origin"] == "https://karail.example"
    assert kept[1]["path"] == "command end_visit"
    assert websocket_server is not None


def test_a_page_that_loops_cannot_fill_the_health_log():
    kept = []
    trace = Api4Trace(kept.append)
    for _ in range(DAILY_CAP + 50):
        trace.note(channel="http", code="VISIT_ALREADY_ENDED")
    assert len(kept) == DAILY_CAP


def test_a_report_that_fails_never_changes_the_answer():
    def broken(record):
        raise RuntimeError("disk gone")
    assert Api4Trace(broken).note(channel="http", code="RECORDING_ENDED") is None


def test_each_call_goes_to_the_health_log_for_the_server(tmp_path):
    from api.trigger_server import Runtime
    from core.health_log import HealthLog

    health = HealthLog(tmp_path / "health_log.jsonl")
    runtime = SimpleNamespace(uploader=SimpleNamespace(health=health), _loop=None)
    record = Api4Trace().note(channel="http", code="VISIT_ALREADY_ENDED",
                              origin="https://10.0.40.211", session_id="01ABC",
                              sent={"visit_id": "V-9", "patient_id": "P1",
                                    "end_time": "2026-12-10T10:00:00+06:00"})
    Runtime._api4_call(runtime, record)
    [entry] = health.pending()
    assert entry["kind"] == "alert"
    assert entry["data"]["alert_type"] == "api4_call"
    assert entry["data"]["session_id"] == "01ABC"
    assert entry["data"]["detail"]["code"] == "VISIT_ALREADY_ENDED"
    assert entry["data"]["detail"]["visit_id"] == "V-9"
    assert "P1" not in json.dumps(entry)
    # Not joined yet: nowhere to send it, agent.log only.
    Runtime._api4_call(SimpleNamespace(uploader=None, _loop=None), record)
