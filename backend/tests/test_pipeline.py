"""
The analysis pipeline (053) on a real Postgres: jobs, signed machines, signed
tickets, and every way a result can be refused.

Requests are signed exactly as the agent signs them (pipeline_agent/agent.py),
so a change on either side that breaks the other fails here.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))
sys.path.insert(0, str(BACKEND.parent / "pipeline_agent"))

try:
    from test_db_integration import (_server, _unserve, a_session, dbs,  # noqa: E402,F401
                                     enrolled_device, pg)
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False

import httpx  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from fastapi import FastAPI  # noqa: E402

import agent  # noqa: E402
import api_v2  # noqa: E402
import pipeline  # noqa: E402
from grants import GrantIssuer  # noqa: E402

pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")]

AUDIO = os.urandom(5000)
AUDIO_SHA = hashlib.sha256(AUDIO).hexdigest()
RAW = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)
TRANSCRIPT = {"language": "bn", "text": "রোগীর জ্বর তিন দিন",
              "segments": [{"start": 0.0, "end": 2.5, "text": "রোগীর জ্বর তিন দিন"}]}
NER = {"entities": [{"type": "symptom", "text": "জ্বর", "start": 6, "end": 10}]}
METRICS = {"scores": {"drug_recall": 0.8, "dose_match": 1.0}}
# One byte a second (dBFS + 100): 2 minutes of -70 dBFS room, 8 of -20 dBFS speech = grade A
GOOD_TRACK = bytes([30]) * 120 + bytes([80]) * 480
SILENT_TRACK = bytes([255]) * 600                   # no signal at all = grade E


class Machine:
    """An enrolled machine and its signing, as the agent does it."""

    def __init__(self, client, machine_id: str, key: Ed25519PrivateKey):
        self.client, self.id, self.key = client, machine_id, key
        self.signer = agent.Server("http://test", machine_id, key)

    async def call(self, method, path, payload=None, *, headers=None, sign=True,
                   reuse=None):
        url = f"http://test/api/v2/pipeline{path}"
        body = b"" if payload is None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        signed = reuse or (self.signer._headers(method, url, body) if sign else
                           {"X-Pipeline-Machine": self.id})
        all_headers = {**signed, **(headers or {})}
        if payload is not None:
            all_headers["Content-Type"] = "application/json"
        response = await self.client.request(method, url, content=body or None,
                                             headers=all_headers)
        response.signed = signed
        return response


@pytest_asyncio.fixture
async def world(dbs, monkeypatch):
    monkeypatch.setenv("AIMS_PIPELINE", "on")
    monkeypatch.setattr(pipeline, "_last_sweep", 0.0)
    _server(dbs)
    api_v2.ctx.grants = GrantIssuer(Ed25519PrivateKey.generate())
    app = FastAPI()
    app.include_router(pipeline.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def enrol(role, *, ips=None):
        key = Ed25519PrivateKey.generate()
        box = os.urandom(32).hex() if role == "lab" else None
        answer = await pipeline.enrol_machine(pipeline.EnrolRequest(
            name=f"{role}-{uuid.uuid4().hex[:8]}", role=role,
            sign_pubkey=key.public_key().public_bytes(*RAW).hex(), box_pubkey=box,
            allowed_ips=ips if ips is not None else (["127.0.0.1"] if role == "lab" else None),
            by="tests"), _=None)
        return Machine(client, answer["machine_id"], key)

    async def recording(confirmed=True, seconds=600, track=None):
        """A confirmed, archived recording; by default 10 minutes of clear speech
        (2 Jan 2027: the lab gets only grade A-C recordings over 3 minutes)."""
        device = await enrolled_device(dbs.repo)
        sid = await a_session(dbs.repo, device)
        track = GOOD_TRACK if track is None else track
        stem = f"P{uuid.uuid4().hex[:6]}_DR0042_HOSP003_101432_102847_20260913"
        key = f"HOSP003/DR0042/2026-09-13/{stem}_visit-x/{stem}.v1.wav.enc"
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE sessions SET confirmation = $2, file_stem = $3 "
                               "WHERE session_id = $1", sid,
                               "confirmed" if confirmed else "unconfirmed", stem)
            await conn.execute("""
                INSERT INTO cloud_copies (session_id, kind, object_key, version, bytes,
                                          sha256, plain_sha256)
                VALUES ($1, 'audio', $2, 1, 6000, $3, $4)
            """, sid, key, os.urandom(32), bytes.fromhex(AUDIO_SHA))
            await conn.execute("UPDATE sessions SET total_duration_seconds = $2 WHERE session_id = $1",
                               sid, seconds)
            if track:
                await conn.execute("INSERT INTO sound_maps (session_id, track, seconds) VALUES ($1, $2, $3) "
                                   "ON CONFLICT (session_id) DO UPDATE SET track = EXCLUDED.track",
                                   sid, track, len(track))
        return sid, key

    yield SimpleNamespace(client=client, enrol=enrol, recording=recording, dbs=dbs)
    await client.aclose()
    api_v2.ctx.grants = None
    _unserve()


async def _claimed(world, lab):
    sid, key = await world.recording()
    await pipeline.sweep(force=True)
    answer = await lab.call("POST", "/claim", {"max": 1, "wait": 0})
    assert answer.status_code == 200, answer.text
    jobs = [j for j in answer.json()["jobs"]]
    assert jobs
    return sid, key, jobs[0]


def _result(job, data, **more):
    return {"ticket": job["ticket"], "audio_sha256": AUDIO_SHA, "model": "rahat-asr",
            "model_version": "1.0", "data": data, **more}


async def test_only_confirmed_copies_are_queued_and_each_once(world):
    lab = await world.enrol("lab")
    sid, _ = await world.recording()
    unconfirmed, _ = await world.recording(confirmed=False)
    await pipeline.sweep(force=True)
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        queued = {r["session_id"]: r["n"] for r in await conn.fetch(
            "SELECT session_id, count(*) n FROM pipeline_jobs WHERE kind = 'lab' "
            "GROUP BY 1")}
    assert queued.get(sid) == 1 and unconfirmed not in queued
    assert lab.id


async def test_a_machine_must_sign_every_request(world):
    lab = await world.enrol("lab")
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0},
                           sign=False)).status_code == 401
    forger = Machine(world.client, lab.id, Ed25519PrivateKey.generate())
    assert (await forger.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 401
    first = await lab.call("POST", "/claim", {"max": 1, "wait": 0})
    assert first.status_code == 200
    replay = await lab.call("POST", "/claim", {"max": 1, "wait": 0}, reuse=first.signed)
    assert replay.status_code == 401 and "nonce" in replay.text


async def test_a_revoked_machine_or_another_address_is_refused(world):
    lab = await world.enrol("lab")
    walled = await world.enrol("lab", ips=["10.9.9.9"])
    assert (await walled.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 403
    await pipeline.revoke_machine(lab.id, pipeline.RevokeRequest(by="tests"), _=None)
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 403


async def test_a_job_goes_from_audio_to_metrics(world):
    lab, metrics = await world.enrol("lab"), await world.enrol("metrics")
    sid, key, job = await _claimed(world, lab)
    assert job["audio_sha256"] == AUDIO_SHA and job["steps"] == ["transcript", "ner"]
    ok = await lab.call("POST", f"/jobs/{job['job_id']}/results/transcript",
                        _result(job, TRANSCRIPT))
    assert ok.status_code == 200, ok.text
    again = await lab.call("POST", f"/jobs/{job['job_id']}/results/transcript",
                           _result(job, TRANSCRIPT))
    assert again.json()["status"] == "already accepted"
    ner = await lab.call("POST", f"/jobs/{job['job_id']}/results/ner", _result(job, NER))
    assert ner.status_code == 200, ner.text

    claimed = await metrics.call("POST", "/claim", {"max": 1, "wait": 0})
    compare = claimed.json()["jobs"][0]
    assert compare["rec"] == job["rec"] and compare["steps"] == ["metrics"]
    inputs = await metrics.call("GET", f"/jobs/{compare['job_id']}/inputs",
                                headers={"X-Pipeline-Ticket": compare["ticket"]})
    assert inputs.status_code == 200 and inputs.json()["ner"] == NER
    # 4 Dec 2026: the transcript, the original clinical JSON and the archive's name too
    assert inputs.json()["transcript"] == TRANSCRIPT
    assert isinstance(inputs.json()["original"], dict) and "visit" in inputs.json()["original"]
    assert inputs.json()["keep_as"] == job["keep_as"]
    posted = await metrics.call("POST", f"/jobs/{compare['job_id']}/results/metrics",
                                {"ticket": compare["ticket"], "model": "dibbo",
                                 "model_version": "0.1", "data": METRICS})
    assert posted.status_code == 200, posted.text
    feed = await metrics.call("GET", "/metrics")
    assert any(r["rec"] == job["rec"] and r["metrics"] == METRICS
               for r in feed.json()["results"])
    text = await metrics.call("GET", f"/recordings/{job['rec']}/transcript")
    assert text.status_code == 404                     # no machine reads a transcript

    pending = await pipeline.results_pending(limit=50, _=None)
    mine = [r for r in pending["sessions"] if r["job_id"] in (job["job_id"],
                                                               compare["job_id"])]
    assert {r["kind"] for r in mine} == {"transcript", "ner", "metrics"}
    for r in mine:
        assert hashlib.sha256(r["body"].encode("utf-8")).hexdigest() == r["body_sha256"]
    place = await pipeline.results_authorize(pipeline.ResultPlaceRequest(
        job_id=job["job_id"], kind="transcript"), _=None)
    assert place["object_key"] == key.replace(".v1.wav.enc", ".v1.transcript.json.enc")


async def test_every_wrong_result_is_refused(world):
    lab, metrics = await world.enrol("lab"), await world.enrol("metrics")
    _, _, job = await _claimed(world, lab)
    path = f"/jobs/{job['job_id']}/results"
    other = GrantIssuer(Ed25519PrivateKey.generate())
    real = api_v2.ctx.grants
    api_v2.ctx.grants = other
    forged = pipeline.issue_ticket({**job, "job_id": job["job_id"], "kind": "lab",
                                    "audio_sha256": bytes.fromhex(AUDIO_SHA)},
                                   {"machine_id": uuid.UUID(lab.id)})
    api_v2.ctx.grants = real
    cases = [
        ("forged ticket", f"{path}/transcript", _result({**job, "ticket": forged},
                                                        TRANSCRIPT), 403),
        ("wrong audio", f"{path}/transcript", _result(job, TRANSCRIPT,
                                                      audio_sha256="0" * 64), 409),
        ("NER first", f"{path}/ner", _result(job, NER), 409),
        ("bad format", f"{path}/transcript", _result(job, {"text": 5}), 422),
        ("unknown kind", f"{path}/notes", _result(job, {}), 404),
    ]
    for why, url, payload, status in cases:
        answer = await lab.call("POST", url, payload)
        assert answer.status_code == status, (why, answer.status_code, answer.text)
    stolen = await metrics.call("POST", f"{path}/transcript", _result(job, TRANSCRIPT))
    assert stolen.status_code == 403
    assert (await lab.call("POST", f"{path}/transcript",
                           _result(job, TRANSCRIPT))).status_code == 200
    changed = await lab.call("POST", f"{path}/transcript",
                             _result(job, {**TRANSCRIPT, "text": "অন্য"}))
    assert changed.status_code == 409


async def test_a_ticket_for_another_job_opens_nothing(world):
    lab = await world.enrol("lab")
    _, _, first = await _claimed(world, lab)
    _, _, second = await _claimed(world, lab)
    swapped = await lab.call("POST", f"/jobs/{second['job_id']}/results/transcript",
                             _result(first, TRANSCRIPT))
    assert swapped.status_code == 403


async def test_failures_back_off_then_park(world):
    lab = await world.enrol("lab")
    _, _, job = await _claimed(world, lab)
    failed = await lab.call("POST", f"/jobs/{job['job_id']}/fail",
                            {"ticket": job["ticket"], "reason": "GPU out of memory"})
    assert failed.json() == {"job_id": job["job_id"], "state": "ready",
                             "next_try_in_seconds": 300}
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_jobs SET attempts = $2, state = 'leased', "
                           "machine_id = $3, lease_until = now() + interval '1 hour' "
                           "WHERE job_id = $1", job["job_id"], pipeline.MAX_ATTEMPTS,
                           uuid.UUID(lab.id))
    parked = await lab.call("POST", f"/jobs/{job['job_id']}/fail",
                            {"ticket": job["ticket"], "reason": "still failing"})
    assert parked.json()["state"] == "parked"


async def test_a_lease_that_runs_out_returns_the_job(world):
    lab = await world.enrol("lab")
    _, _, job = await _claimed(world, lab)
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_jobs SET lease_until = now() - interval "
                           "'1 minute' WHERE job_id = $1", job["job_id"])
    await pipeline.sweep(force=True)
    late = await lab.call("POST", f"/jobs/{job['job_id']}/results/transcript",
                          _result(job, TRANSCRIPT))
    assert late.status_code == 409


async def test_switched_off_it_answers_nothing(world, monkeypatch):
    lab = await world.enrol("lab")
    monkeypatch.setenv("AIMS_PIPELINE", "off")
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 404


async def test_the_lab_receives_the_archived_wav_sealed_to_itself(world, tmp_path, monkeypatch):
    """Store -> archive worker (/seal) -> API -> agent: opens, and is the archived WAV."""
    import io
    import threading
    sys.path.insert(0, str(BACKEND / "archive_worker"))
    import cloudcopy
    import pipeline_seal
    import serve
    from test_serve import Store

    copy_key = os.urandom(32)
    store = Store()
    worker = serve.DecryptServer(("127.0.0.1", 0), key=copy_key, worker_key="wk",
                                 concurrency=2, allow_http=True)
    threading.Thread(target=worker.serve_forever, daemon=True).start()
    try:
        box_private, box_public = pipeline_seal.new_box_key()
        key = Ed25519PrivateKey.generate()
        enrolled = await pipeline.enrol_machine(pipeline.EnrolRequest(
            name=f"gpu-{uuid.uuid4().hex[:6]}", role="lab",
            sign_pubkey=key.public_key().public_bytes(*RAW).hex(),
            box_pubkey=box_public.hex(), allowed_ips=["127.0.0.1"], by="tests"), _=None)
        lab = Machine(world.client, enrolled["machine_id"], key)
        sid, object_key = await world.recording()
        stem = pipeline._stem(object_key)
        source = tmp_path / "a.wav"
        source.write_bytes(AUDIO)
        sealed = cloudcopy.encrypt_file(source, tmp_path / "a.wav.enc", copy_key,
                                        cloudcopy.binding(sid, "audio", stem=stem))
        url = store.put("object", sealed.path.read_bytes())
        api_v2.ctx.copy = SimpleNamespace(
            bucket="copies", get_presigned_download_url=lambda k, expires: url)
        monkeypatch.setenv("AIMS_DECRYPT_URL", f"http://127.0.0.1:{worker.server_address[1]}")
        monkeypatch.setenv("AIMS_WORKER_KEY", "wk")
        await pipeline.sweep(force=True)
        async with world.dbs.rec.acquire() as conn:        # other tests' jobs aside
            await conn.execute("UPDATE pipeline_jobs SET state = 'parked' WHERE kind = 'lab' "
                               "AND state = 'ready' AND session_id <> $1", sid)
        job = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"][0]

        refused = await lab.call("GET", f"/jobs/{job['job_id']}/audio")
        assert refused.status_code == 403                       # no ticket, no audio
        answer = await lab.call("GET", f"/jobs/{job['job_id']}/audio",
                                headers={"X-Pipeline-Ticket": job["ticket"]})
        assert answer.status_code == 200, answer.text
        size, chunks = pipeline_seal.open_sealed(io.BytesIO(answer.content).read,
                                                 box_private, job["job_id"])
        opened = b"".join(chunks)
        assert opened == AUDIO and hashlib.sha256(opened).hexdigest() == job["audio_sha256"]
        with pytest.raises(pipeline_seal.SealError):            # nobody else opens it
            n, other = pipeline_seal.open_sealed(io.BytesIO(answer.content).read,
                                                 pipeline_seal.new_box_key()[0], job["job_id"])
            b"".join(other)
    finally:
        worker.shutdown()
        store.http.shutdown()



# ---- hardening (054): the IP lock, alarms, and changing keys ----

async def _alerts(world, alert_type):
    async with world.dbs.rec.acquire() as conn:
        return [dict(r) for r in await conn.fetch(
            "SELECT severity, detail FROM integrity_alerts WHERE alert_type = $1", alert_type)]


async def test_a_lab_machine_cannot_be_enrolled_without_its_address(world):
    key = Ed25519PrivateKey.generate().public_key().public_bytes(*RAW).hex()
    for ips in (None, [], ["not-an-ip"]):
        with pytest.raises(Exception) as refused:
            await pipeline.enrol_machine(pipeline.EnrolRequest(
                name=f"lab-{uuid.uuid4().hex[:6]}", role="lab", sign_pubkey=key,
                box_pubkey=os.urandom(32).hex(), allowed_ips=ips, by="tests"), _=None)
        assert getattr(refused.value, "status_code", None) == 422


async def test_someone_using_an_enrolled_machines_name_pages_the_administrators(world):
    lab = await world.enrol("lab")
    walled = await world.enrol("lab", ips=["10.9.9.9"])
    forger = Machine(world.client, lab.id, Ed25519PrivateKey.generate())
    assert (await forger.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 401
    assert (await walled.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 403
    stranger = Machine(world.client, str(uuid.uuid4()), Ed25519PrivateKey.generate())
    assert (await stranger.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 401
    alerts = await _alerts(world, "pipeline_access_refused")
    reasons = {(a["severity"], json.loads(a["detail"])["reason"] if isinstance(a["detail"], str)
                else a["detail"]["reason"]) for a in alerts}
    assert ("critical", "signature") in reasons
    assert ("critical", "address") in reasons
    assert ("warning", "unknown machine") in reasons      # internet noise is not a page


async def test_fetching_far_more_audio_than_usual_pages_the_administrators(world, monkeypatch):
    lab = await world.enrol("lab")
    monkeypatch.setenv("AIMS_PIPELINE_AUDIO_PER_HOUR", "2")
    machine = {"machine_id": uuid.UUID(lab.id), "name": "gpu-volume-test"}
    for _ in range(3):
        await world.dbs.repo.audit(event_type="pipeline.audio_sent", actor_type="device",
                                   actor_id="gpu-volume-test", detail={})
    await pipeline._check_volume(machine)
    assert any(a["severity"] == "critical"
               for a in await _alerts(world, "pipeline_unusual_volume"))


def _proof(new_key, machine_id, sign_hex, box_hex):
    import base64
    message = pipeline.rotation_message(machine_id, sign_hex, box_hex)
    return base64.urlsafe_b64encode(new_key.sign(message)).rstrip(b"=").decode()


async def test_keys_change_only_when_an_administrator_approves(world):
    lab = await world.enrol("lab")
    new = Ed25519PrivateKey.generate()
    sign_hex = new.public_key().public_bytes(*RAW).hex()
    box_hex = os.urandom(32).hex()
    bad = await lab.call("POST", "/rotate", {"sign_pubkey": sign_hex, "box_pubkey": box_hex,
                                             "proof": _proof(Ed25519PrivateKey.generate(),
                                                             lab.id, sign_hex, box_hex)})
    assert bad.status_code == 403                        # must prove it holds the new key
    asked = await lab.call("POST", "/rotate", {"sign_pubkey": sign_hex, "box_pubkey": box_hex,
                                               "proof": _proof(new, lab.id, sign_hex, box_hex)})
    assert asked.status_code == 200, asked.text
    newcomer = Machine(world.client, lab.id, new)
    assert (await newcomer.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 401
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 200
    await pipeline.decide_rotation(lab.id, "approve", pipeline.RevokeRequest(by="tests"), _=None)
    assert (await newcomer.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 200
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 401
    async with world.dbs.rec.acquire() as conn:
        box = await conn.fetchval("SELECT box_pubkey FROM pipeline_machines WHERE "
                                  "machine_id = $1", uuid.UUID(lab.id))
    assert bytes(box).hex() == box_hex


async def test_a_rejected_key_change_leaves_the_old_keys(world):
    lab = await world.enrol("lab")
    new = Ed25519PrivateKey.generate()
    sign_hex = new.public_key().public_bytes(*RAW).hex()
    box_hex = os.urandom(32).hex()
    await lab.call("POST", "/rotate", {"sign_pubkey": sign_hex, "box_pubkey": box_hex,
                                       "proof": _proof(new, lab.id, sign_hex, box_hex)})
    await pipeline.decide_rotation(lab.id, "reject", pipeline.RevokeRequest(by="tests"), _=None)
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 200
    with pytest.raises(Exception):
        await pipeline.decide_rotation(lab.id, "approve", pipeline.RevokeRequest(by="tests"),
                                       _=None)


def test_the_agent_and_the_server_agree_on_the_key_change_proof():
    m, sign_hex, box_hex = str(uuid.uuid4()), "ab" * 32, "cd" * 32
    assert agent.rotation_message(m, sign_hex, box_hex) == \
        pipeline.rotation_message(m, sign_hex, box_hex)
    assert agent.ROTATE_DOMAIN == pipeline.ROTATE_DOMAIN
    assert agent.SIGNATURE_DOMAIN == pipeline.SIGNATURE_DOMAIN


# ---- the audit service (30 Nov 2026): named reads, stall alerts, whoami ----

async def _transcribed(world, lab):
    """A recording with the lab's transcript and NER accepted."""
    _, _, job = await _claimed(world, lab)
    for kind, data in (("transcript", TRANSCRIPT), ("ner", NER)):
        answer = await lab.call("POST", f"/jobs/{job['job_id']}/results/{kind}",
                                _result(job, data))
        assert answer.status_code == 200, answer.text
    return job


