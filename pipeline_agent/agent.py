"""
AIMScribe pipeline agent (053, 27 Nov 2026).

Runs on the lab's GPU machine (role "lab": Bengali transcript, then NER) or
on the quality service (role "metrics": compare NER with CMED's prescription).
It holds the machine's two private keys and does everything security needs,
so the model side is one plain command that reads files and writes files:

    lab       {command} --audio <in.wav> --out <dir>
              writes <dir>/transcript.json, <dir>/ner.json and <dir>/model.json
    metrics   {command} --inputs <in.json> --out <dir>
              writes <dir>/metrics.json and <dir>/model.json

    model.json  {"model": "...", "model_version": "...", "weights_sha256": "<64 hex>"}

    The recording's only name (12 Dec 2026, the owner): its archive name,
    patient_doctor_hospital_visit_start_end_date. The WAV is <that name>.wav, the
    command also gets it in AIMS_ARCHIVE_NAME (and its folder in AIMS_ARCHIVE_FOLDER),
    and a model service receives the upload under that file name. Name results
    by it, never by a job or recording ID.

Or, for a model that already runs as an HTTP service on this machine
(--model-url instead of --command; loopback only, so audio never leaves it):

    lab       POST <url>/v1/transcribe   multipart field "audio" (the WAV)  -> transcript JSON
              POST <url>/v1/ner          {"language", "text", "segments"}   -> NER JSON
    metrics   POST <url>/v1/compare      the inputs JSON                    -> metrics JSON
    both      GET  <url>/v1/model                                           -> model.json
    (the paths can be changed with --transcribe-path, --ner-path, --compare-path,
    --model-path; a bearer token for the service, if it wants one, is read from
    the environment variable named by --model-token-env)

What it does for every job:
  * claims jobs with requests signed by this machine's Ed25519 key;
  * lab: downloads the audio sealed to this machine's X25519 key, opens it,
    checks its SHA-256 against the job's ticket, and runs the command;
  * keeps the job's lease while the command runs;
  * posts each result with the ticket and the audio hash it computed;
  * deletes the audio and every working file when the job ends, whatever
    happens; reports a failure so the server retries it later;
  * with --keep-dir and --keep-key (2 Dec 2026, the owner's request), first
    keeps a copy of the recording, then of its transcript and NER, in the
    archive's own folders (<clinic>/<doctor>/<date>/<visit>/<file name>), each
    file locked to a backup key whose private half is NOT on this machine.
    This machine can write those files but never read them back.

    python agent.py keygen --keys /etc/aimscribe-agent      (asks for a passphrase)
    python agent.py whoami --server ...           (the address to enrol the machine with)
    python agent.py check-model --model-url http://127.0.0.1:8000 --inputs sample_inputs.json
    python agent.py serve --server ... --machine <id> --keys ... --listen 172.31.20.1:7070
                                  (the audit dashboard's metrics feed: it holds no key)
    python agent.py rotate --server ... --machine <id> --keys /etc/aimscribe-agent
    python agent.py run --server https://aimscribe.iriic.uiu.ac.bd:9443 \\
        --machine <id from enrolment> --keys /etc/aimscribe-agent --role lab \\
        --command "python /opt/rahat/run.py" --parallel 2 \\
        [--keep-dir /srv/aimscribe-kept --keep-key <backup_pubkey>]

    The locked local copy (optional):
    python agent.py backup-keygen          (as yourself, not root; asks a password)
    python agent.py check-kept --keep-dir /srv/aimscribe-kept   (is every kept file there?)
    python agent.py open-kept --out <dir> <file.locked>...      (asks the password)

The private keys are stored encrypted with a passphrase. The passphrase
comes from the systemd credential "agent-passphrase" (LoadCredentialEncrypted,
bound to this machine's TPM), or AIMS_AGENT_PASSPHRASE, or is asked for at the
terminal; a copied key file alone is useless.

Changing keys: `rotate` makes new keys, proves to the server it holds them and
waits; the current keys keep working until an administrator approves. The
first request refused after approval switches the agent to the new keys,
and the old ones are kept aside, renamed, until you delete them.

Needs Python 3.9+, `cryptography` and `requests`.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import urlsplit
import ipaddress

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_seal  # noqa: E402

SIGNATURE_DOMAIN = b"AIMS-PIPELINE-SIG-V1\n"
ROTATE_DOMAIN = b"AIMS-PIPELINE-ROTATE-V1\n"
PASSPHRASE_ENV = "AIMS_AGENT_PASSPHRASE"
CREDENTIAL = "agent-passphrase"
PREFIX = "/api/v2/pipeline"
LEASE_EVERY = 600                     # seconds; the server's lease is 30 minutes
COMMAND_TIMEOUT = 3 * 3600             # the metrics model; a lab model has time_limit()
LIMIT_SECONDS, LIMIT_TIMES = 900, 2    # 15 minutes, plus twice the recording's length
log = logging.getLogger("aimscribe-agent")


# ---------------------------------------------------------------- keys

RAW = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def passphrase(*, ask: bool = False, twice: bool = False) -> Optional[bytes]:
    """The keys' passphrase: systemd credential, then environment, then the terminal."""
    folder = os.getenv("CREDENTIALS_DIRECTORY")
    if folder and (Path(folder) / CREDENTIAL).is_file():
        return (Path(folder) / CREDENTIAL).read_bytes().strip() or None
    if os.getenv(PASSPHRASE_ENV):
        return os.environ[PASSPHRASE_ENV].encode("utf-8")
    if ask and sys.stdin.isatty():
        first = getpass.getpass("Passphrase for this machine's keys: ")
        if twice and getpass.getpass("Again: ") != first:
            sys.exit("The two passphrases differ.")
        return first.encode("utf-8") or None
    return None


def _write_key(path: Path, key, secret: Optional[bytes]) -> None:
    encryption = (serialization.BestAvailableEncryption(secret) if secret
                  else serialization.NoEncryption())
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                      serialization.PrivateFormat.PKCS8, encryption))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _new_pair(folder: Path, suffix: str, secret: Optional[bytes]):
    signing, receiving = Ed25519PrivateKey.generate(), X25519PrivateKey.generate()
    _write_key(folder / f"sign{suffix}.key", signing, secret)
    _write_key(folder / f"box{suffix}.key", receiving, secret)
    return signing, receiving


def keygen(folder: Path, *, plain: bool = False) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "sign.key").exists() or (folder / "box.key").exists():
        sys.exit(f"Keys already exist in {folder}; refusing to overwrite them.")
    secret = None if plain else passphrase(ask=True, twice=True)
    if not plain and not secret:
        sys.exit("A passphrase is needed: the keys are stored encrypted. Set it with "
                 f"{PASSPHRASE_ENV} or type it when asked.")
    signing, receiving = _new_pair(folder, "", secret)
    print("Give these two public keys to the AIMScribe administrator for enrolment.")
    print("The private keys stay in", folder, "and never leave this machine.")
    print("sign_pubkey:", signing.public_key().public_bytes(*RAW).hex())
    print("box_pubkey: ", receiving.public_key().public_bytes(*RAW).hex())


