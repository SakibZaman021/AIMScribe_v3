"""
The pipeline agent's handling of one job (agent.Job), against a stand-in server
and a stand-in model command.

    cd pipeline_agent && python -m pytest -q test_agent.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import wave
import time
import tempfile
from pathlib import Path

import pytest

import agent
import pipeline_seal

AUDIO = os.urandom(4000)
MODEL = Path(tempfile.gettempdir()) / "aimscribe_fake_model.py"
MODEL.write_text("""
import json, sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
out = args["--out"]
if "--audio" in args:
    json.dump({"language": "bn", "text": "জ্বর"}, open(out + "/transcript.json", "w", encoding="utf-8"))
    json.dump({"entities": [{"type": "symptom", "text": "জ্বর"}]}, open(out + "/ner.json", "w", encoding="utf-8"))
else:
    json.dump({"scores": {"recall": 1.0}}, open(out + "/metrics.json", "w"))
json.dump({"model": "fake", "model_version": "1"}, open(out + "/model.json", "w"))
""", encoding="utf-8")


class Response:
    def __init__(self, body=b"", payload=None):
        self.raw, self.payload = io.BytesIO(body), payload

    def json(self):
        return self.payload

    def close(self):
        pass


class FakeServer:
    def __init__(self, sealed=b"", inputs=None):
        self.sealed, self.inputs, self.calls = sealed, inputs, []

    def call(self, method, path, payload=None, **kw):
        self.calls.append((method, path, payload, kw.get("headers")))
        if path.endswith("/audio"):
            return Response(self.sealed)
        if path.endswith("/inputs"):
            return Response(payload=self.inputs)
        return Response(payload={"status": "accepted"})


def a_job(sha=None, job_id="lab_" + "a" * 32):
    return {"job_id": job_id, "ticket": "T", "rec": "rec_" + "b" * 32,
            "audio_sha256": sha or hashlib.sha256(AUDIO).hexdigest()}


def command():
    return f'"{sys.executable}" "{MODEL}"'


def test_a_lab_job_opens_checks_runs_posts_and_leaves_nothing(tmp_path):
    private, public = pipeline_seal.new_box_key()
    job = a_job()
    sealed = b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"]))
    server = FakeServer(sealed)
    agent.Job(server, job, "lab", command(), tmp_path, private).run()
    posted = [(p, b) for m, p, b, h in server.calls if "/results/" in p]
    assert [p.rsplit("/", 1)[-1] for p, _ in posted] == ["transcript", "ner"]
    for _, body in posted:
        assert body["ticket"] == "T" and body["audio_sha256"] == job["audio_sha256"]
    audio_call = next(c for c in server.calls if c[1].endswith("/audio"))
    assert audio_call[3] == {"X-Pipeline-Ticket": "T"}
    assert list(tmp_path.iterdir()) == []                      # no audio, no files kept


def test_audio_that_is_not_the_archived_wav_is_never_transcribed(tmp_path):
    private, public = pipeline_seal.new_box_key()
    job = a_job(sha="0" * 64)
    sealed = b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"]))
    server = FakeServer(sealed)
    agent.Job(server, job, "lab", command(), tmp_path, private).run()
    assert not any("/results/" in c[1] for c in server.calls)
    failed = [c for c in server.calls if c[1].endswith("/fail")]
    assert failed and "hash" in failed[0][2]["reason"]
    assert list(tmp_path.iterdir()) == []


def test_a_metrics_job_posts_its_metrics(tmp_path):
    server = FakeServer(inputs={"job_id": "cmp_x", "prescription": {}, "ner": {}})
    agent.Job(server, a_job(job_id="cmp_" + "c" * 32), "metrics", command(),
              tmp_path, None).run()
    posted = [c for c in server.calls if c[1].endswith("/results/metrics")]
    assert posted and posted[0][2]["data"] == {"scores": {"recall": 1.0}}


STEM = "0a1b2c3d-1111-4222-8333-444455556666_258-4_AALO_KARAIL_visit-1a2b3c4d_101502_102233_20261205"
DELIVERY = {"job_id": "cmp_x", "rec": "rec_x",
            "original": {"visit": {"doctor_id": "258-4"}, "prescription": {"items": [{"drug": "Tab. Napa 500 mg"}]}},
            "transcript": {"language": "bn", "text": "জ্বর"},
            "ner": {"entities": [{"type": "symptom", "text": "জ্বর"}]},
            "keep_as": {"folder": "AALO_KARAIL/258-4/2026-12-05/0a1b2c3d-1111-4222-8333-444455556666_"
                                  "258-4_visit-1a2b3c4d", "name": STEM + ".v1"}}


def test_delivery_puts_the_three_files_under_the_archive_name(tmp_path):
    # a short root: the archive names are long, and Windows stops at 260 characters
    inbox, work = Path(tempfile.mkdtemp(prefix="in")), tmp_path / "work"
    work.mkdir()
    server = FakeServer(inputs=DELIVERY)
    agent.Job(server, a_job(job_id="cmp_" + "d" * 32), "metrics", agent.Deliverer(inbox),
              work, None).run()
    folder = inbox / DELIVERY["keep_as"]["folder"]
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [STEM + ".json", STEM + ".v1.transcript.json", STEM + ".v1.ner.json"])
    assert json.loads((folder / (STEM + ".json")).read_text(encoding="utf-8")) == DELIVERY["original"]
    assert json.loads((folder / (STEM + ".v1.ner.json")).read_text(encoding="utf-8")) == {"file_stem": STEM, **DELIVERY["ner"]}
    receipt = [c for c in server.calls if c[1].endswith("/results/metrics")][0][2]
    assert receipt["model"] == "aimscribe-delivery" and receipt["data"]["scores"] == {}
    assert len(receipt["data"]["details"]["delivered"]) == 3


@pytest.mark.skipif(sys.platform == "win32", reason="set-group-ID folders are a Linux thing")
def test_delivery_folders_keep_the_inboxs_set_group_id(tmp_path):
    import stat
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    os.chmod(inbox, 0o2770)
    folder, _, _ = agent.Deliverer(inbox).place(DELIVERY["keep_as"])
    while folder != inbox:
        assert folder.stat().st_mode & stat.S_ISGID, folder      # never cleared on the way down
        folder = folder.parent


@pytest.mark.parametrize("change", [{"transcript": None}, {"ner": None}, {"original": {}},
                                    {"keep_as": {"folder": "../../etc", "name": STEM + ".v1"}},
                                    {"keep_as": {"folder": "A/b", "name": "no-run"}}])
def test_delivery_writes_nothing_until_everything_is_there_and_safe(tmp_path, change):
    inbox = tmp_path / "inbox"
    (tmp_path / "work").mkdir()
    server = FakeServer(inputs={**DELIVERY, **change})
    agent.Job(server, a_job(job_id="cmp_" + "e" * 32), "metrics", agent.Deliverer(inbox),
              tmp_path / "work", None).run()
    assert not any(c[1].endswith("/results/metrics") for c in server.calls)
    assert any(c[1].endswith("/fail") for c in server.calls)          # tried again later
    assert not [p for p in inbox.rglob("*") if p.is_file()]


def test_keygen_never_overwrites_keys(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(agent.PASSPHRASE_ENV, "correct horse battery staple")
    agent.keygen(tmp_path / "keys")
    shown = capsys.readouterr().out
    assert "sign_pubkey:" in shown and "box_pubkey:" in shown
    with pytest.raises(SystemExit):
        agent.keygen(tmp_path / "keys")


# ---- a model that already runs as an HTTP service on this machine (--model-url) ----

import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


class ModelAPI:
    """A stand-in for Rahat's own service, on 127.0.0.1."""

    def __init__(self, fail_ner=False, token=None):
        self.seen, api = [], self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authorised(self):
                if token and self.headers.get("Authorization") != f"Bearer {token}":
                    self._send(401, {"detail": "token"})
                    return False
                return True

            def do_GET(self):
                if self._authorised():
                    api.seen.append(("GET", self.path, b""))
                    self._send(200, {"model": "rahat-bn-asr", "model_version": "2026.11.1"})

            def do_POST(self):
                if not self._authorised():
                    return
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                api.seen.append(("POST", self.path, body))
                if self.path == "/v1/transcribe":
                    self._send(200, {"language": "bn", "text": "জ্বর আছে"})
                elif self.path == "/v1/ner":
                    if fail_ner:
                        self._send(500, {"detail": "GPU out of memory"})
                    else:
                        self._send(200, {"entities": [{"type": "symptom", "text": "জ্বর"}]})
                elif self.path == "/v1/compare":
                    self._send(200, {"scores": {"recall": 0.5}})
                else:
                    self._send(404, {"detail": "no"})

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"