async def _audit_door(world, monkeypatch, who):
    """The portal's sign-in and the pipeline's routes on one app, as the audit door uses them."""
    from test_db_integration import _portal_app
    client = _portal_app(world.dbs, monkeypatch, google_email=who)
    client._transport.app.include_router(pipeline.router)
    return client


async def _signed_in_as(client, who, email, next_path="/dashboard"):
    from test_db_integration import _sign_in
    client.cookies.clear()
    who["value"] = email
    return await _sign_in(client, next_path)


async def test_an_auditor_opens_the_audit_door_and_nothing_else(world, monkeypatch):
    lab = await world.enrol("lab")
    job = await _transcribed(world, lab)
    who = {"value": "owner@uiu.example"}
    async with await _audit_door(world, monkeypatch, who) as client:
        await _signed_in_as(client, who, "owner@uiu.example")
        added = await client.post("/api/v2/admin/people", headers={"X-AIMS-Portal": "1"},
                                  json={"email": "Reviewer@UIU.example", "role": "auditor"})
        assert added.status_code == 200 and added.json()["role"] == "auditor", added.text
        assert (await client.post("/api/v2/admin/people/db-login", headers={"X-AIMS-Portal": "1"},
                                  json={"email": "reviewer@uiu.example"})).status_code == 409

        # Not signed in: the door sends a browser to sign in, and back to the door.
        client.cookies.clear()
        page = await client.get("/auth/check-audit", headers={"Accept": "text/html"})
        assert page.status_code == 302
        assert page.headers["location"] == ("https://aims.test/auth/login"
                                            "?next=/api/v2/pipeline/audit/open")
        assert (await client.get("/auth/check-audit")).status_code == 401
        back = await _signed_in_as(client, who, "reviewer@uiu.example",
                                   "/api/v2/pipeline/audit/open")
        assert back.status_code == 302 and back.headers["location"] == "/api/v2/pipeline/audit/open"
        door = await client.get("/api/v2/pipeline/audit/open")
        assert door.status_code == 302 and door.headers["location"] == "https://aims.test:8444/"

        # The audit door: in, with their email for the dashboard.
        ok = await client.get("/auth/check-audit")
        assert ok.status_code == 200 and ok.headers["x-portal-email"] == "reviewer@uiu.example"
        text = await client.get(f"/api/v2/pipeline/audit/transcript/{job['rec']}")
        assert text.status_code == 200 and text.json()["transcript"]["text"] == TRANSCRIPT["text"]
        # Everywhere else: not signed in, or told where their dashboard is.
        assert (await client.get("/auth/me")).status_code == 401
        for path in ("/api/v2/dashboard/recordings", "/dashboard", "/db/", "/api/v2/admin/people"):
            check = await client.get("/auth/check", headers={"X-Forwarded-Uri": path})
            assert check.status_code == 403 and "audit dashboard" in check.text, path
        assert (await client.get("/api/v2/pipeline/admin/status")).status_code == 401

        # A researcher is not an auditor.
        await _signed_in_as(client, who, "owner@uiu.example")
        await client.post("/api/v2/admin/people", headers={"X-AIMS-Portal": "1"},
                          json={"email": "researcher@uiu.example", "role": "researcher"})
        await _signed_in_as(client, who, "researcher@uiu.example")
        assert (await client.get("/auth/check-audit")).status_code == 403
        assert (await client.get(f"/api/v2/pipeline/audit/transcript/{job['rec']}")
                ).status_code == 401

    async with world.dbs.rec.acquire() as conn:
        rows = await conn.fetch("SELECT actor_type, actor_id, detail FROM audit_log "
                                "WHERE event_type = 'pipeline.transcript_read'")
    reads = [(r["actor_type"], r["actor_id"]) for r in rows]
    assert ("admin", "reviewer@uiu.example") in reads