def _load(path: Path, secret: Optional[bytes] = None, allow_plain: bool = False):
    data = path.read_bytes()
    if b"ENCRYPTED" not in data:
        if not allow_plain:
            sys.exit(f"{path} is not encrypted. Make keys with `keygen` (they are encrypted "
                     f"with a passphrase), or pass --allow-plain-keys for a test.")
        return serialization.load_pem_private_key(data, password=None)
    if not secret:
        sys.exit(f"{path} is encrypted: give the passphrase (systemd credential "
                 f"'{CREDENTIAL}' or {PASSPHRASE_ENV}).")
    try:
        return serialization.load_pem_private_key(data, password=secret)
    except (ValueError, TypeError):
        sys.exit(f"The passphrase does not open {path}.")


class Keys:
    """This machine's keys, and the next ones while a change waits for approval."""

    def __init__(self, folder: Path, secret: Optional[bytes], allow_plain: bool = False,
                 role: str = "lab") -> None:
        self.folder, self.secret, self.allow_plain, self.role = folder, secret, allow_plain, role
        self.lock = threading.Lock()
        self._read()

    def _read(self) -> None:
        self.signing = _load(self.folder / "sign.key", self.secret, self.allow_plain)
        box = self.folder / "box.key"
        self.box = _load(box, self.secret, self.allow_plain) if box.exists() else None

    def has_next(self) -> bool:
        return (self.folder / "sign.next.key").exists()

    def promote(self) -> bool:
        """The administrator approved: the next keys become the keys, the old are set aside."""
        with self.lock:
            if not self.has_next():
                return False
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for name in ("sign", "box"):
                current, nxt = self.folder / f"{name}.key", self.folder / f"{name}.next.key"
                if nxt.exists():
                    if current.exists():
                        os.replace(current, self.folder / f"{name}.retired-{stamp}.key")
                    os.replace(nxt, current)
            self._read()
            log.warning("Switched to the new keys (the administrator approved the change); "
                        "the old ones are kept as *.retired-%s.key: delete them", stamp)
            return True


# ---------------------------------------------------------------- the server

class Server:
    def __init__(self, base: str, machine: str, signing, verify_tls: bool = True) -> None:
        self.base = base.rstrip("/")
        self.machine = machine
        # An Ed25519 key, or a Keys holder that can switch to approved new keys.
        self.keys = signing if isinstance(signing, Keys) else None
        self.signing = signing.signing if isinstance(signing, Keys) else signing
        self.http = requests.Session()
        self.verify = verify_tls

    def _headers(self, method: str, url: str, body: bytes) -> Dict[str, str]:
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        stamp, nonce = str(int(time.time())), secrets.token_urlsafe(24)
        message = b"".join([SIGNATURE_DOMAIN, method.upper().encode(), b"\n", path.encode(),
                            b"\n", stamp.encode(), b"\n", nonce.encode(), b"\n",
                            hashlib.sha256(body).hexdigest().encode()])
        key = self.keys.signing if self.keys is not None else self.signing
        signature = base64.urlsafe_b64encode(key.sign(message)).rstrip(b"=").decode()
        return {"X-Pipeline-Machine": self.machine, "X-Pipeline-Timestamp": stamp,
                "X-Pipeline-Nonce": nonce, "X-Pipeline-Signature": signature}

    def _call(self, method: str, path: str, payload: Any = None, *, stream: bool = False,
             headers: Optional[Dict[str, str]] = None, timeout: float = 60):
        url = f"{self.base}{PREFIX}{path}"
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False,
                                                       separators=(",", ":")).encode("utf-8")
        all_headers = {**self._headers(method, url, body), **(headers or {})}
        if payload is not None:
            all_headers["Content-Type"] = "application/json"
        response = self.http.request(method, url, data=body or None, headers=all_headers,
                                     stream=stream, timeout=timeout, verify=self.verify)
        if response.status_code >= 400:
            detail = response.text[:300]
            response.close()
            raise RuntimeError(f"{method} {path}: {response.status_code} {detail}")
        return response


def time_limit(wav: Path) -> float:
    """
    How long a lab model may take for this recording (2 Jan 2027). A model that hangs
    never ends by itself, and one hung recording stopped the whole lab for a day; the
    usual time is 2 minutes and the longest seen 11.
    """
    try:
        with wave.open(str(wav), "rb") as audio:
            seconds = audio.getnframes() / float(audio.getframerate() or 1)
    except (wave.Error, EOFError, OSError):
        seconds = 1800.0                         # not readable here: a long recording's time
    return min(LIMIT_SECONDS + LIMIT_TIMES * seconds, COMMAND_TIMEOUT)