def test_a_lab_job_through_the_models_own_api(tmp_path, monkeypatch):
    api = ModelAPI(token="local-secret")
    try:
        private, public = pipeline_seal.new_box_key()
        job = a_job()
        sealed = b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"]))
        server = FakeServer(sealed)
        service = agent.ModelService(api.url, token="local-secret")
        agent.Job(server, job, "lab", service, tmp_path, private).run()
        posted = {p.rsplit("/", 1)[-1]: b for m, p, b, h in server.calls if "/results/" in p}
        assert posted["transcript"]["data"] == {"language": "bn", "text": "জ্বর আছে"}
        assert posted["ner"]["model"] == "rahat-bn-asr"
        assert posted["ner"]["audio_sha256"] == job["audio_sha256"]
        upload = next(b for m, p, b in api.seen if p == "/v1/transcribe")
        assert AUDIO in upload                                  # the WAV went to the model
        ner_call = json.loads(next(b for m, p, b in api.seen if p == "/v1/ner"))
        assert ner_call["text"] == "জ্বর আছে"
        assert list(tmp_path.iterdir()) == []
    finally:
        api.http.shutdown()


def test_an_error_from_the_model_api_is_reported_not_posted(tmp_path):
    api = ModelAPI(fail_ner=True)
    try:
        private, public = pipeline_seal.new_box_key()
        job = a_job()
        sealed = b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"]))
        server = FakeServer(sealed)
        agent.Job(server, job, "lab", agent.ModelService(api.url), tmp_path, private).run()
        assert not any(p.endswith("/results/ner") for m, p, b, h in server.calls)
        failed = [b for m, p, b, h in server.calls if p.endswith("/fail")]
        assert failed and "GPU out of memory" in failed[0]["reason"]
    finally:
        api.http.shutdown()