async def test_one_person_reading_far_more_transcripts_than_usual_pages_the_administrators(
        world, monkeypatch):
    lab = await world.enrol("lab")
    job = await _transcribed(world, lab)
    who = {"value": "owner@uiu.example"}
    monkeypatch.setenv("AIMS_PIPELINE_TRANSCRIPTS_PER_HOUR", "2")
    async with await _audit_door(world, monkeypatch, who) as client:
        await _signed_in_as(client, who, "owner@uiu.example")      # an admin may read too
        for _ in range(3):
            answer = await client.get(f"/api/v2/pipeline/audit/transcript/{job['rec']}")
            assert answer.status_code == 200, answer.text
    alerts = await _alerts(world, "pipeline_unusual_reads")
    assert any(a["severity"] == "critical" for a in alerts)


async def _clear_queue(world):
    async with world.dbs.rec.acquire() as conn:      # other tests' jobs aside
        await conn.execute("UPDATE pipeline_jobs SET state = 'parked' WHERE state IN "
                           "('ready', 'leased')")
        await conn.execute("UPDATE pipeline_jobs SET done_at = now() - interval '1 day' "
                           "WHERE done_at IS NOT NULL")
        await conn.execute("UPDATE pipeline_machines SET revoked_at = now() "
                           "WHERE revoked_at IS NULL")
        await conn.execute("DELETE FROM integrity_alerts WHERE alert_type IN "
                           "('pipeline_stalled', 'pipeline_machine_silent')")