def _stop_all(process: subprocess.Popen) -> None:
    """Stop the command and everything it started (a model server it left behind too)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, timeout=30)
        else:
            os.killpg(process.pid, signal.SIGKILL)       # its own group: see Popen below
    except (OSError, subprocess.SubprocessError):
        pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=30)


def _last_words(path: Path, size: int = 300) -> str:
    try:
        return path.read_bytes()[-4 * size:].decode("utf-8", "replace").strip()[-size:]
    except OSError:
        return ""


def _split(command: str):
    """The command line as arguments; on Windows, quoted paths lose their quotes."""
    if os.name != "nt":
        return shlex.split(command)
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] == '"' else t
            for t in shlex.split(command, posix=False)]




def _call_with_rotation(self, method: str, path: str, payload: Any = None, **kw):
    try:
        return self._call(method, path, payload, **kw)
    except RuntimeError as exc:
        if (self.keys is not None and " 401 " in f" {exc} " and "does not verify" in str(exc)
                and self.keys.promote()):
            return self._call(method, path, payload, **kw)
        raise


Server.call = _call_with_rotation


def _raw(self, method: str, path: str, *, timeout: float = 60) -> requests.Response:
    """A signed GET passed on as it came (status and body), for the read service.
    A key change approved meanwhile (the `run` agent promotes it) is picked up."""
    url = f"{self.base}{PREFIX}{path}"
    response = self.http.request(method, url, headers=self._headers(method, url, b""),
                                 timeout=timeout, verify=self.verify)
    if (response.status_code == 401 and "does not verify" in response.text
            and self.keys is not None):
        if not self.keys.promote():
            with self.keys.lock:
                self.keys._read()             # another process switched the files
        response = self.http.request(method, url, headers=self._headers(method, url, b""),
                                     timeout=timeout, verify=self.verify)
    return response


Server.raw = _raw


def rotation_message(machine: str, sign_hex: str, box_hex: str) -> bytes:
    """What the new signing key signs (the server checks the same bytes)."""
    return ROTATE_DOMAIN + f"{machine}\n{sign_hex}\n{box_hex}".encode("ascii")


def rotate(args: argparse.Namespace) -> None:
    """New keys: proven to the server, used once an administrator approves."""
    folder = Path(args.keys)
    secret = passphrase(ask=True)
    keys = Keys(folder, secret, allow_plain=args.allow_plain_keys)
    if keys.has_next() and not args.again:
        sys.exit("A key change is already waiting for approval (sign.next.key exists). "
                 "Use --again to ask with fresh keys.")
    signing, receiving = _new_pair(folder, ".next", secret)
    sign_hex = signing.public_key().public_bytes(*RAW).hex()
    box_hex = receiving.public_key().public_bytes(*RAW).hex() if keys.box is not None else ""
    proof = base64.urlsafe_b64encode(signing.sign(
        rotation_message(args.machine, sign_hex, box_hex))).rstrip(b"=").decode()
    server = Server(args.server, args.machine, keys, verify_tls=not args.insecure)
    body = {"sign_pubkey": sign_hex, "proof": proof}
    if box_hex:
        body["box_pubkey"] = box_hex
    server._call("POST", "/rotate", body)
    print("New keys made and sent. They are used from the moment the AIMScribe "
          "administrator approves the change; until then the current keys keep working.")


# ---------------------------------------------------------------- one job

class ModelService:
    """A model already running as an HTTP service on this machine (loopback only)."""

    def __init__(self, url: str, *, transcribe_path: str = "/v1/transcribe",
                 ner_path: str = "/v1/ner", compare_path: str = "/v1/compare",
                 model_path: str = "/v1/model", token: Optional[str] = None,
                 allow_remote: bool = False) -> None:
        host = urlsplit(url).hostname or ""
        if not allow_remote and not _loopback(host):
            raise SystemExit(f"--model-url must be on this machine (127.0.0.1, localhost, ::1), "
                             f"not {host!r}: the audio must not leave it")
        self.url = url.rstrip("/")
        self.paths = {"transcribe": transcribe_path, "ner": ner_path,
                      "compare": compare_path, "model": model_path}
        self.http = requests.Session()
        self.http.trust_env = False                      # never through a proxy
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    def _answer(self, response: requests.Response, what: str) -> Dict[str, Any]:
        if response.status_code >= 400:
            raise RuntimeError(f"the model service refused {what}: "
                               f"{response.status_code} {response.text[:300]}")
        try:
            return response.json()
        except ValueError:
            raise RuntimeError(f"the model service's {what} answer is not JSON") from None

    def model(self) -> Dict[str, Any]:
        return self._answer(self.http.get(self.url + self.paths["model"], headers=self.headers,
                                          timeout=30), "model")

    def transcribe(self, wav: Path, timeout: float = COMMAND_TIMEOUT) -> Dict[str, Any]:
        with open(wav, "rb") as handle:
            return self._answer(self.http.post(
                self.url + self.paths["transcribe"], headers=self.headers,
                files={"audio": (wav.name, handle, "audio/wav")},   # the archive name
                data={"language": "bn"}, timeout=timeout), "transcribe")

    def ner(self, transcript: Dict[str, Any],
            timeout: float = COMMAND_TIMEOUT) -> Dict[str, Any]:
        return self._answer(self.http.post(
            self.url + self.paths["ner"], headers=self.headers, timeout=timeout,
            json={"language": transcript.get("language", "bn"), "text": transcript.get("text", ""),
                  "segments": transcript.get("segments", [])}), "ner")

    def compare(self, inputs: Dict[str, Any]) -> Dict[str, Any]:
        return self._answer(self.http.post(
            self.url + self.paths["compare"], headers=self.headers, json=inputs,
            timeout=COMMAND_TIMEOUT), "compare")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def archive_name(job: Dict[str, Any]) -> str:
    """
    The recording's own archive name, patient_doctor_hospital_visit_start_end_date
    (12 Dec 2026, the owner: the only name a recording may have in every system).
    From the job's keep_as; the job ID only if the server sent none.
    """
    name = str(((job or {}).get("keep_as") or {}).get("name") or "")
    stem = re.sub(r"\.v\d+$", "", name)
    return stem if stem and _SAFE_PART.match(stem) else str((job or {}).get("job_id") or "recording")


class Job:
    def __init__(self, server: Server, job: Dict[str, Any], role: str, command,
                 work: Path, box: Optional[X25519PrivateKey],
                 keep: Optional["Keeper"] = None) -> None:
        # `command`: a command line (str), or a ModelService for --model-url.
        self.server, self.job, self.role, self.command, self.box = server, job, role, command, box
        self.keep = keep if role == "lab" else None
        self.keep_base = self.keep.place(job.get("keep_as")) if self.keep else None
        self.id, self.ticket = job["job_id"], job["ticket"]
        self.name = archive_name(job)
        self.dir = Path(tempfile.mkdtemp(prefix=f"{self.id}_", dir=work))
        self.done = threading.Event()
        self.lost = threading.Event()          # the server gave the job back to the queue

    def _keep_lease(self) -> None:
        while not self.done.wait(LEASE_EVERY):
            try:
                self.server.call("POST", f"/jobs/{self.id}/lease", {"ticket": self.ticket})
            except Exception as exc:
                log.warning("Lease of %s not extended: %s", self.id, exc)
                if "/lease: 409 " in str(exc):
                    self.lost.set()            # its result would be refused: stop the model

    def run(self) -> None:
        threading.Thread(target=self._keep_lease, daemon=True).start()
        try:
            if self.role == "lab":
                self._lab()
            else:
                self._metrics()
            log.info("Job %s done", self.id)
        except Exception as exc:
            log.error("Job %s failed: %s", self.id, exc)
            try:
                self.server.call("POST", f"/jobs/{self.id}/fail",
                                 {"ticket": self.ticket, "reason": str(exc)[:480]})
            except Exception as report:
                log.error("Could not report the failure of %s: %s", self.id, report)
        finally:
            self.done.set()
            shutil.rmtree(self.dir, ignore_errors=True)     # no audio is ever kept

    def _run_command(self, *args: str, limit: float = COMMAND_TIMEOUT) -> Dict[str, Any]:
        out = self.dir / "out"
        out.mkdir()
        argv = _split(self.command) + list(args) + ["--out", str(out)]
        env = {**os.environ, "AIMS_ARCHIVE_NAME": self.name,
               "AIMS_ARCHIVE_FOLDER": str((self.job.get("keep_as") or {}).get("folder") or "")}
        # Into files, not pipes: a pipe stays open while anything the model started lives.
        # No keyboard: a command that asks a question gets "end of input", not a wait for ever.
        said, started = self.dir / "stderr.txt", time.monotonic()
        with open(said, "wb") as errors:
            process = subprocess.Popen(argv, cwd=self.dir, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=errors,
                                       start_new_session=os.name != "nt")
            while True:
                try:
                    process.wait(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self.lost.is_set():
                    _stop_all(process)
                    raise RuntimeError("stopped: the server gave this job back to the queue")
                if time.monotonic() - started > limit:
                    _stop_all(process)
                    raise RuntimeError(f"model stuck: stopped after {limit / 60:.0f} minutes "
                                       f"without finishing. Last words: "
                                       f"{_last_words(said) or '(none)'}")
        if process.returncode != 0:
            raise RuntimeError(f"command exited {process.returncode}: {_last_words(said)}")
        model = json.loads((out / "model.json").read_text(encoding="utf-8"))
        return {"out": out, "model": model}

    def _post(self, kind: str, data: Dict[str, Any], model: Dict[str, Any],
              audio_sha256: Optional[str] = None) -> None:
        payload = {"ticket": self.ticket, "model": model["model"],
                   "model_version": model["model_version"], "data": data}
        if model.get("weights_sha256"):
            payload["weights_sha256"] = model["weights_sha256"]
        if audio_sha256:
            payload["audio_sha256"] = audio_sha256
        self.server.call("POST", f"/jobs/{self.id}/results/{kind}", payload)

    def _lab(self) -> None:
        wav = self.dir / f"{self.name}.wav"          # the archive name, never a job ID
        response = self.server.call("GET", f"/jobs/{self.id}/audio", stream=True,
                                    headers={"X-Pipeline-Ticket": self.ticket}, timeout=600)
        digest = hashlib.sha256()
        try:
            box = self.box or (self.server.keys.box if getattr(self.server, "keys", None)
                               else None)
            size, chunks = pipeline_seal.open_sealed(response.raw.read, box, self.id)
            with open(wav, "wb") as handle:
                for chunk in chunks:
                    digest.update(chunk)
                    handle.write(chunk)
        finally:
            response.close()
        if digest.hexdigest() != self.job["audio_sha256"]:
            raise RuntimeError("the audio is not the archived recording (hash mismatch)")
        self._keep("wav", path=wav, sha256=digest.hexdigest())   # before anything can fail
        limit = time_limit(wav)
        if isinstance(self.command, ModelService):
            service = self.command
            model = service.model()
            transcript = service.transcribe(wav, timeout=limit)
            wav.unlink()
            self._post("transcript", transcript, model, audio_sha256=digest.hexdigest())
            self._keep("transcript.json", data=transcript)
            ner = service.ner(transcript, timeout=limit)
            self._post("ner", ner, model, audio_sha256=digest.hexdigest())
            self._keep("ner.json", data=ner)
            return
        ran = self._run_command("--audio", str(wav), limit=limit)
        wav.unlink()                                       # not needed past this point
        for kind in ("transcript", "ner"):
            data = json.loads((ran["out"] / f"{kind}.json").read_text(encoding="utf-8"))
            self._post(kind, data, ran["model"], audio_sha256=digest.hexdigest())
            self._keep(f"{kind}.json", data=data)

    def _keep(self, kind: str, *, path: Optional[Path] = None, data: Any = None,
              sha256: Optional[str] = None) -> None:
        """The locked local copy of one file. Never fails the job: it is a backup."""
        if self.keep is None or self.keep_base is None:
            return
        try:
            if not self.keep.room():
                return
            if path is not None:
                size = path.stat().st_size

                def body():
                    with open(path, "rb") as handle:
                        for block in iter(lambda: handle.read(1 << 20), b""):
                            yield block
                chunks, digest = body(), sha256
            else:
                raw = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
                size, chunks, digest = len(raw), [raw], hashlib.sha256(raw).hexdigest()
            self.keep.keep(self.keep_base, kind, chunks, size, digest, self.id)
        except Exception as exc:
            log.error("Job %s: the local copy (%s) was not kept: %s", self.id, kind, exc)

    def _metrics(self) -> None:
        inputs = self.server.call("GET", f"/jobs/{self.id}/inputs",
                                  headers={"X-Pipeline-Ticket": self.ticket}).json()
        if isinstance(self.command, Deliverer):
            withheld = self.command.incomplete(inputs)
            if withheld:
                # 13 Dec 2026, the owner: the audit gets a consultation only when the
                # prescription, the transcript and the NER all have content
                log.info("Withheld %s: %s", archive_name({"keep_as": inputs.get("keep_as"),
                                                          "job_id": self.id}), withheld)
                self._post("metrics", {"scores": {}, "details": {"withheld": withheld}},
                           {"model": "aimscribe-delivery", "model_version": "2"})
                return
            files = self.command.deliver(inputs)
            # the receipt: the job is done once the three files are in the folder
            self._post("metrics", {"scores": {}, "details": {"delivered": files}},
                       {"model": "aimscribe-delivery", "model_version": "2"})
            return
        if isinstance(self.command, ModelService):
            service = self.command
            self._post("metrics", service.compare(inputs), service.model())
            return
        path = self.dir / "inputs.json"
        path.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
        ran = self._run_command("--inputs", str(path))
        data = json.loads((ran["out"] / "metrics.json").read_text(encoding="utf-8"))
        self._post("metrics", data, ran["model"])


# ---------------------------------------------------------------- delivery to a folder

class Deliverer:
    """
    4 Dec 2026, the owner's decision for the audit system: for every
    consultation, three JSON files in a folder of the partner's own, under the
    archive's folders and names, and nothing else (never audio):

        <hospital>/<doctor>/<date>/<patient>_<doctor>_<visit>/
            <stem>.json                  the original clinical JSON, unchanged
            <stem>.v<run>.transcript.json
            <stem>.v<run>.ner.json       written last: the three are complete

    Each file appears whole (written beside, then renamed). New folders take
    the inbox's group (set-group-ID), so the partner can read, move and
    delete them.
    """

    def __init__(self, folder: Path) -> None:
        self.root = folder.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def place(self, keep_as: Any) -> Tuple[Path, str, str]:
        if not isinstance(keep_as, dict):
            raise RuntimeError("the server sent no archive name for this job")
        parts = [p for p in str(keep_as.get("folder") or "").split("/") if p]
        name = str(keep_as.get("name") or "")
        stem, dot_v, run = name.rpartition(".v")
        if not parts or not dot_v or not run.isdigit() or not all(
                _SAFE_PART.match(p) for p in parts + [name]):
            raise RuntimeError(f"unusable archive name {keep_as!r}")
        base = self.root
        for part in parts:
            base = base / part
            if not base.is_dir():
                # No chmod: a new folder inherits the inbox's group and its
                # set-group-ID bit by itself, and a chmod by a user outside that
                # group would clear the bit (4 Dec: the partner lost access).
                base.mkdir(mode=0o770)
        return base, stem, name

    @staticmethod
    def _write(path: Path, body: Any) -> None:
        part = path.with_name("." + path.name + ".part")
        part.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(part, 0o660)
        os.replace(part, path)

    @staticmethod
    def incomplete(inputs: Dict[str, Any]) -> Optional[str]:
        """
        Why a consultation is NOT delivered, or None (13 Dec 2026, the owner: only
        consultations with a prescription, a transcript and NER that all have
        content). Missing parts are "not ready yet" (deliver() raises, the job is
        tried again); parts that arrived empty are final, so they are withheld.
        """
        if not all(inputs.get(k) for k in ("original", "transcript", "ner")):
            return None                                     # not ready: deliver() raises
        prescription = inputs["original"].get("prescription") or {}
        if not (prescription.get("items") or prescription.get("diagnoses")):
            return "no prescription with medicines or diagnoses in CMED"
        if not str(inputs["transcript"].get("text") or "").strip():
            return "empty transcript"
        if not inputs["ner"].get("entities"):
            return "empty NER (0 entities)"
        return None

    def deliver(self, inputs: Dict[str, Any]) -> list:
        missing = [k for k in ("original", "transcript", "ner") if not inputs.get(k)]
        if missing:
            raise RuntimeError(f"not ready yet: no {', '.join(missing)}")
        base, stem, name = self.place(inputs.get("keep_as"))
        def named(body: Any) -> Any:          # the archive name inside every file too
            return {"file_stem": stem, **body} if isinstance(body, dict) else body
        files = [(f"{stem}.json", inputs["original"]),
                 (f"{name}.transcript.json", named(inputs["transcript"])),
                 (f"{name}.ner.json", named(inputs["ner"]))]
        for file_name, body in files:
            self._write(base / file_name, body)
        log.info("Delivered %s", name)
        return [file_name for file_name, _ in files]


# ---------------------------------------------------------------- the locked local copy

KEEP_SUFFIX = ".locked"
KEEP_PASSPHRASE_ENV = "AIMS_KEEP_PASSPHRASE"
KEEP_LIST = "kept.csv"
_SAFE_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")


class Keeper:
    """
    2 Dec 2026, the owner's request: besides deleting its working files, the
    agent keeps a copy of every recording and of its results here, in the
    archive's own folders:

        <keep-dir>/<clinic>/<doctor>/<date>/<visit>/<file name>.v1.wav.locked
                                                   <file name>.v1.transcript.json.locked
                                                   <file name>.v1.ner.json.locked
        <keep-dir>/kept.csv     what should be there (checked by `check-kept`)

    Each file is sealed to a backup key made by `backup-keygen`. The agent
    holds only its public half: it can write the files, never read them. The
    private half sits in the lab person's own home folder, locked with a
    password only they know (scrypt + AES-256-GCM): a copy of that file is
    useless without the password, to this machine's administrator too. A file
    is never replaced once kept.
    """

    def __init__(self, folder: Path, public_hex: str, min_free_gb: float = 50.0) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", (public_hex or "").strip().lower()):
            raise SystemExit("--keep-key must be the 64-character backup_pubkey that "
                             "`backup-keygen` printed")
        self.root = Path(folder).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        self.public = bytes.fromhex(public_hex.strip().lower())
        self.min_free = int(min_free_gb * 1e9)
        self.lock = threading.Lock()
        self.full = False

    def state(self) -> str:
        return "full" if self.full else "ok"

    def room(self) -> bool:
        """Enough free space to keep another file (the floor is --keep-min-free-gb)."""
        free = shutil.disk_usage(self.root).free
        was, self.full = self.full, free < self.min_free
        if self.full and not was:
            log.warning("The keep folder %s has %.1f GB free, below the floor of %.0f GB: "
                        "no local copy is kept until space is freed (jobs still run; the "
                        "AIMScribe owner is told)", self.root, free / 1e9, self.min_free / 1e9)
        elif was and not self.full:
            log.info("The keep folder has room again: local copies are kept")
        return not self.full

    def place(self, keep_as: Any) -> Optional[Path]:
        """The job's file name under the keep folder, or None if the server sent none."""
        if not isinstance(keep_as, dict):
            log.warning("The server sent no keep_as for this job: no local copy is kept")
            return None
        parts = [p for p in str(keep_as.get("folder") or "").split("/") if p]
        name = str(keep_as.get("name") or "")
        if (not parts or not all(_SAFE_PART.match(p) for p in parts + [name])
                or ".." in parts + [name]):
            log.warning("The job's folder %r / %r is not a safe name: no local copy is kept",
                        keep_as.get("folder"), name)
            return None
        target = self.root.joinpath(*parts, name)
        if os.path.commonpath([str(self.root), str(target)]) != str(self.root):
            return None
        return target

    def keep(self, base: Path, kind: str, chunks: Iterable[bytes], size: int,
             plain_sha256: str, job_id: str) -> Path:
        path = base.parent / f"{base.name}.{kind}{KEEP_SUFFIX}"
        if path.exists():
            log.info("%s is already kept; left as it is", path)
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.parent / f".part-{secrets.token_hex(6)}"      # short: path limits
        try:
            with open(part, "wb") as out:
                for block in pipeline_seal.seal(chunks, size, self.public,
                                                keep_label(job_id, kind)):
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.chmod(part, 0o600)
            except OSError:
                pass
            os.replace(part, path)
        finally:
            if part.exists():
                part.unlink()
        relative = path.relative_to(self.root).as_posix()
        with self.lock:
            listing = self.root / KEEP_LIST
            new = not listing.exists()
            with open(listing, "a", encoding="utf-8") as handle:
                if new:
                    handle.write("kept_at,job_id,file,kind,plain_bytes,plain_sha256\n")
                handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())},{job_id},"
                             f"{relative},{kind},{size},{plain_sha256}\n")
        log.info("Kept %s (locked)", relative)
        return path