def test_a_metrics_job_through_the_models_own_api(tmp_path):
    api = ModelAPI()
    try:
        server = FakeServer(inputs={"job_id": "cmp_x", "prescription": {}, "ner": {}})
        agent.Job(server, a_job(job_id="cmp_" + "c" * 32), "metrics",
                  agent.ModelService(api.url), tmp_path, None).run()
        posted = [b for m, p, b, h in server.calls if p.endswith("/results/metrics")]
        assert posted and posted[0]["data"] == {"scores": {"recall": 0.5}}
    finally:
        api.http.shutdown()


def test_the_model_url_must_be_on_this_machine():
    for bad in ("http://10.0.0.5:8000", "http://gpu.example.org:8000", "https://1.2.3.4"):
        with pytest.raises(SystemExit):
            agent.ModelService(bad)
    for good in ("http://127.0.0.1:8000", "http://localhost:9000", "http://[::1]:8000"):
        agent.ModelService(good)



# ---- keys encrypted at rest, and changing them ----

def test_keys_are_encrypted_and_need_their_passphrase(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(agent.PASSPHRASE_ENV, "s3cret phrase")
    agent.keygen(tmp_path)
    for name in ("sign.key", "box.key"):
        assert b"ENCRYPTED" in (tmp_path / name).read_bytes()
    assert agent.Keys(tmp_path, b"s3cret phrase").box is not None
    with pytest.raises(SystemExit):
        agent.Keys(tmp_path, b"wrong")
    with pytest.raises(SystemExit):
        agent.Keys(tmp_path, None)


def test_unencrypted_keys_are_refused_unless_asked_for(tmp_path, capsys):
    agent.keygen(tmp_path, plain=True)
    with pytest.raises(SystemExit):
        agent.Keys(tmp_path, None)
    assert agent.Keys(tmp_path, None, allow_plain=True).signing is not None


def test_the_systemd_credential_is_the_first_place_the_passphrase_comes_from(tmp_path,
                                                                             monkeypatch):
    (tmp_path / "agent-passphrase").write_text("from-credential" + chr(10))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv(agent.PASSPHRASE_ENV, "from-env")
    assert agent.passphrase() == b"from-credential"


def test_approved_new_keys_take_over_and_the_old_are_set_aside(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(agent.PASSPHRASE_ENV, "pp")
    agent.keygen(tmp_path)
    keys = agent.Keys(tmp_path, b"pp")
    old_public = keys.signing.public_key().public_bytes(*agent.RAW)
    agent._new_pair(tmp_path, ".next", b"pp")
    server = agent.Server("http://test", "m", keys)
    calls = []

    def fake_call(method, path, payload=None, **kw):
        calls.append(keys.signing.public_key().public_bytes(*agent.RAW))
        if len(calls) == 1:
            raise RuntimeError(f"{method} {path}: 401 request signature does not verify")
        return "ok"

    server._call = fake_call
    assert server.call("POST", "/claim", {}) == "ok"
    assert calls[0] == old_public and calls[1] != old_public
    assert not (tmp_path / "sign.next.key").exists()
    assert list(tmp_path.glob("sign.retired-*.key"))


def test_other_refusals_never_switch_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(agent.PASSPHRASE_ENV, "pp")
    agent.keygen(tmp_path)
    keys = agent.Keys(tmp_path, b"pp")
    agent._new_pair(tmp_path, ".next", b"pp")
    server = agent.Server("http://test", "m", keys)

    def refused(method, path, payload=None, **kw):
        raise RuntimeError(f"{method} {path}: 403 not from this machine's address")

    server._call = refused
    with pytest.raises(RuntimeError):
        server.call("POST", "/claim", {})
    assert (tmp_path / "sign.next.key").exists()


# ---- the audit service (1 Dec 2026): whoami, check-model, the read service ----

import threading as _threading  # noqa: E402
import types as _types  # noqa: E402


class Upstream:
    """Stands in for agent.Server: records the signed GETs the read service makes."""

    def __init__(self, status=200, body=b'{"results": []}'):
        self.machine, self.paths, self.status, self.body = "m-1", [], status, body

    def raw(self, method, path, **kw):
        self.paths.append(path)
        return _types.SimpleNamespace(status_code=self.status, content=self.body)


def _read_service(upstream):
    from http.server import ThreadingHTTPServer as _HTTP
    http = _HTTP(("127.0.0.1", 0), agent.make_read_service(upstream))
    _threading.Thread(target=http.serve_forever, daemon=True).start()
    return http, f"http://127.0.0.1:{http.server_address[1]}"


def test_the_read_service_passes_on_the_metrics_feed_and_nothing_else():
    import requests
    upstream = Upstream()
    http, url = _read_service(upstream)
    try:
        ok = requests.get(f"{url}/v1/metrics?since=2026-12-03T10:15:02.118%2B06:00&limit=500")
        assert ok.status_code == 200 and ok.json() == {"results": []}
        assert upstream.paths[-1] == ("/metrics?since=2026-12-03T10%3A15%3A02.118%2B06%3A00"
                                      "&limit=500")
        plain = requests.get(f"{url}/v1/metrics?since=2026-12-03T10:15:02+06:00")
        assert plain.status_code == 200                                    # + sent unencoded
        assert upstream.paths[-1] == "/metrics?since=2026-12-03T10%3A15%3A02%2B06%3A00"
        assert requests.get(f"{url}/v1/metrics?limit=5000").status_code == 400
        assert requests.get(f"{url}/v1/metrics?since=drop%20table").status_code == 400
        seen = len(upstream.paths)
        for nowhere in (f"/v1/recordings/rec_{'c' * 32}/transcript", "/api/v2/pipeline/claim",
                        "/v1/jobs", "/"):
            assert requests.get(url + nowhere).status_code == 404, nowhere
        assert len(upstream.paths) == seen                  # nothing else reached AIMScribe
        assert requests.post(f"{url}/v1/metrics").status_code in (404, 405, 501)
    finally:
        http.shutdown()


def test_an_aimscribe_refusal_is_passed_on_as_it_came():
    import requests
    upstream = Upstream(status=403, body=b'{"detail": "this needs a metrics machine"}')
    http, url = _read_service(upstream)
    try:
        answer = requests.get(f"{url}/v1/metrics")
        assert answer.status_code == 403 and "metrics machine" in answer.json()["detail"]
    finally:
        http.shutdown()


def test_the_server_tells_a_new_machine_its_address():
    said = '{"detail": "unknown machine (this request came from 10.104.0.3)"}'
    assert agent.address_from_refusal(said) == "10.104.0.3"
    assert agent.address_from_refusal("unknown machine") is None


def test_check_model_says_what_the_server_would_refuse():
    assert agent.check_metrics({"scores": {"drug_recall": 0.5}, "details": {"x": 1}}) == []
    assert agent.check_metrics({"scores": {}}) == []
    problems = agent.check_metrics({"scores": {"a": "high", "b": True, "c": float("nan")},
                                    "details": [1], "notes": "x"})
    assert len(problems) == 5, problems
    assert agent.check_metrics({"scores": {f"s{i}": 1 for i in range(201)}})
    assert agent.check_metrics({"scores": {"a": 1}, "details": {"big": "x" * 300_000}})
    assert agent.check_model_info({"model": "dibya-rx-audit", "model_version": "1.4.0"},
                                  "v1.4.0") == []
    assert agent.check_model_info({"model": "dibya-rx-audit", "model_version": "1.3.9"},
                                  "v1.4.0")
    assert agent.check_model_info({"model": "", "model_version": "1"})


def test_check_model_runs_the_sample_through_the_model(tmp_path, capsys):
    api = ModelAPI()
    inputs = tmp_path / "in.json"
    inputs.write_text(json.dumps({"job_id": "cmp_x", "rec": "rec_x", "prescription": None,
                                  "ner": {"entities": []}}), encoding="utf-8")
    try:
        agent.main(["check-model", "--model-url", api.url, "--inputs", str(inputs)])
        assert "OK" in capsys.readouterr().out
        with pytest.raises(SystemExit):
            agent.main(["check-model", "--model-url", api.url, "--inputs", str(inputs),
                        "--expect-version", "v9.9.9"])
        assert "NOT ACCEPTED" in capsys.readouterr().out
    finally:
        api.http.shutdown()


# ---- the locked local copy (2 Dec 2026, the owner's request) ----

KEEP_AS = {"folder": "AMADER_SUSASTHO/DR4290371/2026-11-22/P4326468_DR4290371_VIS-T-40298",
           "name": "P4326468_DR4290371_AMADER_SUSASTHO_VIS-T-40298_134904_135102_20261122.v1"}


def _short(tmp_path):
    """Windows keeps paths under 260 characters; the archive's folder names are long."""
    if os.name != "nt":
        return tmp_path
    return Path(tempfile.mkdtemp(prefix="k"))


def _kept_job(tmp_path, keep_as=KEEP_AS, min_free_gb=0.0):
    tmp_path = _short(tmp_path)
    private, public = pipeline_seal.new_box_key()
    backup, backup_public = pipeline_seal.new_box_key()
    job = {**a_job(), "keep_as": keep_as}
    sealed = b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"]))
    server = FakeServer(sealed)
    work, kept = tmp_path / "work", tmp_path / "kept"
    work.mkdir()
    keeper = agent.Keeper(kept, backup_public.hex(), min_free_gb=min_free_gb)
    agent.Job(server, job, "lab", command(), work, private, keep=keeper).run()
    return server, work, kept, backup, job


def _open(path, key, label):
    with open(path, "rb") as handle:
        size, chunks = pipeline_seal.open_sealed(handle.read, key, label)
        return b"".join(chunks)


def test_a_lab_job_keeps_a_locked_copy_in_the_archive_folders(tmp_path):
    server, work, kept, backup, job = _kept_job(tmp_path)
    assert [c[1].rsplit("/", 1)[-1] for c in server.calls if "/results/" in c[1]] == \
        ["transcript", "ner"]
    assert list(work.iterdir()) == []                      # working files still deleted
    folder = kept.joinpath(*KEEP_AS["folder"].split("/"))
    names = sorted(p.name for p in folder.iterdir())
    base = KEEP_AS["name"]
    assert names == sorted([f"{base}.wav.locked", f"{base}.transcript.json.locked",
                            f"{base}.ner.json.locked"])
    wav = folder / f"{base}.wav.locked"
    assert AUDIO not in wav.read_bytes()                   # locked, not a plain copy
    assert _open(wav, backup, agent.keep_label(job["job_id"], "wav")) == AUDIO
    ner = json.loads(_open(folder / f"{base}.ner.json.locked", backup,
                           agent.keep_label(job["job_id"], "ner.json")))
    assert ner["entities"][0]["type"] == "symptom"
    assert agent.check_kept(kept) == []


def test_the_machine_s_own_key_cannot_open_a_kept_file(tmp_path):
    tmp_path = _short(tmp_path)
    private, public = pipeline_seal.new_box_key()
    backup, backup_public = pipeline_seal.new_box_key()
    job = {**a_job(), "keep_as": KEEP_AS}
    server = FakeServer(b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public,
                                                    job["job_id"])))
    (tmp_path / "work").mkdir()
    keeper = agent.Keeper(tmp_path / "kept", backup_public.hex(), min_free_gb=0)
    agent.Job(server, job, "lab", command(), tmp_path / "work", private, keep=keeper).run()
    wav = next((tmp_path / "kept").rglob("*.wav.locked"))
    with pytest.raises(pipeline_seal.SealError):
        _open(wav, private, agent.keep_label(job["job_id"], "wav"))