async def test_nothing_moving_for_two_hours_is_an_alert_but_a_long_queue_is_not(world):
    await _clear_queue(world)
    sid, _ = await world.recording()
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_jobs SET created_at = now() - interval '3 hours' "
                           "WHERE session_id = $1", sid)
    found = await pipeline.stall_alerts()
    assert found["stalled"] == ["lab"]
    stalled = await _alerts(world, "pipeline_stalled")
    assert len(stalled) == 1 and stalled[0]["severity"] == "warning"

    # a lab job finished an hour ago: the queue is moving, just long
    await _clear_queue(world)
    old, _ = await world.recording()
    busy, _ = await world.recording()
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_jobs SET created_at = now() - interval '3 hours' "
                           "WHERE session_id = $1", old)
        await conn.execute("UPDATE pipeline_jobs SET state = 'done', done_at = now() - "
                           "interval '1 hour' WHERE session_id = $1", busy)
    assert (await pipeline.stall_alerts())["stalled"] == []


async def test_a_machine_with_work_waiting_that_is_not_seen_is_an_alert(world):
    await _clear_queue(world)
    lab = await world.enrol("lab")
    await world.recording()
    await pipeline.sweep(force=True)
    assert (await pipeline.stall_alerts())["silent"] == []      # just enrolled
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_machines SET enrolled_at = now() - interval "
                           "'2 hours', last_seen_at = now() - interval '45 minutes' "
                           "WHERE machine_id = $1", uuid.UUID(lab.id))
    found = await pipeline.stall_alerts()
    assert len(found["silent"]) == 1
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).status_code == 200
    await _clear_queue(world)