def _nested(a: Path, b: Path) -> bool:
    """Is one of the two folders inside the other (or the same)?"""
    common = os.path.commonpath([str(a), str(b)])
    return common in (str(a), str(b))


def keep_label(job_id: str, kind: str) -> str:
    """What a kept file is sealed for: its job and kind (a renamed file still opens)."""
    return f"keep:{job_id}:{kind}"[:pipeline_seal.MAX_JOB_ID]


def _keep_secret(twice: bool = False) -> bytes:
    if os.getenv(KEEP_PASSPHRASE_ENV):
        return os.environ[KEEP_PASSPHRASE_ENV].encode("utf-8")
    if not sys.stdin.isatty():
        sys.exit(f"The backup key's password is needed: type it at a terminal (or set "
                 f"{KEEP_PASSPHRASE_ENV}).")
    first = getpass.getpass("Password for the backup key: ")
    if twice and getpass.getpass("Again: ") != first:
        sys.exit("The two passwords differ.")
    if twice and len(first) < 12:
        sys.exit("Use a password of at least 12 characters.")
    return first.encode("utf-8")


BACKUP_KEY_FORMAT = "AIMS-BACKUP-KEY-V1"
BACKUP_SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1}     # about 0.5 s and 128 MB per guess
DEFAULT_BACKUP_KEY = Path.home() / ".aimscribe-backup" / "backup.key"


