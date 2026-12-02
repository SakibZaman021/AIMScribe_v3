# AIMScribe pipeline agent

Runs on the lab GPU machine (role `lab`) and on the quality service (role `metrics`).
It does all the security: signed requests, the job ticket, opening the sealed audio,
checking it is the archived recording, keeping the job's lease, and deleting every
working file when a job ends. Your model is one command that reads files and writes files.

Never put an R2 key, a database login or any AIMScribe secret on these machines.
The agent needs none.

## 1. Set up once

```bash
pip install cryptography requests
python agent.py keygen --keys /etc/aimscribe-agent
```

It asks for a passphrase (twice): the private keys are stored encrypted with it, so a
copied key file alone is useless. Keep the passphrase somewhere safe; the service reads it
from an encrypted systemd credential (see `aimscribe-agent.service`).

This prints `sign_pubkey` and `box_pubkey`. Send both to the AIMScribe administrator,
together with the machine's fixed public IP address (a lab machine is only ever accepted
from that address). The private keys stay in
`/etc/aimscribe-agent` (readable by the agent's user only) and never leave the machine.
The administrator enrols the machine and sends back its **machine id**.

## 2. Run

```bash
python agent.py run --server https://aimscribe.iriic.uiu.ac.bd:9443 \
    --machine <machine id> --keys /etc/aimscribe-agent \
    --role lab --command "python /opt/rahat/run.py" --parallel 2
```

Run it as a service (systemd) so it restarts with the machine. It only makes outbound
HTTPS calls, so no port has to be opened. The beta server is
`https://aimscribe.iriic.uiu.ac.bd:9443`: the address without `:9443` is the live clinic
server, where the pipeline is switched off (every pipeline call answers 404).

## 2b. Keeping a locked copy of every recording (2 Dec 2026)

By default the agent deletes the audio when a job ends. With `--keep-dir` and `--keep-key`
it first keeps a copy of the recording and of its transcript and NER, in the **same
folders and file names as AIMScribe's archive**:

```
/srv/aimscribe-kept/
  kept.csv                                   what should be there (check-kept reads it)
  AMADER_SUSASTHO/DR4290371/2026-11-22/P4326468_DR4290371_VIS-T-40298/
    P4326468_..._20261122.v1.wav.locked
    P4326468_..._20261122.v1.transcript.json.locked
    P4326468_..._20261122.v1.ner.json.locked
```

Each file is locked to a **backup key**. The agent is given only its public half, so it can
write the files but never read them. The private half stays **on the lab machine, in your own
home folder**, locked with **a password only you know**:

- only your login can read the key file (folder 700, file 600); the agent runs as another
  user (`aimscribe`) and cannot;
- the password is turned into the key with scrypt (slow to guess) and the key file is sealed
  with AES-256-GCM, so a copy of the file is useless without the password, also to anyone
  who administers the machine;
- a kept file is never replaced. If the disk falls below `--keep-min-free-gb` (default 50 GB)
  the agent stops keeping (jobs still run) and the AIMScribe owner is told.

Once, on the lab machine, **logged in as yourself** (not root, no sudo):

```bash
python3 agent.py backup-keygen
#   asks a password (12+ characters) twice, writes ~/.aimscribe-backup/backup.key
#   and prints backup_pubkey: <64 characters>
#   remember the password: without it nobody, you included, can open the kept files
```

Then:

```bash
sudo install -d -o aimscribe -m 700 /srv/aimscribe-kept
python3 agent.py run ... --keep-dir /srv/aimscribe-kept --keep-key <backup_pubkey>
python3 agent.py check-kept --keep-dir /srv/aimscribe-kept     # is every kept file there?
```

To open kept files (as yourself; the agent's user cannot):

```bash
sudo cp /srv/aimscribe-kept/AMADER_SUSASTHO/.../P4326468_..._20261122.v1.wav.locked ~/
python3 agent.py open-kept --out ~/opened ~/P4326468_..._20261122.v1.wav.locked
#   asks the backup password; prints each file's size and SHA-256
```

Later you may copy `~/.aimscribe-backup/backup.key` to a USB stick as a second copy; it stays
locked by the same password.

What this cannot do: whoever administers the machine can still **delete** the files (no
setting on a computer prevents that); `check-kept` shows anything missing. Use a strong
password: it is the only thing between a copied key file and the recordings.

## 3a. If your model already runs as an HTTP API (recommended when it does)

Keep it, on this machine only. Bind it to `127.0.0.1`, take it off any public
gateway, close the inbound port, and remove any watchdog or R2 code. The agent
calls it:

| Call | Sends | Answer (JSON) |
|---|---|---|
| `GET /v1/model` | nothing | `{"model": "...", "model_version": "..."}` (+ optional `weights_sha256`) |
| `POST /v1/transcribe` | multipart: file `audio` (the WAV), field `language=bn` | transcript.json (below) |
| `POST /v1/ner` | `{"language", "text", "segments"}` | ner.json (below) |
| `POST /v1/compare` (metrics role) | the inputs JSON (below) | metrics.json (below) |

```bash
python agent.py run --server https://aimscribe.iriic.uiu.ac.bd:9443 --machine <id> \
    --keys /etc/aimscribe-agent --role lab --model-url http://127.0.0.1:8000 --parallel 2
```

Other endpoint names: `--transcribe-path`, `--ner-path`, `--compare-path`, `--model-path`.
A token for your API: put it in an environment variable and pass its name with
`--model-token-env` (sent as `Authorization: Bearer ...`). Answer errors with 4xx/5xx and
`{"detail": "..."}`. Answer synchronously, however long it takes, and delete the uploaded
WAV when you answer. The agent refuses a model URL that is not on this machine.

## 3b. Or: what your command receives and must write

The agent calls your command with these arguments added at the end:

| Role | Called as | Must write in `--out` |
|---|---|---|
| `lab` | `<command> --audio <in.wav> --out <dir>` | `transcript.json`, `ner.json`, `model.json` |
| `metrics` | `<command> --inputs <in.json> --out <dir>` | `metrics.json`, `model.json` |

Exit with a non-zero code on failure; the agent reports it and the job is retried later.
Any other file you write is deleted with the job.

### model.json (both roles)

```json
{"model": "rahat-bn-asr", "model_version": "2026.11.1", "weights_sha256": "<64 hex, optional>"}
```

### transcript.json

```json
{
  "language": "bn",
  "text": "the whole transcript",
  "segments": [{"start": 0.0, "end": 2.5, "text": "...", "speaker": "doctor"}],
  "english_text": "optional English version"
}
```

`language` is `bn`, `en` or `mixed`. Segment times are seconds from the start of the WAV.
`speaker` is optional. At most 2 MB.

### ner.json

```json
{"entities": [{"type": "drug", "text": "Paracetamol", "start": 120, "end": 131,
               "normalized": "paracetamol", "confidence": 0.93}]}
```

`type` is letters and `_` only, up to 32 characters (for example `drug`, `dose`,
`diagnosis`, `symptom`, `test`, `advice`). `start`/`end` are character positions in
`transcript.json`'s `text`. Only `type` and `text` are required. At most 1 MB.

### Inputs for `metrics` (in.json)

```json
{"job_id": "cmp_...", "rec": "rec_...", "prescription": { ... CMED's prescription ... },
 "ner": { ... the lab's ner.json ... }}
```

No patient identifiers are included.

### metrics.json

```json
{"scores": {"drug_recall": 0.82, "dose_match": 0.95}, "details": {"optional": "anything"}}
```

At most 200 scores and 256 KB in total.

## 4. For the quality dashboard (role `metrics` only)

Signed with the same keys (see `Server.call` in `agent.py`):

- `GET /api/v2/pipeline/metrics?since=<ISO time>` returns every metrics result since then, with
  `rec`, clinic, doctor and date. It never includes patient IDs.
- Transcripts are not for machines: a person opens one on the audit door (section 4b).

## 4b. For the audit service (1 Dec 2026)

The audit service runs this agent in role `metrics` with `--model-url`; three more commands serve it:

```bash
python agent.py whoami --server https://aimscribe.iriic.uiu.ac.bd:9443
#   the address the server sees this machine call from: enrol it with that address
python agent.py check-model --model-url http://127.0.0.1:8000 --inputs sample_inputs.json     --expect-version v1.4.0
#   runs the sample through the model; says whether the server would accept its answers
python agent.py serve --server ... --machine <id> --keys ... --listen 172.31.20.1:7070
#   the audit dashboard's metrics feed: GET /v1/metrics?since=&limit= (signed here)
```

No machine reads transcripts. A person opens one in their own browser on the gateway's audit door
(`https://<host>:8444/aimscribe/transcript/<rec>`), signed in as an auditor; AIMScribe logs who.
Setting up the whole compartment: `deploy/audit/README.md`.

## 5. Changing keys (every 90 days, or at once after any doubt)

```bash
sudo -u aimscribe python3 agent.py rotate --server https://aimscribe.iriic.uiu.ac.bd:9443 \
    --machine <machine id> --keys /etc/aimscribe-agent
```

It makes new keys, proves to the server that this machine holds them, and waits. The
current keys keep working until the AIMScribe administrator approves; then the agent
switches to the new keys by itself at its next request, and renames the old ones
`*.retired-<date>.key` - delete those. The server reminds the administrators when a
machine's keys are older than 90 days.

## 6. What the server watches

Every refused request is logged. One that uses an enrolled machine's name from another
address, with a wrong signature, a replayed request or a revoked machine pages the
AIMScribe administrators at once, as does a machine fetching far more audio than usual.
They can revoke the machine in one step; its jobs go back to the queue.