async def test_the_workers_pass_queues_jobs_with_no_machine_connected(world):
    sid, _ = await world.recording()
    pipeline._last_sweep = 0.0
    await pipeline.results_pending(limit=10, _=None)
    async with world.dbs.rec.acquire() as conn:
        queued = await conn.fetchval("SELECT count(*) FROM pipeline_jobs WHERE kind = 'lab' "
                                     "AND session_id = $1", sid)
    assert queued == 1


async def test_an_unknown_machine_learns_the_address_it_calls_from(world):
    stranger = Machine(world.client, str(uuid.uuid4()), Ed25519PrivateKey.generate())
    answer = await stranger.call("POST", "/claim", {"max": 1, "wait": 0})
    assert answer.status_code == 401
    assert "this request came from 127.0.0.1" in answer.json()["detail"]
    assert agent.address_from_refusal(answer.text) == "127.0.0.1"


async def test_a_lab_job_says_where_its_local_copy_is_kept(world):
    """2 Dec 2026: the lab agent keeps a locked copy in the archive's own folder layout."""
    lab = await world.enrol("lab")
    _, _, job = await _claimed(world, lab)
    async with world.dbs.rec.acquire() as conn:
        key = await conn.fetchval("SELECT copy_object_key FROM pipeline_jobs WHERE job_id = $1",
                                  job["job_id"])
    folder, _, name = key.rpartition("/")
    assert job["keep_as"] == {"folder": folder,
                              "name": name[:-len(".wav.enc")]}
    assert job["keep_as"]["name"].endswith(".v1")