def _password_key(secret: bytes, salt: bytes, n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(secret)


def seal_backup_key(private: X25519PrivateKey, secret: bytes) -> bytes:
    """The private backup key, locked with a password (slow to guess: scrypt)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())
    public = private.public_key().public_bytes(*RAW)
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _password_key(secret, salt, **BACKUP_SCRYPT)
    sealed = AESGCM(key).encrypt(nonce, raw, BACKUP_KEY_FORMAT.encode() + public)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return json.dumps({"format": BACKUP_KEY_FORMAT, "public": public.hex(),
                       "kdf": "scrypt", **BACKUP_SCRYPT, "salt": b64(salt),
                       "nonce": b64(nonce), "sealed": b64(sealed)}, indent=1).encode()


def open_backup_key(data: bytes, secret: bytes) -> X25519PrivateKey:
    """The private backup key, or ValueError if the password does not open it."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not data.lstrip().startswith(b"{"):             # a key made by the first version
        return serialization.load_pem_private_key(data, password=secret)
    box = json.loads(data)
    if box.get("format") != BACKUP_KEY_FORMAT or box.get("kdf") != "scrypt":
        raise ValueError("not an AIMScribe backup key")
    public = bytes.fromhex(box["public"])
    key = _password_key(secret, base64.b64decode(box["salt"]),
                        int(box["n"]), int(box["r"]), int(box["p"]))
    try:
        raw = AESGCM(key).decrypt(base64.b64decode(box["nonce"]),
                                  base64.b64decode(box["sealed"]),
                                  BACKUP_KEY_FORMAT.encode() + public)
    except Exception:
        raise ValueError("wrong password") from None
    private = X25519PrivateKey.from_private_bytes(raw)
    if private.public_key().public_bytes(*RAW) != public:
        raise ValueError("the key file was changed")
    return private


def backup_keygen(out: Path) -> None:
    """
    The backup key pair, made on the lab machine from the command prompt:
    the private half stays in the person's own home folder (readable by them
    only), locked with their password; the agent is given only the public half.
    """
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.exit("Run backup-keygen as yourself, not as root or with sudo: the key belongs "
                 "in your own home folder, which the agent's user cannot read.")
    if out.exists():
        sys.exit(f"{out} already exists; refusing to overwrite a backup key "
                 f"(every kept file depends on it).")
    secret = _keep_secret(twice=True)
    private, public = pipeline_seal.new_box_key()
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out.parent, 0o700)
    except OSError:
        pass
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(seal_backup_key(private, secret))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, out)
    print("backup_pubkey:", public.hex())
    print(f"The private backup key is in {out}: only your login can read the file, and only")
    print("your password opens it. A copy of the file is useless without the password,")
    print("to anyone who runs this machine too. Remember the password: without it nobody,")
    print("you included, can open the kept files. (Later you may also copy the file to a")
    print("USB stick as a second copy; it stays locked by the same password.)")
    print("Give the agent only the backup_pubkey above: --keep-key " + public.hex())