def test_unsafe_folder_names_keep_nothing_and_the_job_still_runs(tmp_path):
    for bad in ({"folder": "../../etc", "name": "x.v1"}, {"folder": "A/B", "name": ".."},
                {"folder": "/abs/path", "name": "x/y"}, None):
        root = tmp_path / str(abs(hash(str(bad))))
        root.mkdir()
        server, work, kept, _, _ = _kept_job(root, keep_as=bad)
        assert any(c[1].endswith("/results/ner") for c in server.calls)
        assert [p.name for p in kept.rglob("*") if p.is_file()] == []


def test_below_the_free_space_floor_nothing_is_kept_but_the_job_runs(tmp_path):
    server, work, kept, _, _ = _kept_job(tmp_path, min_free_gb=10 ** 9)
    assert any(c[1].endswith("/results/ner") for c in server.calls)
    assert list(kept.rglob("*.locked")) == []


def test_a_kept_file_is_never_replaced(tmp_path):
    server, work, kept, backup, job = _kept_job(tmp_path)
    wav = next(kept.rglob("*.wav.locked"))
    before = wav.read_bytes()
    keeper = agent.Keeper(kept, pipeline_seal._raw(backup.public_key()).hex(), min_free_gb=0)
    base = keeper.place(KEEP_AS)
    keeper.keep(base, "wav", [b"other"], 5, "0" * 64, job["job_id"])
    assert wav.read_bytes() == before