async def test_a_full_keep_folder_tells_the_owner_once(world):
    lab = await world.enrol("lab")
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("DELETE FROM integrity_alerts WHERE alert_type = 'pipeline_keep_full'")
    for _ in range(2):
        answer = await lab.call("POST", "/claim", {"max": 1, "wait": 0, "keeping": "full"})
        assert answer.status_code == 200, answer.text
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0, "keeping": "ok"})
            ).status_code == 200
    full = await _alerts(world, "pipeline_keep_full")
    assert len(full) == 1 and full[0]["severity"] == "warning"
    assert (await lab.call("POST", "/claim", {"max": 1, "wait": 0, "keeping": "nonsense"})
            ).status_code == 422


async def test_no_compare_job_waits_while_no_metrics_machine_is_enrolled(world):
    """2 Dec 2026: on the real server the lab runs before the audit service exists."""
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_machines SET revoked_at = now(), revoked_by = 't' "
                           "WHERE role = 'metrics' AND revoked_at IS NULL")
    lab = await world.enrol("lab")
    _, _, job = await _claimed(world, lab)
    for kind, data in (("transcript", TRANSCRIPT), ("ner", NER)):
        ok = await lab.call("POST", f"/jobs/{job['job_id']}/results/{kind}", _result(job, data))
        assert ok.status_code == 200, ok.text
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        lab_run = await conn.fetchval("SELECT copy_object_key FROM pipeline_jobs WHERE job_id = $1",
                                      job["job_id"])
        waiting = await conn.fetchval("SELECT count(*) FROM pipeline_jobs WHERE kind = 'compare' "
                                      "AND copy_object_key = $1", lab_run)
    assert waiting == 0
    await world.enrol("metrics")
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM pipeline_jobs WHERE kind = 'compare' "
                                   "AND copy_object_key = $1", lab_run) == 1



async def test_an_empty_ner_for_a_spoken_transcript_is_refused_and_rerun_cleanly(world):
    """13 Dec 2026, the owner: a blank NER is not stored; the lab gets NER_EMPTY and
    runs it again, and the new run can post a different transcript without a conflict."""
    lab = await world.enrol("lab")
    sid, key, job = await _claimed(world, lab)
    path = f"/jobs/{job['job_id']}/results"
    assert (await lab.call("POST", f"{path}/transcript", _result(job, TRANSCRIPT))).status_code == 200
    empty = await lab.call("POST", f"{path}/ner", _result(job, {"entities": []}))
    assert empty.status_code == 422 and empty.json()["code"] == "NER_EMPTY", empty.text
    async with world.dbs.rec.acquire() as conn:
        kept = await conn.fetchval("SELECT count(*) FROM pipeline_results WHERE job_id = $1",
                                   job["job_id"])
        state = await conn.fetchval("SELECT state FROM pipeline_jobs WHERE job_id = $1", job["job_id"])
    assert kept == 0 and state == "leased"          # nothing stored; still the lab's to finish
    again = {**TRANSCRIPT, "text": TRANSCRIPT["text"] + " (দ্বিতীয়বার)"}
    assert (await lab.call("POST", f"{path}/transcript", _result(job, again))).status_code == 200
    assert (await lab.call("POST", f"{path}/ner", _result(job, NER))).status_code == 200
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT state FROM pipeline_jobs WHERE job_id = $1",
                                   job["job_id"]) == "done"


async def test_a_silent_recording_keeps_its_empty_ner(world):
    lab = await world.enrol("lab")
    sid, key, job = await _claimed(world, lab)
    path = f"/jobs/{job['job_id']}/results"
    silent = {"language": "bn", "text": "", "segments": []}
    assert (await lab.call("POST", f"{path}/transcript", _result(job, silent))).status_code == 200
    empty = await lab.call("POST", f"{path}/ner", _result(job, {"entities": []}))
    assert empty.status_code == 200, empty.text



async def test_a_job_waiting_for_the_labs_review_is_kept_for_it_and_accepts_results(world):
    """14 Dec 2026: the lab approves results by hand. While it waits, the job is
    reserved for it (not offered again, not counted, never parked); when approved,
    the results are accepted with a fresh ticket."""
    lab, other = await world.enrol("lab"), await world.enrol("lab")
    sid, key, job = await _claimed(world, lab)
    path = f"/jobs/{job['job_id']}"
    review = await lab.call("POST", f"{path}/review", {"ticket": job["ticket"], "reason": "PreviouslyHeld"})
    assert review.status_code == 200, review.text
    assert review.json()["state"] == "review" and review.json()["ticket"]
    async with world.dbs.rec.acquire() as conn:
        row = await conn.fetchrow("SELECT state, attempts, machine_id FROM pipeline_jobs WHERE job_id = $1",
                                  job["job_id"])
    assert row["state"] == "review" and row["attempts"] == 0 and str(row["machine_id"]) == lab.id
    await pipeline.sweep(force=True)
    for m in (lab, other):                                  # never offered again
        offered = (await m.call("POST", "/claim", {"max": 4, "wait": 0})).json()["jobs"]
        assert job["job_id"] not in [j["job_id"] for j in offered]
    assert (await other.call("POST", f"{path}/ticket")).status_code == 409
    fresh = await lab.call("POST", f"{path}/ticket")
    assert fresh.status_code == 200, fresh.text
    ticket = fresh.json()["ticket"]
    assert (await lab.call("POST", f"{path}/results/transcript",
                           _result(job, TRANSCRIPT, ticket=ticket))).status_code == 200
    assert (await lab.call("POST", f"{path}/results/ner",
                           _result(job, NER, ticket=ticket))).status_code == 200
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT state FROM pipeline_jobs WHERE job_id = $1",
                                   job["job_id"]) == "done"