def _header_label(path: Path) -> str:
    with open(path, "rb") as handle:
        head = handle.read(len(pipeline_seal.MAGIC) + 34)
        if len(head) < len(pipeline_seal.MAGIC) + 34 or not head.startswith(pipeline_seal.MAGIC):
            raise pipeline_seal.SealError("not a kept file")
        length = int.from_bytes(head[-2:], "big")
        return handle.read(length).decode("utf-8", "replace")


def open_kept(key_path: Path, out: Path, files) -> None:
    """Open kept files with the backup key and its password (on any machine)."""
    try:
        data = key_path.read_bytes()
    except OSError as exc:
        sys.exit(f"The backup key cannot be read ({exc}): run this as the person who made it.")
    try:
        private = open_backup_key(data, _keep_secret())
    except (ValueError, TypeError, KeyError):
        sys.exit("That password does not open the backup key.")
    out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name in files:
        path = Path(name)
        target = out / (path.name[:-len(KEEP_SUFFIX)] if path.name.endswith(KEEP_SUFFIX)
                        else path.name + ".open")
        try:
            label = _header_label(path)
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                size, chunks = pipeline_seal.open_sealed(handle.read, private, label)
                with open(target, "wb") as plain:
                    for block in chunks:
                        digest.update(block)
                        plain.write(block)
            print(f"opened {path.name} -> {target} ({size} bytes, sha256 {digest.hexdigest()})")
        except (OSError, pipeline_seal.SealError) as exc:
            failed += 1
            if target.exists():
                target.unlink()
            print(f"NOT OPENED {path}: {exc}")
    if failed:
        sys.exit(1)


def check_kept(folder: Path) -> list:
    """Every file kept.csv lists is there, at the size a sealed file of it must have."""
    root = Path(folder)
    listing = root / KEEP_LIST
    if not listing.exists():
        return [f"{listing} does not exist: nothing has been kept here yet"]
    problems, seen = [], 0
    for line in listing.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        _, job_id, relative, kind, size, _ = line.split(",")
        seen += 1
        path = root / relative
        if not path.exists():
            problems.append(f"missing: {relative}")
        elif path.stat().st_size != pipeline_seal.sealed_size(int(size),
                                                              keep_label(job_id, kind)):
            problems.append(f"changed size: {relative}")
    log.info("%d kept file(s) listed", seen)
    return problems


# ---------------------------------------------------------------- setting a machine up

_FROM = re.compile(r"this request came from ([0-9A-Fa-f:.]{3,45})")


def address_from_refusal(text: str) -> Optional[str]:
    """The address the server saw, from its answer to a machine it does not know."""
    found = _FROM.search(text or "")
    return found.group(1) if found else None