def test_check_kept_finds_a_missing_or_changed_file(tmp_path):
    _, _, kept, _, _ = _kept_job(tmp_path)
    next(kept.rglob("*.ner.json.locked")).unlink()
    wav = next(kept.rglob("*.wav.locked"))
    wav.write_bytes(wav.read_bytes()[:-1])
    problems = agent.check_kept(kept)
    assert any(p.startswith("missing:") and p.endswith(".ner.json.locked") for p in problems)
    assert any(p.startswith("changed size:") and p.endswith(".wav.locked") for p in problems)


def test_backup_keygen_and_open_kept_with_the_password(tmp_path, monkeypatch, capsys):
    """2 Dec 2026: the backup key stays on the lab machine, locked by the person's password."""
    tmp_path = _short(tmp_path)
    monkeypatch.setattr(agent.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setenv(agent.KEEP_PASSPHRASE_ENV, "a long backup password")
    key_file = tmp_path / "home" / ".aimscribe-backup" / "backup.key"
    agent.backup_keygen(key_file)
    shown = capsys.readouterr().out
    public = shown.split("backup_pubkey:")[1].split()[0]
    stored = key_file.read_bytes()
    assert b'"kdf": "scrypt"' in stored and b"PRIVATE KEY" not in stored
    with pytest.raises(SystemExit):
        agent.backup_keygen(key_file)                      # never overwritten
    keeper = agent.Keeper(tmp_path / "kept", public, min_free_gb=0)
    path = keeper.keep(keeper.place(KEEP_AS), "wav", [AUDIO], len(AUDIO),
                       hashlib.sha256(AUDIO).hexdigest(), "lab_" + "a" * 32)
    agent.open_kept(key_file, tmp_path / "opened", [str(path)])
    opened = tmp_path / "opened" / path.name[:-len(".locked")]
    assert opened.read_bytes() == AUDIO
    monkeypatch.setenv(agent.KEEP_PASSPHRASE_ENV, "the wrong password")
    with pytest.raises(SystemExit):
        agent.open_kept(key_file, tmp_path / "again", [str(path)])


def test_a_changed_backup_key_file_does_not_open(tmp_path, monkeypatch):
    private, _ = pipeline_seal.new_box_key()
    data = agent.seal_backup_key(private, b"a long backup password")
    assert agent.open_backup_key(data, b"a long backup password").public_key().public_bytes(
        *agent.RAW) == private.public_key().public_bytes(*agent.RAW)
    box = json.loads(data)
    box["public"] = "00" * 32
    with pytest.raises(ValueError):
        agent.open_backup_key(json.dumps(box).encode(), b"a long backup password")


def test_backup_keygen_refuses_root(tmp_path, monkeypatch):
    monkeypatch.setattr(agent.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setenv(agent.KEEP_PASSPHRASE_ENV, "a long backup password")
    with pytest.raises(SystemExit):
        agent.backup_keygen(tmp_path / "backup.key")
    assert not (tmp_path / "backup.key").exists()


def test_keep_dir_and_keep_key_go_together_and_only_for_a_lab(tmp_path):
    base = ["run", "--server", "https://x", "--machine", "m", "--keys", str(tmp_path),
            "--command", "true", "--work", str(tmp_path / "w")]
    with pytest.raises(SystemExit):
        agent.main(base + ["--role", "lab", "--keep-dir", str(tmp_path / "k")])


NAMED_MODEL = Path(tempfile.gettempdir()) / "aimscribe_named_model.py"
NAMED_MODEL.write_text("""
import json, os, sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
seen = {"wav": os.path.basename(args["--audio"]), "env": os.environ.get("AIMS_ARCHIVE_NAME")}
json.dump({"language": "bn", "text": json.dumps(seen)}, open(args["--out"] + "/transcript.json", "w"))
json.dump({"entities": []}, open(args["--out"] + "/ner.json", "w"))
json.dump({"model": "fake", "model_version": "1"}, open(args["--out"] + "/model.json", "w"))
""", encoding="utf-8")


def test_the_lab_model_sees_only_the_archive_name(tmp_path):
    """12 Dec 2026, the owner: patient_doctor_hospital_visit_start_end_date is the
    only name a recording has; the model never sees a job or recording ID."""
    private, public = pipeline_seal.new_box_key()
    job = {**a_job(), "keep_as": {"folder": DELIVERY["keep_as"]["folder"], "name": STEM + ".v1"}}
    sealed = b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"]))
    server = FakeServer(sealed)
    agent.Job(server, job, "lab", f'"{sys.executable}" "{NAMED_MODEL}"', tmp_path, private).run()
    posted = [b for m, p, b, h in server.calls if p.endswith("/results/transcript")]
    assert posted, [c[1] for c in server.calls]
    seen = json.loads(posted[0]["data"]["text"])
    assert seen == {"wav": STEM + ".wav", "env": STEM}
    assert agent.archive_name({"job_id": "lab_x"}) == "lab_x"          # no name sent: the ID, never empty


def test_delivered_transcript_and_ner_carry_the_archive_name(tmp_path):
    inbox, work = Path(tempfile.mkdtemp(prefix="in")), tmp_path / "work"
    work.mkdir()
    agent.Job(FakeServer(inputs=DELIVERY), a_job(job_id="cmp_" + "f" * 32), "metrics",
              agent.Deliverer(inbox), work, None).run()
    folder = inbox / DELIVERY["keep_as"]["folder"]
    for suffix in (".v1.transcript.json", ".v1.ner.json"):
        body = json.loads((folder / (STEM + suffix)).read_text(encoding="utf-8"))
        assert body["file_stem"] == STEM



@pytest.mark.parametrize("change, reason", [
    ({"ner": {"entities": []}}, "empty NER (0 entities)"),
    ({"transcript": {"language": "bn", "text": "  "}}, "empty transcript"),
    ({"original": {"visit": {}, "prescription": None}}, "no prescription with medicines or diagnoses in CMED"),
    ({"original": {"visit": {}, "prescription": {"items": [], "diagnoses": []}}},
     "no prescription with medicines or diagnoses in CMED"),
])
def test_incomplete_consultations_are_withheld_not_delivered(tmp_path, change, reason):
    """13 Dec 2026, the owner: the audit gets only consultations whose prescription,
    transcript and NER all have content; the rest is withheld with its reason."""
    full = {**DELIVERY, "original": {"visit": {}, "prescription": {"items": [{"drug": "Napa"}]}}}
    inbox, work = Path(tempfile.mkdtemp(prefix="in")), tmp_path / "work"
    work.mkdir()
    server = FakeServer(inputs={**full, **change})
    agent.Job(server, a_job(job_id="cmp_" + "9" * 32), "metrics", agent.Deliverer(inbox), work, None).run()
    assert not [p for p in inbox.rglob("*") if p.is_file()]
    receipt = [c for c in server.calls if c[1].endswith("/results/metrics")][0][2]
    assert receipt["data"]["details"] == {"withheld": reason}


def test_a_complete_consultation_is_still_delivered(tmp_path):
    full = {**DELIVERY, "original": {"visit": {}, "prescription": {"diagnoses": ["Fever"]}}}
    inbox, work = Path(tempfile.mkdtemp(prefix="in")), tmp_path / "work"
    work.mkdir()
    agent.Job(FakeServer(inputs=full), a_job(job_id="cmp_" + "8" * 32), "metrics",
              agent.Deliverer(inbox), work, None).run()
    assert len([p for p in inbox.rglob("*") if p.is_file()]) == 3


# --- 2 Jan 2027: a model that hangs never stops the lab ---

def _hanging_job(tmp_path, script):
    private, public = pipeline_seal.new_box_key()
    job = a_job()
    server = FakeServer(b"".join(pipeline_seal.seal([AUDIO], len(AUDIO), public, job["job_id"])))
    model = tmp_path / "hang.py"
    model.write_text(script, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    return server, agent.Job(server, job, "lab", f'"{sys.executable}" "{model}"', work, private), work


def test_a_stuck_model_is_stopped_with_all_it_started_and_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "time_limit", lambda wav: 3)
    beat = tmp_path / "beat"
    child = f"import time\nwhile True:\n    open(r'{beat}', 'w').write(str(time.time()))\n    time.sleep(0.1)"
    server, job, work = _hanging_job(tmp_path, (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "print('waiting for the NER model', file=sys.stderr, flush=True)\n"
        "time.sleep(600)\n"))
    started = time.monotonic()
    job.run()
    assert time.monotonic() - started < 30
    method, path, payload, _ = server.calls[-1]
    assert path.endswith("/fail") and payload["reason"].startswith("model stuck")
    assert "waiting for the NER model" in payload["reason"]
    assert not any("/results/" in c[1] for c in server.calls) and list(work.iterdir()) == []
    time.sleep(0.5)
    last = beat.read_text()
    time.sleep(0.6)
    assert beat.read_text() == last                       # what it started is stopped too


def test_a_model_that_asks_a_question_does_not_wait_for_ever(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "time_limit", lambda wav: 20)
    server, job, _ = _hanging_job(tmp_path, "input('Approve? ')\n")
    job.run()
    assert server.calls[-1][1].endswith("/fail")
    assert "command exited 1" in server.calls[-1][2]["reason"]


def test_the_model_is_stopped_when_the_server_took_the_job_back(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "LEASE_EVERY", 0.5)
    server, job, _ = _hanging_job(tmp_path, "import time\ntime.sleep(600)\n")
    answer = server.call

    def call(method, path, payload=None, **kw):
        if path.endswith("/lease"):
            raise RuntimeError(f"{method} {path}: 409 this machine does not hold the job")
        return answer(method, path, payload, **kw)
    server.call = call
    started = time.monotonic()
    job.run()
    assert time.monotonic() - started < 20
    assert "back to the queue" in server.calls[-1][2]["reason"]


def test_the_time_limit_grows_with_the_recording(tmp_path):
    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(b"\0\0" * 8000 * 60)
    assert agent.time_limit(wav) == 900 + 2 * 60
    (tmp_path / "b.wav").write_bytes(b"not a wav")
    assert agent.time_limit(tmp_path / "b.wav") == 900 + 2 * 1800