async def test_a_rejected_review_can_be_handed_back(world):
    lab = await world.enrol("lab")
    sid, key, job = await _claimed(world, lab)
    path = f"/jobs/{job['job_id']}"
    ticket = (await lab.call("POST", f"{path}/review", {"ticket": job["ticket"]})).json()["ticket"]
    back = await lab.call("POST", f"{path}/fail", {"ticket": ticket, "reason": "ReviewFindings"})
    assert back.status_code == 200 and back.json()["state"] == "ready", back.text



async def test_only_grade_a_to_c_over_three_minutes_go_to_the_lab(world):
    """2 Jan 2027, the owner: grade A-C and more than 3 minutes go to the lab;
    short or silent ones are skipped with the reason, and never offered."""
    lab = await world.enrol("lab")
    good, _ = await world.recording()
    short, _ = await world.recording(seconds=175)
    silent, _ = await world.recording(track=SILENT_TRACK)
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        rows = {r["session_id"]: (r["state"], r["last_error"]) for r in await conn.fetch(
            "SELECT session_id, state, last_error FROM pipeline_jobs WHERE kind = 'lab' "
            "AND session_id = ANY($1)", [good, short, silent])}
    assert rows[good] == ("ready", None)
    assert rows[short] == ("skipped", "not sent to the lab: 3 minutes or shorter")
    assert rows[silent] == ("skipped", "not sent to the lab: grade E (no sound)")
    offered = (await lab.call("POST", "/claim", {"max": 16, "wait": 0})).json()["jobs"]
    sessions = {j["rec"] for j in offered}
    async with world.dbs.rec.acquire() as conn:
        recs = {r["session_id"]: r["rec"] for r in await conn.fetch(
            "SELECT session_id, rec FROM pipeline_jobs WHERE session_id = ANY($1)", [good, short, silent])}
    assert recs[good] in sessions and recs[short] not in sessions and recs[silent] not in sessions


async def test_a_recording_waits_for_its_sound_map(world):
    sid, _ = await world.recording(track=b"")
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM pipeline_jobs WHERE session_id = $1", sid) == 0


async def test_the_rule_is_applied_once_to_jobs_already_waiting(world):
    sid, _ = await world.recording()
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:          # became short after it was queued
        await conn.execute("UPDATE sessions SET total_duration_seconds = 90 WHERE session_id = $1", sid)
    skipped = await pipeline.apply_lab_rule_to_waiting()
    assert skipped == {"not sent to the lab: 3 minutes or shorter": 1}
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT state FROM pipeline_jobs WHERE session_id = $1", sid) == "skipped"


def _track(good: int) -> bytes:
    """Two minutes of quiet room, then `good` seconds of loud speech and the rest faint."""
    return bytes([30]) * 120 + bytes([80]) * good + bytes([62]) * (480 - good)


async def test_the_lab_gets_grade_a_first_then_b_and_c(world):
    """26 Dec 2026, the owner: all grade A first, then B, then C; the
    oldest first inside a grade, however late a better one came."""
    lab = await world.enrol("lab")
    tracks = {"B": _track(290), "C": _track(150), "A": _track(430)}
    order = []
    for grade in ("C", "B", "A", "A2", "B2"):
        sid, _ = await world.recording(track=tracks[grade[0]])
        await pipeline.sweep(force=True)
        order.append((grade, sid))
    async with world.dbs.rec.acquire() as conn:
        rows = {r["session_id"]: r for r in await conn.fetch(
            "SELECT session_id, rec, grade FROM pipeline_jobs WHERE kind = 'lab' "
            "AND session_id = ANY($1)", [sid for _, sid in order])}
    assert {g: rows[sid]["grade"] for g, sid in order} == {g: g[0] for g, _ in order}
    names = {rows[sid]["rec"]: g for g, sid in order}
    sent = []
    for _ in range(200):
        jobs = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"]
        if not jobs:
            break
        sent += [names[j["rec"]] for j in jobs if j["rec"] in names]
        async with world.dbs.rec.acquire() as conn:      # make room for the next one
            await conn.execute("UPDATE pipeline_jobs SET state = 'done', done_at = now() "
                               "WHERE job_id = $1", jobs[0]["job_id"])
    assert sent == ["A", "A2", "B", "B2", "C"]


async def test_jobs_already_waiting_get_their_grade(world):
    """Those queued before the order existed, the held ones too; without a
    sound map there is no grade. A held job stays held."""
    plain, _ = await world.recording(track=_track(290))
    held, _ = await world.recording(track=_track(430))
    unknown, _ = await world.recording()
    await pipeline.sweep(force=True)
    sids = [plain, held, unknown]
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_jobs SET grade = NULL WHERE session_id = ANY($1)", sids)
        await conn.execute("UPDATE pipeline_jobs SET next_try_at = '2099-01-01', last_error = "
                           "'held by the owner' WHERE session_id = $1", held)
        await conn.execute("DELETE FROM sound_maps WHERE session_id = $1", unknown)
    await pipeline.apply_lab_rule_to_waiting()
    async with world.dbs.rec.acquire() as conn:
        rows = {r["session_id"]: r for r in await conn.fetch(
            "SELECT session_id, state, grade, last_error, next_try_at FROM pipeline_jobs "
            "WHERE session_id = ANY($1)", sids)}
    assert rows[plain]["grade"] == "B" and rows[held]["grade"] == "A"
    assert rows[unknown]["grade"] is None and rows[unknown]["state"] == "ready"
    assert rows[held]["last_error"] == "held by the owner" and rows[held]["next_try_at"].year >= 2098