def whoami(args: argparse.Namespace) -> None:
    """Ask the server which address this machine's requests arrive from (to enrol it)."""
    url = f"{args.server.rstrip('/')}{PREFIX}/claim"
    headers = {"X-Pipeline-Machine": "00000000-0000-0000-0000-000000000000",
               "X-Pipeline-Timestamp": str(int(time.time())),
               "X-Pipeline-Nonce": secrets.token_urlsafe(24), "X-Pipeline-Signature": "AA",
               "Content-Type": "application/json"}
    response = requests.post(url, data=b'{"max": 1, "wait": 0}', headers=headers, timeout=30,
                             verify=not args.insecure)
    address = address_from_refusal(response.text)
    if response.status_code == 404:
        sys.exit("The pipeline is switched off on that server (404).")
    if not address:
        sys.exit(f"The server did not say ({response.status_code} {response.text[:200]}).")
    print(f"address: {address}")
    print("Enrol this machine with allowed_ips: [\"%s\"]" % address)


def check_metrics(data: Any) -> list:
    """What the server would refuse in a metrics answer (the same rules, said plainly)."""
    problems = []
    if not isinstance(data, dict):
        return ["the answer is not a JSON object"]
    scores = data.get("scores")
    if not isinstance(scores, dict):
        problems.append('"scores" is missing or not an object')
    else:
        if len(scores) > 200:
            problems.append(f"{len(scores)} scores; at most 200")
        for name, value in scores.items():
            if not isinstance(name, str) or not name:
                problems.append(f"score name {name!r} is not text")
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or value != value or value in (float("inf"), float("-inf")):
                problems.append(f"score {name!r} is {value!r}, not a number")
    if "details" in data and data["details"] is not None and not isinstance(data["details"], dict):
        problems.append('"details" must be an object')
    extra = set(data) - {"scores", "details"}
    if extra:
        problems.append(f"fields the server does not keep: {sorted(extra)}")
    size = len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    if size > 256_000:
        problems.append(f"{size} bytes; at most 256,000")
    return problems


def check_model_info(info: Any, expect: Optional[str] = None) -> list:
    problems = []
    if not isinstance(info, dict):
        return ["GET /v1/model did not answer a JSON object"]
    for field in ("model", "model_version"):
        value = info.get(field)
        if not isinstance(value, str) or not 1 <= len(value) <= 120:
            problems.append(f'"{field}" must be text of 1 to 120 characters')
    weights = info.get("weights_sha256")
    if weights is not None and not (isinstance(weights, str) and len(weights) == 64 and
                                    all(c in "0123456789abcdef" for c in weights)):
        problems.append('"weights_sha256" must be 64 lowercase hex characters')
    if expect and info.get("model_version") != expect.lstrip("v"):
        problems.append(f"model_version {info.get('model_version')!r} is not "
                        f"{expect.lstrip('v')!r} (the release tag)")
    return problems


def check_model(args: argparse.Namespace) -> None:
    """Run the sample inputs through the model; say whether the answers would be accepted."""
    service = ModelService(args.model_url, compare_path=args.compare_path,
                           model_path=args.model_path,
                           token=os.getenv(args.model_token_env) if args.model_token_env else None,
                           allow_remote=args.allow_remote_model)
    problems = []
    try:
        problems += check_model_info(service.model(), args.expect_version)
        inputs = json.loads(Path(args.inputs).read_text(encoding="utf-8"))
        problems += check_metrics(service.compare(inputs))
    except (RuntimeError, ValueError, OSError, requests.RequestException) as exc:
        problems.append(str(exc))
    if problems:
        print("NOT ACCEPTED:")
        for p in problems:
            print("  -", p)
        sys.exit(1)
    print("OK: the model's answers are in the agreed format.")


# ---------------------------------------------------------------- the read service

_SINCE = re.compile(r"^[0-9T:.+\-Z ]{4,40}$")


def make_read_service(server: Server):
    """
    The audit dashboard's only way to AIMScribe: the metrics feed, signed here,
    so the dashboard holds no key. Transcripts never pass this way: a person
    opens them in their own browser on the gateway's audit door.
    """
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import parse_qs, quote, urlencode

    class Handler(BaseHTTPRequestHandler):
        server_version = "aimscribe-read"

        def log_message(self, *a):
            pass

        def _send(self, status: int, body: Any = None, raw: Optional[bytes] = None) -> None:
            data = raw if raw is not None else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _upstream(self, path: str) -> None:
            try:
                answer = server.raw("GET", path)
            except requests.RequestException as exc:
                self._send(502, {"detail": f"AIMScribe not reached: {type(exc).__name__}"})
                return
            self._send(answer.status_code, raw=answer.content)

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path == "/v1/health":
                try:
                    probe = server.raw("GET", "/metrics?limit=1&since=" +
                                       quote(time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                                           time.gmtime())))
                    reachable = probe.status_code == 200
                except requests.RequestException:
                    reachable = False
                self._send(200, {"machine": server.machine,
                                 "server": "reachable" if reachable else "unreachable"})
                return
            if parts.path == "/v1/metrics":
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                if "since" in query:       # an unencoded +06:00 arrives as a space
                    query["since"] = query["since"].replace(" ", "+")
                out = {}
                if "since" in query:
                    if not _SINCE.match(query["since"]):
                        self._send(400, {"detail": "since must be an ISO time"})
                        return
                    out["since"] = query["since"]
                if "limit" in query:
                    if not query["limit"].isdigit() or not 1 <= int(query["limit"]) <= 2000:
                        self._send(400, {"detail": "limit is 1 to 2000"})
                        return
                    out["limit"] = query["limit"]
                self._upstream("/metrics" + (f"?{urlencode(out)}" if out else ""))
                return
            self._send(404, {"detail": "not here"})

    return Handler


def serve(args: argparse.Namespace) -> None:
    from http.server import ThreadingHTTPServer
    keys = Keys(Path(args.keys), passphrase(), allow_plain=args.allow_plain_keys)
    server = Server(args.server, args.machine, keys, verify_tls=not args.insecure)
    host, _, port = args.listen.rpartition(":")
    handler = make_read_service(server)
    http = ThreadingHTTPServer((host.strip("[]"), int(port)), handler)
    log.info("Read service on %s for machine %s", args.listen, args.machine)
    http.serve_forever()


# ---------------------------------------------------------------- the loop