async def _due(world, job_id):
    async with world.dbs.rec.acquire() as conn:
        await conn.execute("UPDATE pipeline_jobs SET next_try_at = now() WHERE job_id = $1", job_id)


async def test_waiting_for_the_labs_approval_is_not_a_failure(world):
    """30 Dec 2026: the lab's program says /fail while a result waits for a person's
    approval. However often, the job is offered again and the approved result comes."""
    lab = await world.enrol("lab")
    sid, key, job = await _claimed(world, lab)
    for reason in ["ReviewFindings"] + ["PreviouslyHeld"] * 8:
        answer = await lab.call("POST", f"/jobs/{job['job_id']}/fail",
                                {"ticket": job["ticket"], "reason": reason})
        assert answer.json()["state"] == "ready", answer.text
        assert 7100 < answer.json()["next_try_in_seconds"] <= 7200
        async with world.dbs.rec.acquire() as conn:
            row = await conn.fetchrow("SELECT attempts, waiting_since FROM pipeline_jobs "
                                      "WHERE job_id = $1", job["job_id"])
        assert row["attempts"] == 0 and row["waiting_since"] is not None
        await _due(world, job["job_id"])
        job = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"][0]
    path = f"/jobs/{job['job_id']}/results"
    assert (await lab.call("POST", f"{path}/transcript", _result(job, TRANSCRIPT))).status_code == 200
    assert (await lab.call("POST", f"{path}/ner", _result(job, NER))).status_code == 200
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT state FROM pipeline_jobs WHERE job_id = $1",
                                   job["job_id"]) == "done"


async def test_an_approval_wait_is_asked_less_often_and_a_real_failure_still_counts(world):
    lab = await world.enrol("lab")
    _, _, job = await _claimed(world, lab)
    for days, seconds in ((3, 6 * 3600), (20, 24 * 3600)):
        async with world.dbs.rec.acquire() as conn:
            await conn.execute("UPDATE pipeline_jobs SET waiting_since = now() - "
                               "make_interval(days => $2) WHERE job_id = $1", job["job_id"], days)
        answer = await lab.call("POST", f"/jobs/{job['job_id']}/fail",
                                {"ticket": job["ticket"], "reason": "PreviouslyHeld"})
        assert abs(answer.json()["next_try_in_seconds"] - seconds) < 60
        await _due(world, job["job_id"])
        job = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"][0]
    failed = await lab.call("POST", f"/jobs/{job['job_id']}/fail",
                            {"ticket": job["ticket"], "reason": "model command exited with status 1"})
    assert failed.json()["next_try_in_seconds"] == 300
    async with world.dbs.rec.acquire() as conn:
        row = await conn.fetchrow("SELECT attempts, waiting_since FROM pipeline_jobs "
                                  "WHERE job_id = $1", job["job_id"])
    assert row["attempts"] == 1 and row["waiting_since"] is None


async def test_a_job_waiting_for_approval_goes_before_new_work(world):
    """Its result is ready: a grade B one must not wait for every new grade A."""
    lab = await world.enrol("lab")
    b, _ = await world.recording(track=_track(290))
    await pipeline.sweep(force=True)
    job = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"][0]
    await lab.call("POST", f"/jobs/{job['job_id']}/fail",
                   {"ticket": job["ticket"], "reason": "ReviewFindings"})
    await world.recording()                                  # a new grade A
    await pipeline.sweep(force=True)
    first = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"][0]
    assert first["job_id"] != job["job_id"]                   # its 2 hours are not over
    await _due(world, job["job_id"])
    await world.recording()
    await pipeline.sweep(force=True)
    second = (await lab.call("POST", "/claim", {"max": 1, "wait": 0})).json()["jobs"][0]
    assert second["job_id"] == job["job_id"]


async def test_the_jobs_parked_for_approval_start_again_once(world):
    """Migration 064: only those parked or counted for the approval, and only once."""
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "scripts"
           / "064_v3_lab_approval_wait.sql").read_text(encoding="utf-8")
    sids = [(await world.recording())[0] for _ in range(3)]
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        for sid, reason in zip(sids, ("PreviouslyHeld", "ReviewFindings",
                                      "model command exited with status 1")):
            await conn.execute("UPDATE pipeline_jobs SET state = 'parked', attempts = 4, "
                               "last_error = $2 WHERE session_id = $1", sid, reason)
        await conn.execute(sql)
        states = [await conn.fetchrow("SELECT state, attempts, waiting_since FROM pipeline_jobs "
                                      "WHERE session_id = $1", sid) for sid in sids]
        assert [(r["state"], r["attempts"]) for r in states] == [("ready", 0), ("ready", 0), ("parked", 4)]
        await conn.execute("UPDATE pipeline_jobs SET next_try_at = '2099-01-01' WHERE session_id = $1", sids[0])
        await conn.execute(sql)
        assert (await conn.fetchval("SELECT next_try_at FROM pipeline_jobs WHERE session_id = $1",
                                    sids[0])).year >= 2098


async def test_grade_d_is_not_sent_but_work_waiting_for_approval_stays(world):
    """2 Jan 2027: new and waiting grade D recordings are set aside; one the lab has
    already worked keeps its place, so its approved result is not refused."""
    new, _ = await world.recording(track=_track(50))
    worked, _ = await world.recording()
    await pipeline.sweep(force=True)
    async with world.dbs.rec.acquire() as conn:
        row = await conn.fetchrow("SELECT state, last_error FROM pipeline_jobs WHERE session_id = $1", new)
        assert tuple(row) == ("skipped", "not sent to the lab: grade D (little clear speech)")
        await conn.execute("UPDATE sessions SET total_duration_seconds = 90 WHERE session_id = $1", worked)
        await conn.execute("UPDATE pipeline_jobs SET waiting_since = now(), last_error = "
                           "'PreviouslyHeld' WHERE session_id = $1", worked)
    assert await pipeline.apply_lab_rule_to_waiting() == {}
    async with world.dbs.rec.acquire() as conn:
        assert await conn.fetchval("SELECT state FROM pipeline_jobs WHERE session_id = $1",
                                   worked) == "ready"