def run(args: argparse.Namespace) -> None:
    if bool(args.keep_dir) != bool(args.keep_key):
        sys.exit("--keep-dir and --keep-key go together (the folder and the backup_pubkey).")
    if args.keep_dir and args.role != "lab":
        sys.exit("Only a lab machine keeps local copies.")
    keys = Keys(Path(args.keys), passphrase(), allow_plain=args.allow_plain_keys)
    server = Server(args.server, args.machine, keys, verify_tls=not args.insecure)
    box = None                                    # read from the keys for each job
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    target = args.command
    if args.model_url:
        token = os.getenv(args.model_token_env) if args.model_token_env else None
        target = ModelService(args.model_url, transcribe_path=args.transcribe_path,
                              ner_path=args.ner_path, compare_path=args.compare_path,
                              model_path=args.model_path, token=token,
                              allow_remote=args.allow_remote_model)
    if args.deliver_dir:
        if args.role != "metrics":
            sys.exit("--deliver-dir is for a metrics machine (the audit system's inbox).")
        target = Deliverer(Path(args.deliver_dir))
        log.info("Delivering the three JSON files of every consultation into %s", target.root)
    keeper = None
    if args.keep_dir:
        keeper = Keeper(Path(args.keep_dir), args.keep_key, args.keep_min_free_gb)
        if _nested(keeper.root, work.resolve()):
            sys.exit("--keep-dir and --work must not be inside each other "
                     "(working files are deleted).")
        keeper.room()
        log.info("Keeping a locked copy of every recording and its results in %s", keeper.root)
    busy: Dict[str, threading.Thread] = {}
    pause = 2.0
    log.info("Agent started: role %s, up to %s job(s) at once", args.role, args.parallel)
    while True:
        busy = {k: t for k, t in busy.items() if t.is_alive()}
        free = args.parallel - len(busy)
        if free <= 0:
            time.sleep(1)
            continue
        try:
            ask = {"max": free, "wait": 20}
            if keeper is not None:
                keeper.room()
                ask["keeping"] = keeper.state()
            jobs = server.call("POST", "/claim", ask, timeout=40).json().get("jobs", [])
            pause = 2.0
        except Exception as exc:
            log.warning("Server not reached (%s); trying again in %.0f s", exc, pause)
            time.sleep(pause)
            pause = min(pause * 2, 60.0)
            continue
        for job in jobs:
            worker = Job(server, job, args.role, target, work, box, keep=keeper)
            thread = threading.Thread(target=worker.run, name=job["job_id"], daemon=True)
            busy[job["job_id"]] = thread
            thread.start()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="AIMScribe pipeline agent")
    sub = parser.add_subparsers(dest="action", required=True)
    k = sub.add_parser("keygen", help="make this machine's two key pairs, encrypted")
    k.add_argument("--keys", required=True)
    k.add_argument("--no-passphrase", action="store_true",
                   help="tests only: store the keys unencrypted")
    o = sub.add_parser("rotate", help="ask for new keys (an administrator approves)")
    o.add_argument("--server", required=True)
    o.add_argument("--machine", required=True)
    o.add_argument("--keys", required=True)
    o.add_argument("--again", action="store_true")
    o.add_argument("--allow-plain-keys", action="store_true")
    o.add_argument("--insecure", action="store_true")
    r = sub.add_parser("run", help="claim and work jobs")
    r.add_argument("--server", required=True)
    r.add_argument("--machine", required=True)
    r.add_argument("--keys", required=True)
    r.add_argument("--role", choices=("lab", "metrics"), required=True)
    how = r.add_mutually_exclusive_group(required=True)
    how.add_argument("--command", help="the model as a command that reads and writes files")
    how.add_argument("--model-url", help="the model as an HTTP service on this machine")
    how.add_argument("--deliver-dir", help="metrics: no model; put each consultation's original "
                                           "JSON, transcript and NER in this folder")
    r.add_argument("--transcribe-path", default="/v1/transcribe")
    r.add_argument("--ner-path", default="/v1/ner")
    r.add_argument("--compare-path", default="/v1/compare")
    r.add_argument("--model-path", default="/v1/model")
    r.add_argument("--model-token-env", help="environment variable holding the service's token")
    r.add_argument("--allow-remote-model", action="store_true",
                   help="allow a model URL off this machine (not recommended)")
    r.add_argument("--parallel", type=int, default=2)
    r.add_argument("--work", default=str(Path(tempfile.gettempdir()) / "aimscribe-agent"))
    r.add_argument("--insecure", action="store_true", help="tests only: skip TLS checks")
    r.add_argument("--allow-plain-keys", action="store_true",
                   help="tests only: accept unencrypted keys")
    r.add_argument("--keep-dir", help="keep a locked copy of every recording and its "
                                      "results here, in the archive's folders")
    r.add_argument("--keep-key", help="the backup_pubkey printed by backup-keygen")
    r.add_argument("--keep-min-free-gb", type=float, default=50.0,
                   help="stop keeping (not working) below this much free space")
    b = sub.add_parser("backup-keygen", help="make the backup key for the kept files "
                                             "(run as yourself; asks a password)")
    b.add_argument("--out", default=str(DEFAULT_BACKUP_KEY),
                   help="where to write the private backup key (default: "
                        "~/.aimscribe-backup/backup.key)")
    ok = sub.add_parser("open-kept", help="open kept files with the backup key")
    ok.add_argument("--key", default=str(DEFAULT_BACKUP_KEY))
    ok.add_argument("--out", required=True)
    ok.add_argument("files", nargs="+")
    ck = sub.add_parser("check-kept", help="is every kept file still there?")
    ck.add_argument("--keep-dir", required=True)
    w = sub.add_parser("whoami", help="the address the server sees this machine call from")
    w.add_argument("--server", required=True)
    w.add_argument("--insecure", action="store_true", help="tests only: skip TLS checks")
    c = sub.add_parser("check-model", help="run sample inputs through a metrics model and "
                                           "check its answers against the agreed format")
    c.add_argument("--model-url", required=True)
    c.add_argument("--inputs", required=True, help="a sample inputs JSON (sample_inputs.json)")
    c.add_argument("--expect-version", help="the release tag the model must report")
    c.add_argument("--compare-path", default="/v1/compare")
    c.add_argument("--model-path", default="/v1/model")
    c.add_argument("--model-token-env")
    c.add_argument("--allow-remote-model", action="store_true")
    v = sub.add_parser("serve", help="the audit dashboard's read service (the metrics feed)")
    v.add_argument("--server", required=True)
    v.add_argument("--machine", required=True)
    v.add_argument("--keys", required=True)
    v.add_argument("--listen", required=True, help="address:port, e.g. 172.31.20.1:7070")
    v.add_argument("--insecure", action="store_true", help="tests only: skip TLS checks")
    v.add_argument("--allow-plain-keys", action="store_true",
                   help="tests only: accept unencrypted keys")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.action == "keygen":
        keygen(Path(args.keys), plain=args.no_passphrase)
    elif args.action == "rotate":
        rotate(args)
    elif args.action == "whoami":
        whoami(args)
    elif args.action == "check-model":
        check_model(args)
    elif args.action == "serve":
        serve(args)
    elif args.action == "backup-keygen":
        backup_keygen(Path(args.out))
    elif args.action == "open-kept":
        open_kept(Path(args.key), Path(args.out), args.files)
    elif args.action == "check-kept":
        problems = check_kept(Path(args.keep_dir))
        for problem in problems:
            print(problem)
        if problems:
            sys.exit(1)
        print("OK: every kept file is there.")
    else:
        run(args)


if __name__ == "__main__":
    main()
