"""
The v3 server against real PostgreSQL 16.

Runs only where the `pgserver` package is installed (a portable PostgreSQL);
elsewhere it is skipped. It builds both databases from the migration scripts,
exactly as a deployment would, then exercises the repository and the clinical
store on them - so the SQL itself is tested, not a stand-in.

    python -m pytest tests/test_db_integration.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

pgserver = pytest.importorskip("pgserver")
asyncpg = pytest.importorskip("asyncpg")

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND.parent / "recorder"))

import api_v2                                  # noqa: E402
import dashboard                              # noqa: E402
import clinical                                # noqa: E402
from clinical_store import ClinicalStore       # noqa: E402
from confirmation import Visit                 # noqa: E402
from db_v2 import V2Repository                 # noqa: E402

pytestmark = pytest.mark.asyncio
# Quiet hours (no alerts at night) follow the clock; these tests check the
# alerts themselves at any hour, and the quiet-hours test turns them on.
os.environ.setdefault("AIMS_QUIET_HOURS", "off")

# Every v2 and v3 migration, in order, as a deployment applies them.
RECORDINGS_SCRIPTS = sorted((BACKEND / "scripts").glob("0[0-9][0-9]_*.sql"))

# What the live database looks like before them: the v1 tables, as the UIU
# server's own deployment creates them. Read from that file rather than
# repeated here, so the tests and a new server cannot drift apart.
V1_BASELINE = (BACKEND.parent / "deploy" / "uiu" / "postgres" / "schema"
               / "00_v1_baseline.sql").read_text(encoding="utf-8")

# 002 makes the server's roles (superuser only); the rest are the clinical schema.
CLINICAL_SCRIPTS = [s for s in sorted((BACKEND / "scripts" / "clinical").glob("0[0-9][0-9]_*.sql"))
                    if not s.name.startswith("002_")]
GUARD_SCRIPT = BACKEND / "scripts" / "guard" / "data_guard.sql"


# The portable PostgreSQL used here ships without contrib extensions. 002 asks
# for pgcrypto but only uses gen_random_uuid(), built in since PostgreSQL 13;
# 011's trigram index needs pg_trgm, which Neon and any full install provide.
# Here, and only here, those statements are left out.
_PORTABLE_SKIPS = (
    "CREATE EXTENSION IF NOT EXISTS pgcrypto;",
    "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
    "CREATE INDEX IF NOT EXISTS idx_sessions_file_stem_trgm\n"
    "    ON sessions USING gin (file_stem gin_trgm_ops);",
)


def _portable(sql: str) -> str:
    for statement in _PORTABLE_SKIPS:
        sql = sql.replace(statement, "-- (skipped on the portable test server)")
    return sql


# The two migrations decided in review to destroy data (DESTRUCTIVE_APPROVED in
# deploy/uiu/tests/test_deployment.py). They ran before the data guard existed;
# applied again under it, as here, they need its switch.
DECIDED_DESTRUCTIVE = {"022_v3_drop_v1_tables.sql", "024_v3_readable_devices.sql"}


async def _apply(uri, scripts):
    conn = await asyncpg.connect(uri)
    try:
        for script in scripts:
            approve = "on" if script.name in DECIDED_DESTRUCTIVE else ""
            await conn.execute(f"SET aims.allow_destructive = '{approve}'")
            try:
                await conn.execute(_portable(script.read_text(encoding="utf-8")))
            except Exception as exc:
                raise AssertionError(f"{script.name}: {exc}") from exc
    finally:
        await conn.close()


@pytest.fixture(scope="module")
def pg():
    server = pgserver.get_server(tempfile.mkdtemp(prefix="aimspg"), cleanup_mode="stop")
    base = server.get_uri()

    async def build():
        admin = await asyncpg.connect(base)
        for name in ("aims_recordings", "aims_clinical"):
            await admin.execute(f"DROP DATABASE IF EXISTS {name}")
            await admin.execute(f"CREATE DATABASE {name}")
        await admin.close()
        root = base.rsplit("/", 1)[0]
        recordings, clinical_uri = f"{root}/aims_recordings", f"{root}/aims_clinical"
        legacy = await asyncpg.connect(recordings)
        await legacy.execute(V1_BASELINE)
        await legacy.close()
        await _apply(recordings, RECORDINGS_SCRIPTS)
        await _apply(clinical_uri, CLINICAL_SCRIPTS)
        # As migrate.sh does last: every test below runs under the data guard.
        await _apply(recordings, [GUARD_SCRIPT])
        await _apply(clinical_uri, [GUARD_SCRIPT])
        return recordings, clinical_uri

    recordings, clinical_uri = asyncio.run(build())
    yield SimpleNamespace(recordings=recordings, clinical=clinical_uri, server=server)


@pytest_asyncio.fixture
async def dbs(pg):
    rec = await asyncpg.create_pool(pg.recordings, min_size=1, max_size=4)
    cli = await asyncpg.create_pool(pg.clinical, min_size=1, max_size=4)
    yield SimpleNamespace(repo=V2Repository(rec), clinical=ClinicalStore(cli),
                          rec=rec, cli=cli)
    await rec.close()
    await cli.close()


_n = iter(range(10_000))


def visit(**changes) -> Visit:
    n = next(_n)
    base = dict(patient_id=f"P{n:05d}", doctor_id="DR0042", cmed_hospital_id="CMED-DHOLPUR",
                start_time=f"2026-09-13T10:{n % 60:02d}:32+06:00", visit_date="2026-09-13")
    base.update(changes)
    return Visit(**base)


async def enrolled_device(repo):
    await repo.upsert_hospital("HOSP003", "Dholpur", "Asia/Dhaka")
    await repo.set_cmed_hospital_id("HOSP003", "CMED-DHOLPUR")
    token = await repo.create_enrollment_token(hospital_id="HOSP003", doctor_id="",
                                               created_by="tests")
    enrolled = await repo.enroll_device(token=token, tpm_pubkey=os.urandom(32),
                                        machine_name="PC", os_version="", app_version="3",
                                        protocol_version=2)
    return await repo.device_by_token(enrolled["device_token"])


async def a_session(repo, device, *, opened_ago=timedelta(seconds=5)):
    from core.spool import new_ulid
    sid = new_ulid()
    opened = datetime.now(timezone.utc) - opened_ago
    async with repo._pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO sessions (session_id, patient_id, doctor_id, hospital_id, device_id,
                                  protocol_version, status, session_date, opened_at)
            VALUES ($1, 'P1', 'DR0042', 'HOSP003', $2, 2, 'active', $3, $4)
        """, sid, device["device_id"], opened.date(), opened)
    return sid


# ============================================================
# The migrations
# ============================================================

async def test_migrations_can_run_again(pg):
    """
    Re-running the scripts changes nothing and fails nothing - all of them,
    from the baseline, not only the v3 ones.

    `CREATE OR REPLACE VIEW` cannot remove or reorder a column, so a script
    that replaces a view a later migration widened fails the second time it
    is applied. That is what happened when the bench was started for a second
    time on a database it had already built, so the views are dropped first.
    """
    await _apply(pg.recordings, RECORDINGS_SCRIPTS)
    await _apply(pg.clinical, CLINICAL_SCRIPTS)
    # And again: idempotent means idempotent, however many times.
    await _apply(pg.recordings, RECORDINGS_SCRIPTS)
    await _apply(pg.clinical, CLINICAL_SCRIPTS)


async def test_no_patient_body_in_the_recordings_database(dbs):
    """SRS-DBA-20: the recordings side has the five fields, never a body or a name."""
    async with dbs.rec.acquire() as conn:
        columns = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'confirmation_notices'")}
        tables = {r["table_name"] for r in await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert "body" not in columns and "clinical_records" not in tables


# ============================================================
# Recordings: grants, notices, confirmation, refusal
# ============================================================

async def test_a_notice_confirms_one_grant_once(dbs):
    repo = dbs.repo
    device = await enrolled_device(repo)
    v = visit()
    now = datetime.now(timezone.utc)
    await repo.create_authorisation(jti="j1", device_id=device["device_id"],
                                    hospital_id="HOSP003", visit=v, expires_at=now)
    notice = await repo.record_notice(v, hospital_id="HOSP003", clinical_record_id=7)
    found = await repo.find_unclaimed_notice(v, hospital_id="HOSP003",
                                             since=now - timedelta(minutes=5))
    assert found == notice
    assert await repo.claim_notice(notice, "j1") is True
    assert await repo.claim_notice(notice, "j1") is False
    assert await repo.find_unclaimed_notice(v, hospital_id="HOSP003",
                                            since=now - timedelta(minutes=5)) is None
    assert (await repo.get_authorisation("j1"))["notice_id"] == notice


async def test_the_whole_server_flow_on_postgres(dbs):
    """API 2 arrives, the recorder asks, the grant comes back confirmed."""
    repo = dbs.repo
    device = await enrolled_device(repo)
    key = await repo.create_cmed_key(label="cmed", created_by="tests", expires_at=None,
                                     cmed_hospital_ids=["CMED-DHOLPUR"])
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from grants import GrantIssuer
    api_v2.ctx.repo, api_v2.ctx.clinical = repo, dbs.clinical
    api_v2.ctx.grants = GrantIssuer(Ed25519PrivateKey.generate())
    try:
        v = visit()
        body = {"patient_id": v.patient_id, "doctor_id": v.doctor_id,
                "hospital_id": v.cmed_hospital_id, "start_time": v.start_time,
                "date": v.visit_date,
                "demographics": {"name": "Test Patient", "sex": "male", "age_years": 51},
                "paramedic": {"blood_pressure": "140/90"}, "previous_visit": None}

        class Request:
            headers = {"x-cmed-key": key}

            async def body(self):
                return json.dumps(body).encode()

        reply = await clinical.receive(Request(), "patient_information")
        assert reply.status_code == 202
        again = await clinical.receive(Request(), "patient_information")
        assert json.loads(again.body)["code"] == "ALREADY_RECEIVED"

        minted = await api_v2.mint_grant({"patient_id": v.patient_id, "doctor_id": v.doctor_id,
                                          "hospital_id": v.cmed_hospital_id,
                                          "start_time": v.start_time, "date": v.visit_date},
                                         device=device)
        assert minted["confirmation"] == "confirmed" and minted["hospital_id"] == "HOSP003"

        async with dbs.cli.acquire() as conn:
            patient = await conn.fetchrow("SELECT * FROM patients WHERE patient_id = $1",
                                          v.patient_id)
            obs = await conn.fetchrow(
                "SELECT o.systolic FROM paramedic_observations o JOIN encounters e "
                "USING (encounter_id) WHERE e.patient_id = $1", v.patient_id)
            male = await conn.fetchval(
                "SELECT count(*) FROM male_details WHERE patient_id = $1", v.patient_id)
        # The name was sent, and is not kept: sex is all that is needed.
        assert (patient["full_name"], patient["sex"], obs["systolic"], male) == (
            None, "male", 140, 1)
    finally:
        api_v2.ctx.repo = api_v2.ctx.clinical = api_v2.ctx.grants = None


async def test_confirmation_deadlines_and_sweep(dbs):
    repo = dbs.repo
    device = await enrolled_device(repo)
    api_v2.ctx.repo, api_v2.ctx.clinical = repo, dbs.clinical
    api_v2.ctx.minio = SimpleNamespace(bucket="b", client=SimpleNamespace(
        remove_object=lambda b, k: None))
    try:
        slow = await a_session(repo, device, opened_ago=timedelta(minutes=3))
        old = await a_session(repo, device, opened_ago=timedelta(hours=25))
        for sid in (slow, old):
            await repo.set_session_confirmation(sid, "pending", grant_jti=None)
        result = await api_v2.maintenance_sweep()
        assert (result["erased"], result["marked_unconfirmed"]) == (0, 2)
        assert (await repo.session_confirmation(slow))["confirmation"] == "unconfirmed"
        kept = await repo.get_session(old)
        assert (kept["confirmation"], kept["patient_id"]) != ("expired", "REDACTED")
    finally:
        api_v2.ctx.repo = api_v2.ctx.clinical = api_v2.ctx.minio = None


async def test_refusals_are_remembered_by_digest(dbs):
    repo = dbs.repo
    device = await enrolled_device(repo)
    v = visit()
    assert await repo.record_refusal(session_id="01TESTREFUSAL0000000000000",
                                     device_id=device["device_id"], hospital_id="HOSP003",
                                     doctor_id="DR0042", visit_sha256=v.digest())
    assert not await repo.record_refusal(session_id="01TESTREFUSAL0000000000000",
                                         device_id=device["device_id"], hospital_id="HOSP003",
                                         doctor_id="DR0042", visit_sha256=v.digest())
    assert await repo.refused_visit(v.digest())


async def test_file_names_are_unique(dbs):
    """SRS-DBA-25: two recordings closing in one second do not share a name."""
    repo = dbs.repo
    device = await enrolled_device(repo)
    first, second = await a_session(repo, device), await a_session(repo, device)
    stem = "P1_DR0042_HOSP003_101432_102847_20260913"
    t = datetime(2026, 9, 13, 10, 14, 32).time()
    assert await repo.set_file_names(first, file_stem=stem, local_start=t, local_end=t) == stem
    other = await repo.set_file_names(second, file_stem=stem, local_start=t, local_end=t)
    assert other == f"{stem}_{second[-5:]}"
    # Searching by part of the name (SRS-DBA-24; the trigram index that makes it
    # fast is skipped on this portable server).
    async with dbs.rec.acquire() as conn:
        found = await conn.fetchval(
            "SELECT count(*) FROM sessions WHERE file_stem ILIKE $1", "%HOSP003_1014%")
    assert found >= 2


async def test_cmed_keys(dbs):
    repo = dbs.repo
    key = await repo.create_cmed_key(label="rotate-me", created_by="tests", expires_at=None)
    assert await repo.cmed_key_valid(clinical.key_digest(key)) == "rotate-me"
    assert await repo.revoke_cmed_keys("rotate-me") == 1
    assert await repo.cmed_key_valid(clinical.key_digest(key)) is None


# ============================================================
# aims_clinical
# ============================================================

def _api2(v, **extra):
    return {"patient_id": v.patient_id, "doctor_id": v.doctor_id,
            "hospital_id": v.cmed_hospital_id, "start_time": v.start_time,
            "date": v.visit_date, "previous_visit": None, **extra}


async def _send(store, kind, v, body):
    import integrity
    rid, dup, version = await store.receive(
        kind=kind, visit=v, hospital_id="HOSP003", body=body,
        body_sha256=integrity.sha256_bytes(integrity.canonical_json(body)))
    if not dup:
        assert await store.load(rid), "load failed"
    return rid, dup, version


async def test_intake_is_kept_once_and_prescriptions_are_versioned(dbs):
    """SRS-CHB-07, -08."""
    v = visit()
    rx = {"issued_at": "2026-09-13T10:26:11+06:00", "items": [{"drug": "A"}]}
    assert (await _send(dbs.clinical, "prescription", v, rx))[1:] == (False, 1)
    assert (await _send(dbs.clinical, "prescription", v, rx))[1:] == (True, 1)
    changed = dict(rx, advice="rest")
    assert (await _send(dbs.clinical, "prescription", v, changed))[1:] == (False, 2)


async def test_a_prescription_can_arrive_first(dbs):
    """SRS-CHB-09 / AT-70."""
    v = visit()
    await _send(dbs.clinical, "prescription", v, {"items": [{"drug": "Amlodipine"}],
                                                   "diagnoses": ["Hypertension"]})
    await _send(dbs.clinical, "patient_information", v,
                _api2(v, demographics={"name": "Late", "sex": "female"}))
    async with dbs.cli.acquire() as conn:
        rows = await conn.fetch(
            "SELECT e.encounter_id, i.drug, p.sex FROM encounters e "
            "JOIN patients p USING (patient_id) "
            "JOIN prescriptions r USING (encounter_id) "
            "JOIN prescription_items i USING (prescription_id) "
            "WHERE e.patient_id = $1", v.patient_id)
    assert [(r["drug"], r["sex"]) for r in rows] == [("Amlodipine", "female")]


async def test_the_database_refuses_the_wrong_sex(dbs):
    """AT-54 / SRS-DBA-06: enforced by the database, whatever the application does."""
    v = visit()
    await _send(dbs.clinical, "patient_information", v,
                _api2(v, demographics={"sex": "male"}))
    async with dbs.cli.acquire() as conn:
        encounter = await conn.fetchval(
            "SELECT encounter_id FROM encounters WHERE patient_id = $1", v.patient_id)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO female_details (encounter_id, patient_id) VALUES ($1, $2)",
                encounter, v.patient_id)


async def test_current_and_previous_prescription(dbs):
    """AT-52, AT-53 / SRS-DBA-08, -09: every visit kept; previous is strictly before."""
    store = dbs.clinical
    patient = visit().patient_id
    days = ["2026-06-02", "2026-08-01", "2026-09-13"]
    for n, day in enumerate(days):
        v = Visit(patient_id=patient, doctor_id="DR0042", cmed_hospital_id="CMED-DHOLPUR",
                  start_time=f"{day}T10:00:00+06:00", visit_date=day)
        await _send(store, "patient_information", v, _api2(v, demographics={"sex": "female"}))
        await _send(store, "prescription", v, {"items": [{"drug": f"Drug{n}"}]})
    # A second visit the same day, still in progress: no prescription yet.
    today = Visit(patient_id=patient, doctor_id="DR0042", cmed_hospital_id="CMED-DHOLPUR",
                  start_time="2026-09-13T15:00:00+06:00", visit_date="2026-09-13")
    await _send(store, "patient_information", today, _api2(today, demographics={"sex": "female"}))

    current = await store.prescription_for(patient, which="current", actor="tests")
    previous = await store.prescription_for(patient, which="previous", actor="tests")
    assert current is None                       # the visit in progress has none yet
    assert previous["raw_json"] and "Drug2" in previous["raw_json"]
    async with dbs.cli.acquire() as conn:
        kept = await conn.fetchval(
            "SELECT count(*) FROM prescriptions r JOIN encounters e USING (encounter_id) "
            "WHERE e.patient_id = $1", patient)
        reads = await conn.fetchval(
            "SELECT count(*) FROM clinical_access_log WHERE patient_id = $1", patient)
    assert (kept, reads) == (3, 2)


async def test_previous_visit_from_api2_is_kept(dbs):
    v = visit()
    await _send(dbs.clinical, "patient_information", v, _api2(
        v, demographics={"sex": "male"},
        previous_visit={"date": "2026-06-02", "diagnoses": ["Gastritis"],
                        "prescription": {"items": [{"drug": "Omeprazole"}]}}))
    previous = await dbs.clinical.prescription_for(v.patient_id, which="previous",
                                                   actor="tests")
    assert previous["source"] == "previous_visit"
    assert previous["visit_date"] == date(2026, 6, 2)


async def test_a_failed_load_is_kept_and_retried(dbs, monkeypatch):
    """SRS-CRI-04: the body is safe; the load is recorded and tried again."""
    import integrity
    v = visit()
    body = _api2(v, demographics={"sex": "female"})
    rid, _, _ = await dbs.clinical.receive(
        kind="patient_information", visit=v, hospital_id="HOSP003", body=body,
        body_sha256=integrity.sha256_bytes(integrity.canonical_json(body)))

    async def refuse(*_):
        raise RuntimeError("the database is away")
    monkeypatch.setattr(dbs.clinical, "_load_patient_information", refuse)
    assert await dbs.clinical.load(rid) is False
    async with dbs.cli.acquire() as conn:
        row = await conn.fetchrow("SELECT loaded_at, load_error FROM intake_records "
                                  "WHERE id = $1", rid)
    assert row["loaded_at"] is None and row["load_error"]
    monkeypatch.undo()
    assert await dbs.clinical.load_pending() >= 1
    async with dbs.cli.acquire() as conn:
        row = await conn.fetchrow("SELECT loaded_at, load_error FROM intake_records "
                                  "WHERE id = $1", rid)
    assert row["loaded_at"] is not None and row["load_error"] is None


@pytest.mark.parametrize("first,then", [("female", "male"), ("male", "female")])
async def test_a_visit_sent_with_the_other_sex_is_filed_as_sent(dbs, first, then):
    """2 Jan 2027: three visits were never filed because CMED changed the patient's sex."""
    a = visit()
    b = Visit(patient_id=a.patient_id, doctor_id=a.doctor_id,
              cmed_hospital_id=a.cmed_hospital_id,
              start_time="2026-12-13T15:00:00+06:00", visit_date="2026-12-13")
    await _send(dbs.clinical, "patient_information", a, _api2(a, demographics={"sex": first}))
    await _send(dbs.clinical, "patient_information", b,
                _api2(b, demographics={"sex": then}, paramedic={"notes": "second"}))
    async with dbs.cli.acquire() as conn:
        waiting = await conn.fetchval("SELECT count(*) FROM intake_records WHERE patient_id = $1 "
                                      "AND loaded_at IS NULL", a.patient_id)
        saved = await conn.fetchval("SELECT sex FROM patients WHERE patient_id = $1",
                                    a.patient_id)
        sent = [r["sex"] for r in await conn.fetch(
            "SELECT d.sex FROM encounters e JOIN encounter_demographics d USING (encounter_id) "
            "WHERE e.patient_id = $1 ORDER BY e.patient_information_id", a.patient_id)]
        vitals = await conn.fetchval(
            "SELECT count(*) FROM encounters e JOIN paramedic_observations o USING (encounter_id) "
            "WHERE e.patient_id = $1 AND o.notes = 'second'", a.patient_id)
        details = {s: await conn.fetchval(f"SELECT count(*) FROM {s}_details WHERE "
                                          "patient_id = $1", a.patient_id)
                   for s in ("female", "male")}
    assert (waiting, saved, sent, vitals) == (0, first, [first, then], 1)
    assert details == {first: 1, then: 0}


async def test_a_sex_not_known_before_is_filled_in(dbs):
    a = visit()
    await _send(dbs.clinical, "patient_information", a, _api2(a, demographics={}))
    await _send(dbs.clinical, "patient_information", a, _api2(a, demographics={"sex": "male"}))
    await _send(dbs.clinical, "patient_information", a,
                _api2(a, demographics={"name": "Y"}))
    async with dbs.cli.acquire() as conn:
        assert await conn.fetchval("SELECT sex FROM patients WHERE patient_id = $1",
                                   a.patient_id) == "male"


async def test_refusal_erases_the_visit_and_the_patient(dbs):
    """SRS-CNS-04."""
    v = visit()
    await _send(dbs.clinical, "patient_information", v, _api2(v, demographics={"name": "X"}))
    await _send(dbs.clinical, "prescription", v, {"items": [{"drug": "A"}]})
    assert await dbs.clinical.erase_visit(v) == 2
    async with dbs.cli.acquire() as conn:
        left = await conn.fetchval(
            "SELECT (SELECT count(*) FROM patients WHERE patient_id = $1)"
            " + (SELECT count(*) FROM encounters WHERE patient_id = $1)"
            " + (SELECT count(*) FROM intake_records WHERE patient_id = $1)", v.patient_id)
    assert left == 0


async def test_linking_by_the_shared_file_name(dbs):
    v = visit()
    await _send(dbs.clinical, "patient_information", v, _api2(v, demographics={}))
    assert await dbs.clinical.link_session(v, session_id="01S", file_stem="P_D_H_1_2_3",
                                           hospital_id="HOSP003")
    async with dbs.cli.acquire() as conn:
        assert await conn.fetchval("SELECT file_stem FROM encounters WHERE patient_id = $1",
                                   v.patient_id) == "P_D_H_1_2_3"


async def test_the_access_log_cannot_be_edited(dbs):
    """SRS-DBA-18."""
    await dbs.clinical.log_access(actor="tests", action="read", patient_id="P1")
    async with dbs.cli.acquire() as conn:
        with pytest.raises(asyncpg.RaiseError):
            await conn.execute("UPDATE clinical_access_log SET actor = 'someone else'")
        with pytest.raises(asyncpg.RaiseError):
            await conn.execute("DELETE FROM clinical_access_log")


# ============================================================
# The v3 endpoints end to end on PostgreSQL
# ============================================================

async def _linked_session(dbs, device, v):
    """A recording opened under a grant, with CMED's API 2 stored and matched."""
    repo = dbs.repo
    sid = await a_session(repo, device)
    now = datetime.now(timezone.utc)
    jti = f"jti-{sid}"
    await repo.create_authorisation(jti=jti, device_id=device["device_id"],
                                    hospital_id="HOSP003", visit=v, expires_at=now)
    await repo.link_authorisation(jti, sid)
    rid, _, _ = await _send(dbs.clinical, "patient_information", v,
                            _api2(v, demographics={"name": "Linked", "sex": "female"}))
    notice = await repo.record_notice(v, hospital_id="HOSP003", clinical_record_id=rid)
    await repo.claim_notice(notice, jti)
    await repo.set_session_confirmation(sid, "confirmed", grant_jti=jti)
    return sid


def _server(dbs):
    removed = []
    api_v2.ctx.repo, api_v2.ctx.clinical = dbs.repo, dbs.clinical
    api_v2.ctx.minio = SimpleNamespace(bucket="b", client=SimpleNamespace(
        remove_object=lambda b, k: removed.append(k)))
    # The copy store, as the server sees it: it hands out one address to put an
    # object, and answers what it holds. Whatever is asked for is held here.
    api_v2.ctx.copy = SimpleNamespace(
        bucket="copies",
        get_presigned_upload_url=lambda key, expires: f"https://copies/put/{key}",
        client=SimpleNamespace(stat_object=lambda bucket, key: SimpleNamespace(
            size=900_000, etag="ab" * 16)))
    api_v2.ctx.copy_json = None
    return removed


def _unserve():
    api_v2.ctx.repo = api_v2.ctx.clinical = api_v2.ctx.minio = api_v2.ctx.copy = None
    api_v2.ctx.copy_json = None


async def test_refusal_endpoint_on_postgres(dbs):
    """AT-03, server side, with the real audit chain."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PREFUSE1")
    sid = await _linked_session(dbs, device, v)
    _server(dbs)
    try:
        result = await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid),
                                             device=device)
        assert result["status"] == "refused"
        session = await dbs.repo.get_session(sid)
        assert (session["confirmation"], session["patient_id"]) == ("refused", "REDACTED")
        assert (await dbs.repo.refusal(sid))["completed_at"] is not None
        assert await dbs.repo.refused_visit(v.digest())
        async with dbs.rec.acquire() as conn:
            notices = await conn.fetchval(
                "SELECT count(*) FROM confirmation_notices WHERE patient_id = $1", v.patient_id)
            audit = await conn.fetchval(
                "SELECT detail::text FROM audit_log WHERE session_id = $1 "
                "AND event_type = 'session.refused'", sid)
        async with dbs.cli.acquire() as conn:
            clinical_left = await conn.fetchval(
                "SELECT count(*) FROM intake_records WHERE patient_id = $1", v.patient_id)
        assert (notices, clinical_left) == (0, 0)
        assert audit and "PREFUSE1" not in audit          # SRS-CNS-06
    finally:
        _unserve()


async def test_a_refused_recording_has_ended_and_no_alert_calls_it_running(dbs, monkeypatch):
    """18 Nov: refused at 17:10, yet "still running (150 min)" in Telegram for hours."""
    import collectors
    import watchers
    sent = []

    async def fake_mail(to, subject, text):
        sent.append(subject)
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    device = await enrolled_device(dbs.repo)
    sid = await _linked_session(dbs, device, visit(patient_id="PREFUSE18"))
    _server(dbs)
    try:
        await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid), device=device)
        async with dbs.rec.acquire() as conn:
            session = await conn.fetchrow("SELECT opened_at, closed_at, close_reason "
                                          "FROM sessions WHERE session_id = $1", sid)
            assert session["closed_at"] is not None
            assert session["close_reason"] == "doctor_stopped:patient_did_not_consent"
            # Even opened two hours ago, it is not "running 60 min".
            await conn.execute("UPDATE sessions SET opened_at = now() - interval '2 hours' "
                               "WHERE session_id = $1", sid)
            await collectors.Notifier().recordings_too_long(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event_key = $1", f"long:{sid}")
            # A "running too long" chain begun before the refusal ends, and says why.
            state, how = await watchers._still_wrong(
                conn, "long", {"session_id": sid, "device_id": device["device_id"],
                               "created_at": session["opened_at"]},
                datetime.now(timezone.utc))
            assert state == "ended" and "did not consent" in how
            # Its audio still coming in, so only the refusal keeps it quiet.
            await _audio(conn, sid, minutes_ago=1)
            # A refused one still open from before 18 Nov (migration 046 ends it).
            await conn.execute("UPDATE sessions SET closed_at = NULL, close_reason = NULL "
                               "WHERE session_id = $1", sid)
            await collectors.Notifier().recordings_too_long(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event_key = $1", f"long:{sid}")
    finally:
        _unserve()
    assert not any("PREFUSE18" in x for x in sent)


async def _audio(conn, sid, minutes_ago, seq=1):
    """A piece of `sid` whose audio ended that long ago."""
    digest = os.urandom(32)
    await conn.execute("""
        INSERT INTO chain_entries (session_id, entry_no, entry_type, payload, payload_sha256,
                                   prev_hash, entry_hash, device_signature, occurred_at)
        VALUES ($1, $2, 'segment', '{}', $3, $3, $3, $3, now()) ON CONFLICT DO NOTHING
    """, sid, seq, digest)
    await conn.execute("""
        INSERT INTO segments (session_id, seq_no, entry_no, object_key, sha256, bytes,
                              duration_seconds, state, captured_end_at)
        VALUES ($1, $2, $2, $3, $4, 100, 60.0, 'committed',
                now() - make_interval(mins => $5))
    """, sid, seq, f"audio/{sid}/seg_{seq:05d}.wav", digest, minutes_ago)


async def test_a_recording_is_running_only_while_its_audio_comes_in(dbs, monkeypatch):
    """25 Dec: "running 60 min" at 21:30 and 21:55, from Mirpur PCs off since 20:57."""
    import collectors
    import watchers
    device = await enrolled_device(dbs.repo)
    sid = await _linked_session(dbs, device, visit(patient_id="PLONG25"))
    told = []

    async def notify(conn, **kw):
        told.append(kw["event_key"])

    monkeypatch.setattr(collectors, "notify", notify)
    first = {"session_id": sid, "device_id": device["device_id"],
             "created_at": datetime.now(timezone.utc)}
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET opened_at = now() - interval '65 minutes' "
                           "WHERE session_id = $1", sid)
        check = collectors.Notifier().recordings_too_long
        # No audio at all, then audio that ended 40 minutes ago: the PC is off.
        await check(conn)
        await _audio(conn, sid, minutes_ago=40)
        await check(conn)
        assert f"long:{sid}" not in told
        state, how = await watchers._still_wrong(conn, "long", first,
                                                 datetime.now(timezone.utc))
        assert state == "ended" and "audio ended at" in how
        # The PC comes back and the same recording goes on: now it is told.
        await _audio(conn, sid, minutes_ago=1, seq=2)
        await check(conn)
        assert f"long:{sid}" in told
        state, how = await watchers._still_wrong(conn, "long", first,
                                                 datetime.now(timezone.utc))
        assert state == "still" and "still running" in how


async def test_closing_names_the_recording_and_links_the_visit(dbs):
    """SRS-SES-05, SRS-DBA-21, SRS-DBA-25."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PNAME1")
    sid = await _linked_session(dbs, device, v)
    opened = datetime(2026, 9, 13, 4, 14, 32, tzinfo=timezone.utc)      # 10:14:32 Dhaka
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET patient_id = $2, opened_at = $3, "
                           "closed_at = $4 WHERE session_id = $1",
                           sid, v.patient_id, opened, opened + timedelta(minutes=14, seconds=15))
    _server(dbs)
    try:
        stem = await api_v2._record_file_name(sid)
    finally:
        _unserve()
    assert stem == "PNAME1_DR0042_HOSP003_101432_102847_20260913"
    async with dbs.rec.acquire() as conn:
        row = await conn.fetchrow("SELECT file_stem, local_start, local_end FROM sessions "
                                  "WHERE session_id = $1", sid)
    async with dbs.cli.acquire() as conn:
        encounter = await conn.fetchrow(
            "SELECT file_stem, session_id FROM encounters WHERE patient_id = $1 "
            "AND source = 'live'", v.patient_id)
    assert (row["file_stem"], str(row["local_start"]), str(row["local_end"])) == (
        stem, "10:14:32", "10:28:47")
    assert (encounter["file_stem"], encounter["session_id"]) == (stem, sid)


async def test_the_archive_list_runs_and_skips_unconfirmed(dbs):
    """The archive worker's query, with the confirmed-only filter (SRS §5.6)."""
    pending = await dbs.repo.pending_archive(10)
    assert all(p.get("session_id") for p in pending)


# ============================================================
# The cloud copy (SRS-ARC-08..13)
# ============================================================

async def _archived(dbs, device, v, *, stem):
    """A confirmed recording, closed and archived."""
    sid = await _linked_session(dbs, device, v)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET patient_id = $2, closed_at = now(), "
                           "file_stem = $3 WHERE session_id = $1",
                           sid, v.patient_id, stem)
    await dbs.repo.mark_archived(sid, relpath=f"HOSP003/DR0042/2026-09-13/{stem}/{stem}.wav",
                                 sha256=b"\x11" * 32, byte_length=1_500_044)
    return sid


async def test_an_archived_recording_waits_for_its_copy(dbs):
    """SRS-ARC-08: archived is not finished; the pieces wait for the copy."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PCOPY1")
    stem = "PCOPY1_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)

    waiting = await dbs.repo.pending_copy(10)
    assert sid in [w["session_id"] for w in waiting]
    assert next(w for w in waiting if w["session_id"] == sid)["file_stem"] == stem

    key = f"copies/HOSP003/DR0042/2026-09-13/{stem}.v1.wav.enc"
    assert await dbs.repo.next_copy_version(sid, "audio") == 1
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="audio", object_key=key, version=1,
        byte_length=900_000, sha256=b"\x22" * 32, plain_sha256=b"\x33" * 32)
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="json", object_key=key.replace("wav.enc", "json.enc"), version=1,
        byte_length=2048, sha256=b"\x44" * 32, plain_sha256=b"\x55" * 32)
    await dbs.repo.mark_copied(sid)
    await dbs.repo.mark_segments_deleted(sid)

    assert sid not in [w["session_id"] for w in await dbs.repo.pending_copy(10)]
    copies = await dbs.repo.copies_for(sid)
    assert [c["kind"] for c in copies] == ["audio", "json"]
    assert bytes(copies[0]["sha256"]) == b"\x22" * 32
    assert all(c["verified_at"] is not None for c in copies)
    session = await dbs.repo.get_session(sid)
    assert session["copied_at"] is not None


async def test_the_same_object_recorded_twice_is_one_row(dbs):
    """AT-65: the retry after an interrupted run completes."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PCOPY2")
    stem = "PCOPY2_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)
    key = f"copies/{stem}.v1.wav.enc"

    first = await dbs.repo.record_cloud_copy(
        session_id=sid, kind="audio", object_key=key, version=1, byte_length=900_000,
        sha256=b"\x22" * 32, plain_sha256=None)
    again = await dbs.repo.record_cloud_copy(
        session_id=sid, kind="audio", object_key=key, version=1, byte_length=900_000,
        sha256=b"\x22" * 32, plain_sha256=b"\x33" * 32)
    assert first == again
    assert len(await dbs.repo.copies_for(sid)) == 1


async def test_a_late_prescription_marks_the_json_and_a_new_version_follows(dbs):
    """SRS-ARC-13: the JSON is written again; earlier objects are kept."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PCOPY3")
    stem = "PCOPY3_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="json", object_key=f"copies/{stem}.v1.json.enc", version=1,
        byte_length=2048, sha256=b"\x44" * 32, plain_sha256=None)

    found = await dbs.repo.session_for_visit(v)
    assert found["session_id"] == sid and found["archived_at"] is not None
    assert await dbs.repo.mark_json_stale(sid)
    assert sid in [p["session_id"] for p in await dbs.repo.pending_json(10)]

    assert await dbs.repo.next_copy_version(sid, "json") == 2
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="json", object_key=f"copies/{stem}.v2.json.enc", version=2,
        byte_length=2500, sha256=b"\x66" * 32, plain_sha256=None)
    await dbs.repo.clear_json_stale(sid)

    assert await dbs.repo.pending_json(10) == []
    assert [c["version"] for c in await dbs.repo.copies_for(sid)] == [1, 2]


async def test_a_pc_whose_key_lives_in_its_tpm_can_enrol(dbs):
    """021: a 65-byte P-256 key (0x04 X Y) enrols; anything else is still refused."""
    import asyncpg
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    repo = dbs.repo
    await repo.upsert_hospital("HOSP003", "Dholpur", "Asia/Dhaka")
    point = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint)
    token = await repo.create_enrollment_token(hospital_id="HOSP003", doctor_id="",
                                               created_by="tests")
    enrolled = await repo.enroll_device(token=token, tpm_pubkey=point, machine_name="PC",
                                        os_version="", app_version="3.6.0",
                                        protocol_version=2)
    device = await repo.device_by_token(enrolled["device_token"])
    assert bytes(device["tpm_pubkey"]) == point

    for bad in (b"" * 33, b"" + point[1:]):
        token = await repo.create_enrollment_token(hospital_id="HOSP003", doctor_id="",
                                                   created_by="tests")
        with pytest.raises(asyncpg.CheckViolationError):
            await repo.enroll_device(token=token, tpm_pubkey=bad, machine_name="PC",
                                     os_version="", app_version="3.6.0",
                                     protocol_version=2)


async def test_what_keeps_a_rogue_pc_out_of_the_dataset_runs_on_postgres(dbs):
    """The three queries behind the dataset gate, on the real schema."""
    repo = dbs.repo
    first = await enrolled_device(repo)
    second = await enrolled_device(repo)
    v = visit(patient_id="PROGUE1")
    sid = await _linked_session(dbs, first, v)

    # One consultation, two PCs asking for it: both are named.
    now = datetime.now(timezone.utc)
    assert await repo.visit_devices(v, hospital_id="HOSP003") == [str(first["device_id"])]
    await repo.create_authorisation(jti="rogue-1", device_id=second["device_id"],
                                    hospital_id="HOSP003", visit=v, expires_at=now)
    assert sorted(await repo.visit_devices(v, hospital_id="HOSP003")) == sorted(
        [str(first["device_id"]), str(second["device_id"])])

    # A clinic's records attach only to that clinic's recordings.
    assert (await repo.session_for_visit(v, "HOSP003"))["session_id"] == sid
    assert await repo.session_for_visit(v, "HOSP999") is None

    # Every recording reaches the server; only a confirmed one is joined into a
    # WAV on its disk. One still waiting stays as its pieces in the cloud.
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET closed_at = now() WHERE session_id = $1", sid)
    held = await a_session(repo, first)
    digest = os.urandom(32)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET closed_at = now(), confirmation = "
                           "'unconfirmed' WHERE session_id = $1", held)
        # One uploaded piece: the archive takes only recordings with audio.
        await conn.execute("""
            INSERT INTO chain_entries (session_id, entry_no, entry_type, payload,
                                       payload_sha256, prev_hash, entry_hash,
                                       device_signature, occurred_at)
            VALUES ($1, 1, 'segment', '{}', $2, $2, $2, $2, now())
        """, held, digest)
        await conn.execute("""
            INSERT INTO segments (session_id, seq_no, entry_no, object_key, sha256,
                                  bytes, duration_seconds, state)
            VALUES ($1, 1, 1, $2, $3, 100, 1.0, 'committed')
        """, held, f"audio/{held}/seg_00001.wav", digest)
    assert held not in {p["session_id"] for p in await repo.pending_archive(50)}

    # CMED confirms it, however late: now it is joined and archived.
    await repo.set_session_confirmation(held, "confirmed")
    assert held in {p["session_id"] for p in await repo.pending_archive(50)}
    await repo.mark_archived(held, relpath="x/held.wav", sha256=b"\x11" * 32,
                             byte_length=44)

    # A PC revoked as untrusted: its recordings not yet archived are held.
    # Already archived (held, above) stays as it is, marked; the rest is held.
    assert await repo.quarantine_device_sessions(first["device_id"], "untrusted") >= 1
    assert (await repo.get_session(sid))["status"] == "quarantined"
    assert (await repo.get_session(held))["status"] == "archived"
    assert sid not in {p["session_id"] for p in await repo.pending_archive(50)}

    # Leave the shared day as it was for the dashboard's counts.
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET status = 'closed', quarantine_reason = NULL "
                           "WHERE device_id = $1", first["device_id"])


async def test_a_recording_never_archived_is_never_waiting_for_a_copy(dbs):
    """SRS-ARC-16: unconfirmed and refused recordings have nothing to copy."""
    device = await enrolled_device(dbs.repo)
    open_only = await a_session(dbs.repo, device)
    assert open_only not in [w["session_id"] for w in await dbs.repo.pending_copy(50)]


async def test_the_json_document_is_what_cmed_holds_about_the_visit(dbs):
    """§8.8, SRS-CRI-05: the file that travels with the audio."""
    v = visit(patient_id="PJSON1")
    earlier = visit(patient_id="PJSON1", start_time="2026-06-02T09:00:00+06:00",
                    visit_date="2026-06-02")
    await _send(dbs.clinical, "patient_information", earlier,
                _api2(earlier, demographics={"name": "Ayesha Rahman", "sex": "female"}))
    await _send(dbs.clinical, "prescription", earlier,
                {"issued_at": "2026-06-02T09:20:00+06:00", "diagnoses": ["Gastritis"],
                 "items": [{"drug": "Omeprazole", "dose": "20 mg"}]})
    await _send(dbs.clinical, "patient_information", v, _api2(
        v, demographics={"name": "Ayesha Rahman", "sex": "female", "age_years": 34},
        paramedic={"blood_pressure": "120/80", "pulse_bpm": 78, "blood_sugar": 6.1}))
    await _send(dbs.clinical, "prescription", v,
                {"issued_at": "2026-09-13T10:26:11+06:00", "diagnoses": ["Hypertension"],
                 "investigations": ["ECG"], "follow_up": "2026-10-13",
                 "items": [{"drug": "Amlodipine", "dose": "5 mg", "frequency": "1+0+0"},
                           {"drug": "Aspirin"}]})

    document = await dbs.clinical.json_document(v, actor="archive-worker")

    assert document["patient"]["full_name"] == "Ayesha Rahman"
    assert document["patient"]["sex"] == "female"
    assert document["patient"]["age_years"] == 34
    assert document["visit"]["start_time"] == v.start_time
    assert document["paramedic"]["blood_pressure"] == "120/80"
    assert document["paramedic"]["pulse_bpm"] == 78
    assert document["paramedic"]["other"] == {"blood_sugar": 6.1}      # OD-16
    assert [i["drug"] for i in document["prescription"]["items"]] == ["Amlodipine",
                                                                      "Aspirin"]
    assert document["prescription"]["diagnoses"] == ["Hypertension"]
    assert document["prescription"]["follow_up_date"] == "2026-10-13"
    assert document["previous_visit"]["date"] == "2026-06-02"
    assert [i["drug"] for i in document["previous_visit"]["prescription"]["items"]] \
        == ["Omeprazole"]
    # Read, and recorded as read (SRS-DBA-19).
    async with dbs.cli.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM clinical_access_log WHERE patient_id = $1 "
            "AND action = 'read_visit_json'", v.patient_id) == 1


async def test_the_document_carries_the_latest_prescription_only(dbs):
    v = visit(patient_id="PJSON2")
    await _send(dbs.clinical, "patient_information", v,
                _api2(v, demographics={"name": "Kamal", "sex": "male"}))
    rx = {"issued_at": "2026-09-13T10:26:11+06:00", "items": [{"drug": "First"}]}
    await _send(dbs.clinical, "prescription", v, rx)
    await _send(dbs.clinical, "prescription", v, dict(rx, items=[{"drug": "Second"}]))

    document = await dbs.clinical.json_document(v, actor="archive-worker")
    assert document["prescription"]["version"] == 2
    assert [i["drug"] for i in document["prescription"]["items"]] == ["Second"]
    assert document["previous_visit"] is None


async def test_a_visit_cmed_never_described_gives_an_empty_document(dbs):
    assert await dbs.clinical.json_document(visit(patient_id="PJSON3"),
                                            actor="archive-worker") == {}


async def test_the_server_assembles_the_file_beside_the_audio(dbs):
    """The whole §8.8 document, both halves, through the endpoint."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PJSON4")
    stem = "PJSON4_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)
    await _send(dbs.clinical, "prescription", v,
                {"issued_at": "2026-09-13T10:26:11+06:00",
                 "items": [{"drug": "Amlodipine"}]})
    _server(dbs)
    try:
        document = await api_v2.archive_clinical_document(sid)
    finally:
        _unserve()

    assert document["file_stem"] == stem
    assert document["patient"]["patient_id"] == "PJSON4"
    assert document["recording"]["session_id"] == sid
    assert document["recording"]["confirmation"] == "confirmed"
    assert document["recording"]["audio_sha256"] == ("11" * 32)
    assert document["prescription"]["items"][0]["drug"] == "Amlodipine"


async def test_the_sweep_notices_a_copy_that_never_happened(dbs):
    """SRS-ARC-10, SRS-ARC-14: a step failing every pass becomes visible."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PSTUCK1")
    stem = "PSTUCK1_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET archived_at = now() - interval '2 days' "
                           "WHERE session_id = $1", sid)

    assert sid in [r["session_id"] for r in await dbs.repo.copies_overdue(hours=24)]
    _server(dbs)
    try:
        result = await api_v2.maintenance_sweep()
    finally:
        _unserve()
    assert result["copies_overdue"] >= 1
    async with dbs.rec.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM integrity_alerts WHERE session_id = $1 "
            "AND alert_type = 'cloud_copy_overdue'", sid) == 1

    # Once copied, it stops being reported.
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="audio", object_key=f"copies/{stem}.v9.wav.enc", version=9,
        byte_length=1, sha256=bytes.fromhex("77") * 32, plain_sha256=None)
    await dbs.repo.mark_copied(sid)
    assert sid not in [r["session_id"] for r in await dbs.repo.copies_overdue(hours=24)]


async def test_the_copy_endpoints_run_on_postgres(dbs):
    """/archive/copy/authorize and /complete against the real tables."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PCOPY9")
    stem = "PCOPY9_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)
    digest = bytes.fromhex("99") * 32
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            INSERT INTO chain_entries (session_id, entry_no, entry_type, payload,
                                       payload_sha256, prev_hash, entry_hash,
                                       device_signature, occurred_at)
            VALUES ($1, 1, 'segment', '{}', $2, $2, $2, $2, now())
        """, sid, digest)
        await conn.execute("""
            INSERT INTO segments (session_id, seq_no, entry_no, object_key, sha256,
                                  bytes, duration_seconds, state)
            VALUES ($1, 1, 1, $2, $3, 100, 1.0, 'archived')
        """, sid, f"audio/{sid}/seg_00001.wav", digest)
    # 'archived': the piece is in the archive file, as /archive/complete marks
    # it. Only such pieces leave the bucket after the copy.

    removed = _server(dbs)
    try:
        place = await api_v2.archive_copy_authorize(
            api_v2.CopyAuthorizeRequest(session_id=sid, kind="audio"))
        assert place["object_key"].endswith(f"{stem}.v1.wav.enc")
        result = await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
            session_id=sid, copies=[{
                "kind": "audio", "object_key": place["object_key"], "version": 1,
                "bytes": 900_000, "sha256": "cd" * 32, "plain_sha256": "ef" * 32,
                "md5": "ab" * 16}]))
    finally:
        _unserve()

    assert result["status"] == "copied"
    assert removed == [f"audio/{sid}/seg_00001.wav"]
    session = await dbs.repo.get_session(sid)
    assert session["copied_at"] is not None and session["segments_deleted_at"] is not None
    async with dbs.rec.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM audit_log WHERE session_id = $1 "
            "AND event_type = 'session.copied'", sid) == 1


# ============================================================
# The operational dashboard (§8.9)
# ============================================================

async def _a_days_work(dbs, device, day, tag):
    """
    A day's recordings in every state the dashboard reports.

    The day is deliberately not today: every test shares one database, and
    sessions opened by other tests are filed under the real date.
    """
    made = {}
    for n, (suffix, state) in enumerate([
        ("1", "confirmed"), ("2", "confirmed"), ("3", "pending"),
        ("4", "unconfirmed"), ("5", "legacy"),
    ]):
        patient = f"{tag}{suffix}"
        sid = await a_session(dbs.repo, device)
        async with dbs.rec.acquire() as conn:
            await conn.execute("""
                UPDATE sessions
                   SET patient_id = $2, confirmation = $3, session_date = $4,
                       doctor_id = $5, total_duration_seconds = $6,
                       closed_at = now(), segment_count = 3
                 WHERE session_id = $1
            """, sid, patient, state, day,
                 "DR0042" if n % 2 == 0 else "DR0099", 900 + n * 60)
        made[patient] = sid
    return made


async def test_the_dashboard_counts_a_day(dbs):
    """SRS-DSH-01, -08: volume and confirmation, by clinic and doctor."""
    device = await enrolled_device(dbs.repo)
    await _a_days_work(dbs, device, date(2027, 3, 1), "PDASH")
    _server(dbs)
    try:
        result = await dashboard.summary(from_date="2027-03-01", to_date="2027-03-01")
    finally:
        _unserve()

    volume = result["volume"]
    assert volume["total_recordings"] == 5
    assert volume["total_hours"] > 1.2
    assert {d["doctor_id"] for d in volume["by_doctor"]} == {"DR0042", "DR0099"}
    assert result["confirmation"]["totals"]["confirmed"] == 2
    assert result["confirmation"]["totals"]["unconfirmed"] == 1
    assert result["volume"]["by_clinic"][0]["hospital_id"] == "HOSP003"


async def test_a_refused_consultation_is_not_counted_as_work(dbs):
    """SRS-CNS-06: it was erased; it is not part of the day's volume."""
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET confirmation = 'refused', "
                           "session_date = $2, total_duration_seconds = 600 "
                           "WHERE session_id = $1", sid, date(2027, 3, 6))
    _server(dbs)
    try:
        result = await dashboard.summary(from_date="2027-03-06", to_date="2027-03-06")
    finally:
        _unserve()
    assert result["volume"]["total_recordings"] == 0
    assert result["confirmation"]["totals"]["refused"] == 1


async def test_the_dashboard_shows_what_went_wrong_and_where(dbs):
    """SRS-DSH-03: quarantines and early stops, against clinic and doctor."""
    device = await enrolled_device(dbs.repo)
    quarantined = await a_session(dbs.repo, device)
    stopped = await a_session(dbs.repo, device)
    # The two ordinary ends - the next patient, the consultation finished
    # (the doctor's Stop, or the counselling time after the prescription) -
    # are not "stopped early"; the patient leaving the room is.
    normal = [await a_session(dbs.repo, device), await a_session(dbs.repo, device),
              await a_session(dbs.repo, device)]
    # Today, because an alert is stamped when it is raised: the dashboard
    # shows the alerts of the days it is asked about.
    day = datetime.now(timezone.utc).date()
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET session_date = $2, "
                           "quarantine_reason = 'chain_broken' WHERE session_id = $1",
                           quarantined, day)
        await conn.execute("UPDATE sessions SET session_date = $2, "
                           "close_reason = 'doctor_stopped:patient_left' WHERE session_id = $1",
                           stopped, day)
        for sid, reason in zip(normal, ("superseded_by_new_patient", "counselling_limit",
                                        "doctor_stopped")):
            await conn.execute("UPDATE sessions SET session_date = $2, close_reason = $3 "
                               "WHERE session_id = $1", sid, day, reason)
    await dbs.repo.raise_alert(alert_type="dashboard_test_alert", severity="warning",
                               session_id=stopped, detail={})
    _server(dbs)
    try:
        result = await dashboard.summary(from_date=day.isoformat(),
                                         to_date=day.isoformat())
    finally:
        _unserve()

    integrity = result["integrity"]
    assert integrity["quarantined_total"] == 1
    assert integrity["quarantined"][0]["quarantine_reason"] == "chain_broken"
    # Other tests' refusals the same day count too (a refusal is stopped early),
    # so look for ours and for the absence of the ordinary ends.
    reasons = {r["close_reason"] for r in integrity["stopped_early"]}
    assert "doctor_stopped:patient_left" in reasons
    assert not reasons & {"superseded_by_new_patient", "counselling_limit", "doctor_stopped"}
    assert any(a["alert_type"] == "dashboard_test_alert" for a in integrity["alerts"])


async def test_the_dashboard_shows_every_room(dbs):
    """SRS-DSH-04: heard from, holding audio, or silent."""
    device = await enrolled_device(dbs.repo)
    await dbs.repo.touch_device(device["device_id"], spool_bytes=42 * 1024 ** 2,
                                pending_segments=4)
    _server(dbs)
    try:
        result = await dashboard.summary()
    finally:
        _unserve()

    rooms = result["recorders"]
    assert rooms["enrolled"] >= 1
    mine = next(r for r in rooms["rooms"] if r["device_id"] == str(device["device_id"]))
    assert (mine["pending_segments"], mine["spool_mb"]) == (4, 42.0)
    assert mine["silent"] is False
    assert mine["key"] in ("tpm", "software")             # 3.9.2: shown per PC


async def test_a_recorder_not_heard_from_is_called_silent(dbs):
    device = await enrolled_device(dbs.repo)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE devices SET last_seen_at = now() - interval '2 hours' "
                           "WHERE device_id = $1", device["device_id"])
    _server(dbs)
    try:
        result = await dashboard.summary()
    finally:
        _unserve()
    mine = next(r for r in result["recorders"]["rooms"]
                if r["device_id"] == str(device["device_id"]))
    assert mine["silent"] is True
    assert result["recorders"]["silent"] >= 1


async def test_the_dashboard_matches_recordings_against_cmed(dbs):
    """SRS-DSH-05: a recording with no record, and a record with no recording."""
    device = await enrolled_device(dbs.repo)
    waiting = await a_session(dbs.repo, device)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET confirmation = 'pending', "
                           "session_date = $2 WHERE session_id = $1",
                           waiting, date(2027, 3, 5))
    orphan = visit(patient_id="PORPHAN", visit_date="2027-03-05")
    notice = await dbs.repo.record_notice(orphan, hospital_id="HOSP003",
                                          clinical_record_id=1)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE confirmation_notices SET received_at = "
                           "now() - interval '30 minutes' WHERE id = $1", notice)
    _server(dbs)
    try:
        result = await dashboard.summary(from_date="2027-03-05", to_date="2027-03-05")
    finally:
        _unserve()

    matching = result["reconciliation"]
    assert matching["recordings_without_a_record"] == 1
    assert matching["records_without_a_recording"] == 1


async def test_the_dashboard_shows_what_is_not_yet_safe_in_two_places(dbs):
    """SRS-DSH-09: copies outstanding, old pieces, and the last restore test."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PSAFE1")
    await _archived(dbs, device, v, stem="PSAFE1_DR0042_HOSP003_101432_102847_20260913")
    _server(dbs)
    try:
        before = await dashboard.summary()
        await dashboard.record_restore_test({"by": "tester", "result": "passed",
                                             "what": "one day from the copy store"})
        after = await dashboard.summary()
    finally:
        _unserve()

    assert before["copies"]["recordings_without_a_cloud_copy"] >= 1
    assert before["copies"]["last_restore_test"]["at"] is None
    assert after["copies"]["last_restore_test"]["at"] is not None
    assert after["copies"]["last_restore_test"]["detail"]["result"] == "passed"


async def test_every_count_opens_into_its_rows(dbs):
    """SRS-DSH-07, SRS-DSH-02: clinic, doctor, date, patient - and the recording."""
    device = await enrolled_device(dbs.repo)
    made = await _a_days_work(dbs, device, date(2027, 3, 2), "PROWS")
    _server(dbs)
    try:
        unconfirmed = await dashboard.recordings(
            from_date="2027-03-02", to_date="2027-03-02", state="unconfirmed")
        one_doctor = await dashboard.recordings(
            from_date="2027-03-02", to_date="2027-03-02", doctor_id="DR0099")
        one_patient = await dashboard.recordings(
            from_date="2027-03-02", to_date="2027-03-02", patient_id="PROWS1")
    finally:
        _unserve()

    assert [r["patient_id"] for r in unconfirmed["recordings"]] == ["PROWS4"]
    assert {r["doctor_id"] for r in one_doctor["recordings"]} == {"DR0099"}
    assert one_patient["recordings"][0]["session_id"] == made["PROWS1"]


async def test_the_dashboard_finds_a_recording_by_part_of_its_name(dbs):
    """SRS-DBA-24: search part of a file name."""
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device)
    stem = "PFIND9_DR0042_HOSP003_101432_102847_20270304"
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET file_stem = $2, session_date = $3 "
                           "WHERE session_id = $1", sid, stem, date(2027, 3, 4))
    _server(dbs)
    try:
        found = await dashboard.recordings(from_date="2027-03-04", to_date="2027-03-04",
                                           search="102847")
    finally:
        _unserve()
    assert [r["session_id"] for r in found["recordings"]] == [sid]


async def test_the_dashboard_never_reaches_the_clinical_database(dbs):
    """SRS-DSH-06: it holds no credential for it, and asks it nothing."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id="PNAME9")
    await _send(dbs.clinical, "patient_information", v,
                _api2(v, demographics={"name": "Should Not Appear", "sex": "female"}))
    sid = await _linked_session(dbs, device, v)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET patient_id = $2, session_date = $3 "
                           "WHERE session_id = $1", sid, v.patient_id, date(2027, 3, 3))
    _server(dbs)
    try:
        api_v2.ctx.clinical = None              # the dashboard must not need it
        result = await dashboard.summary(from_date="2027-03-03", to_date="2027-03-03")
        rows = await dashboard.recordings(from_date="2027-03-03", to_date="2027-03-03")
    finally:
        _unserve()

    assert "Should Not Appear" not in json.dumps(result)
    assert "Should Not Appear" not in json.dumps(rows, default=str)
    assert rows["recordings"][0]["patient_id"] == "PNAME9"   # the number, not a name


async def test_the_dashboard_page_is_one_file_with_no_build_step(dbs):
    _server(dbs)
    try:
        page = await dashboard.page()
    finally:
        _unserve()
    body = page.body.decode("utf-8")
    assert "<title>AIMScribe" in body
    assert "src=" not in body.replace('src="', "")        # nothing fetched from a CDN
    assert "localStorage.setItem" not in body              # the key is never stored


async def test_the_same_piece_committed_twice_at_once_is_a_duplicate(dbs):
    """
    Two retries of one piece, racing.

    A recorder retries a commit whose reply it never saw. If the original is
    still in flight, both find nothing stored and both insert; the loser used
    to get a unique-violation 500, and the recorder retried it for ever.
    Found by the 14-room simulation (SRS-REC-13).
    """
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device)
    digest = bytes.fromhex("5a") * 32

    def commit(entry_no: int):
        from integrity import ChainEntry
        entry = ChainEntry(entry_no=entry_no, entry_type="segment", payload={"n": 1},
                           payload_sha256=digest, prev_hash=None, entry_hash=digest,
                           signature=digest)
        return dbs.repo.commit_segment(
            session_id=sid, seq_no=1, entry=entry,
            object_key=f"audio/{sid}/seg_00001.wav", byte_length=1000,
            duration_seconds=30.0, sha256=digest, rms_mean=100.0,
            captured_start_at=datetime.now(timezone.utc),
            captured_end_at=datetime.now(timezone.utc), is_final=False)

    first, second = await asyncio.gather(commit(1), commit(2), return_exceptions=True)
    outcomes = {first, second}
    assert not any(isinstance(o, Exception) for o in (first, second)), (first, second)
    assert outcomes == {"stored", "duplicate"}

    # And a different piece claiming the same place is still a conflict.
    other = bytes.fromhex("77") * 32
    from integrity import ChainEntry
    entry = ChainEntry(entry_no=3, entry_type="segment", payload={"n": 1},
                       payload_sha256=other, prev_hash=None, entry_hash=other,
                       signature=other)
    assert await dbs.repo.commit_segment(
        session_id=sid, seq_no=1, entry=entry, object_key="audio/other.wav",
        byte_length=10, duration_seconds=1.0, sha256=other, rms_mean=1.0,
        captured_start_at=datetime.now(timezone.utc),
        captured_end_at=datetime.now(timezone.utc), is_final=False) == "conflict"


async def test_the_viewer_sorts_recordings_by_day_and_clinic(dbs):
    """023: a day's count per clinic, and the files behind every problem."""
    device = await enrolled_device(dbs.repo)
    # In the past: the grid of quiet days runs up to today.
    day = date(2026, 1, 15)
    fine, corrupt, short, odd_end = [await a_session(dbs.repo, device) for _ in range(4)]
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            UPDATE sessions
               SET session_date = $2, status = 'archived', confirmation = 'confirmed',
                   closed_at = now(), archived_at = now(), copied_at = now(),
                   chain_verified_at = now(), archive_relpath = session_id || '.wav',
                   archive_sha256 = $3, archive_bytes = 1000000,
                   total_duration_seconds = 600, close_reason = 'doctor_stopped'
             WHERE session_id = ANY($1::text[])
        """, [fine, corrupt, short, odd_end], day, b"" * 32)
        await conn.execute("UPDATE sessions SET status = 'quarantined', "
                           "quarantine_reason = 'segment hash mismatch on arrival' "
                           "WHERE session_id = $1", corrupt)
        await conn.execute("UPDATE sessions SET total_duration_seconds = 2 "
                           "WHERE session_id = $1", short)
        await conn.execute("UPDATE sessions SET close_reason = 'tray_stop' "
                           "WHERE session_id = $1", odd_end)

        problems = {r["internal_key"]: r for r in await conn.fetch(
            "SELECT * FROM v_audio_problems WHERE day = $1 AND hospital_id = 'HOSP003'", day)}
        daily = await conn.fetchrow(
            "SELECT * FROM v_audio_daily WHERE day = $1 AND hospital_id = 'HOSP003'", day)
        quiet = await conn.fetchval(
            "SELECT recordings FROM v_audio_daily WHERE day = $1 AND hospital_id = 'HOSP003'",
            day + timedelta(days=1))
        # Every way a consultation normally ends, none of them a problem.
        for reason in api_v2.NORMAL_CLOSE_REASONS:
            await conn.execute("UPDATE sessions SET close_reason = $2 WHERE session_id = $1",
                               fine, reason)
            assert not await conn.fetchval(
                "SELECT count(*) FROM v_audio_problems WHERE internal_key = $1", fine), reason

    assert set(problems) == {corrupt, short, odd_end}
    assert problems[corrupt]["severity"] == "critical"
    assert "segment hash mismatch" in problems[corrupt]["problems"]
    assert problems[short]["problems"] == "under 5 seconds of audio"
    assert problems[odd_end]["problems"] == "ended abnormally: tray_stop"
    assert (daily["recordings"], daily["wav_saved"], daily["in_cloud"]) == (4, 4, 4)
    assert (daily["corrupted"], daily["critical"], daily["need_attention"]) == (1, 1, 3)
    # A clinic that recorded nothing that day is listed, with a zero.
    assert quiet == 0


async def test_the_viewer_names_each_pc_and_its_requests(dbs):
    """024: a nonce reads as a PC at a clinic, and a replay is still refused."""
    device = await enrolled_device(dbs.repo)
    assert await dbs.repo.use_device_nonce(device["device_id"], "nonce-viewer-1")
    assert not await dbs.repo.use_device_nonce(device["device_id"], "nonce-viewer-1")

    async with dbs.rec.acquire() as conn:
        pc = await conn.fetchrow("SELECT * FROM v_devices WHERE device_id = $1",
                                 device["device_id"])
        request = await conn.fetchrow(
            "SELECT * FROM v_device_requests WHERE nonce = 'nonce-viewer-1'")
        # A nonce from no PC the database knows is refused by the database itself.
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute("INSERT INTO device_nonces (device_id, nonce) "
                               "VALUES (gen_random_uuid(), 'nonce-from-nowhere')")
        described = await conn.fetchval("SELECT obj_description('device_nonces'::regclass)")

    assert (pc["hospital_id"], pc["machine_name"]) == ("HOSP003", "PC")
    assert pc["state"] == "enrolled, never heard from"
    assert pc["signed_requests_15min"] == 1
    assert (request["hospital_id"], request["machine_name"]) == ("HOSP003", "PC")
    assert "v_device_requests" in described


# ============================================================
# 025: only what CMED confirms is kept; PCs that register themselves
# ============================================================

def _p256():
    """A P-256 key, as a TPM holds one: the raw point, and r||s signatures."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)

    def sign(message: bytes) -> bytes:
        r, s = decode_dss_signature(key.sign(message, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return public, sign


def _registration(cmed_code="CMED-DHOLPUR", *, key=None, at=None, machine="CLINIC-PC"):
    import base64
    import time
    import integrity
    public, sign = key or _p256()
    stamp = int(time.time() if at is None else at)
    proof = sign(integrity.registration_proof_message(cmed_code, public, stamp))
    return api_v2.RegisterRequest(
        device_pubkey=public.hex(),
        key_proof=base64.urlsafe_b64encode(proof).rstrip(b"=").decode(),
        cmed_hospital_id=cmed_code, timestamp=stamp, machine_name=machine,
        app_version="3.7.0")


def _caller(address="203.0.113.7"):
    return SimpleNamespace(client=SimpleNamespace(host=address), headers={})


def _refusal(reply):
    """A _coded() refusal as (status, code)."""
    return reply.status_code, json.loads(reply.body)["code"]


async def test_a_pc_registers_itself_and_cmed_confirming_two_visits_approves_it(dbs):
    """025: no token; pending until CMED's server confirms two of its recordings."""
    import integrity
    await enrolled_device(dbs.repo)                       # HOSP003 <- CMED-DHOLPUR
    key = _p256()
    _server(dbs)
    try:
        reply = await api_v2.register_device(_registration(key=key), _caller())
        assert reply["approval"] == "pending"
        assert reply["device_id"] == str(integrity.device_id_for_key(key[0]))
        assert reply["hospital_id"] == "HOSP003"
        pc = await dbs.repo.device_by_token(reply["device_token"])
        assert pc["approval"] == "pending"

        first = await a_session(dbs.repo, pc)
        second = await a_session(dbs.repo, pc)
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE sessions SET confirmation = 'confirmed' "
                               "WHERE session_id = $1", first)
            after_one = await conn.fetchval(
                "SELECT approval FROM devices WHERE device_id = $1", pc["device_id"])
            await conn.execute("UPDATE sessions SET confirmation = 'confirmed' "
                               "WHERE session_id = $1", second)
            after_two = await conn.fetchrow(
                "SELECT approval, approved_by FROM devices WHERE device_id = $1",
                pc["device_id"])
        assert after_one == "pending"
        assert (after_two["approval"], after_two["approved_by"]) == ("approved", "cmed")

        await api_v2._settle_unconfirmed()                 # the sweep writes the audit entry
        async with dbs.rec.acquire() as conn:
            audited = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE device_id = $1 "
                "AND event_type = 'device.approved'", pc["device_id"])
        assert audited == 1
    finally:
        _unserve()


def _ed25519():
    """A software key, as a PC without a usable TPM holds one (3.9.2)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    return (key.public_key().public_bytes(serialization.Encoding.Raw,
                                          serialization.PublicFormat.Raw), key.sign)


async def test_a_pc_without_a_tpm_chip_registers_with_its_software_key(dbs):
    """17 Nov: no BIOS at a clinic. Pending like any PC; a forged proof still fails."""
    await enrolled_device(dbs.repo)
    _server(dbs)
    try:
        key = _ed25519()
        joined = await api_v2.register_device(_registration(key=key), _caller())
        assert joined["approval"] == "pending" and "device_token" in joined
        async with dbs.rec.acquire() as conn:
            stored = await conn.fetchval("SELECT tpm_pubkey FROM devices WHERE device_id = $1",
                                         joined["device_id"])
        assert len(bytes(stored)) == 32

        forged = _registration(key=_ed25519())
        forged.device_pubkey = _ed25519()[0].hex()          # proof made with another key
        assert _refusal(await api_v2.register_device(forged, _caller()))             == (401, "KEY_PROOF_INVALID")
    finally:
        _unserve()


async def test_what_an_outsider_cannot_register(dbs, monkeypatch):
    """025: a wrong clinic, a key it does not hold, an old proof, too many at once."""
    import time
    await enrolled_device(dbs.repo)
    _server(dbs)
    try:
        assert _refusal(await api_v2.register_device(
            _registration("NOT-A-CLINIC"), _caller())) == (403, "UNKNOWN_CLINIC")

        forged = _registration()
        forged.device_pubkey = _p256()[0].hex()            # proof made with another key
        assert _refusal(await api_v2.register_device(forged, _caller())) \
            == (401, "KEY_PROOF_INVALID")

        assert _refusal(await api_v2.register_device(
            _registration(at=time.time() - 3600), _caller())) == (401, "CLOCK")

        # Asked again before it was ever heard from: a new token. After: refused,
        # so a registration seen on the wire cannot take a working PC's token.
        key = _p256()
        first = await api_v2.register_device(_registration(key=key), _caller())
        again = await api_v2.register_device(_registration(key=key), _caller())
        assert again["device_id"] == first["device_id"]
        assert again["device_token"] != first["device_token"]
        await dbs.repo.touch_device(first["device_id"])
        assert _refusal(await api_v2.register_device(_registration(key=key), _caller())) \
            == (409, "ALREADY_REGISTERED")

        async with dbs.rec.acquire() as conn:
            pending = await conn.fetchval(
                "SELECT count(*) FROM devices WHERE hospital_id = 'HOSP003' "
                "AND approval = 'pending' AND revoked_at IS NULL")
        monkeypatch.setenv("AIMS_PENDING_DEVICES_PER_CLINIC", str(pending + 1))
        assert "device_token" in await api_v2.register_device(_registration(), _caller())
        assert _refusal(await api_v2.register_device(_registration(), _caller())) \
            == (429, "TOO_MANY_PENDING")

        monkeypatch.setenv("AIMS_SELF_REGISTRATION", "off")
        assert _refusal(await api_v2.register_device(_registration(), _caller())) \
            == (403, "SELF_REGISTRATION_OFF")
    finally:
        _unserve()


async def test_a_pending_pc_uploads_only_its_allowance(dbs, monkeypatch):
    """025: an outsider who registers can never put more than this on the server."""
    await enrolled_device(dbs.repo)
    _server(dbs)
    api_v2.ctx.minio.get_presigned_upload_url = lambda key, expires: f"https://put/{key}"
    monkeypatch.setenv("AIMS_PENDING_UPLOAD_MB", "1")
    try:
        reply = await api_v2.register_device(_registration(), _caller())
        pc = await dbs.repo.device_by_token(reply["device_token"])
        sid = await a_session(dbs.repo, pc)
        small = await api_v2.authorize_segment(
            api_v2.AuthorizeRequest(session_id=sid, seq_no=1, bytes=500_000,
                                    sha256="a" * 64), device=pc)
        assert "upload_url" in small
        large = await api_v2.authorize_segment(
            api_v2.AuthorizeRequest(session_id=sid, seq_no=2, bytes=2 * 1024 * 1024,
                                    sha256="b" * 64), device=pc)
        assert _refusal(large) == (429, "AWAITING_APPROVAL")
        assert large.headers["Retry-After"] == "300"
    finally:
        _unserve()


async def test_only_what_cmed_confirms_is_kept_and_an_outage_erases_nothing(dbs):
    """025: erased on its date unless confirmed - but never while CMED is silent."""
    from datetime import timedelta as days_ago
    device = await enrolled_device(dbs.repo)
    await dbs.repo.upsert_hospital("HOSPERASE", "Erase clinic", "Asia/Dhaka")
    old = days_ago(days=8)
    waiting = await a_session(dbs.repo, device, opened_ago=old)
    kept = await a_session(dbs.repo, device, opened_ago=old)
    held = await a_session(dbs.repo, device, opened_ago=old)
    young = await a_session(dbs.repo, device, opened_ago=days_ago(days=1))
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            UPDATE sessions SET hospital_id = 'HOSPERASE', confirmation = 'unconfirmed',
                   patient_id = 'PERASE1'
             WHERE session_id = ANY($1::text[])
        """, [waiting, kept, held, young])
        await conn.execute("UPDATE sessions SET legal_hold = true WHERE session_id = $1", held)
    _server(dbs)
    try:
        # CMED has never been heard from for this clinic: an outage, nothing goes.
        await api_v2._settle_unconfirmed()
        async with dbs.rec.acquire() as conn:
            assert await conn.fetchval(
                "SELECT confirmation FROM sessions WHERE session_id = $1", waiting) \
                == "unconfirmed"
            silent = await conn.fetchval(
                "SELECT detail->>'count' FROM integrity_alerts "
                "WHERE alert_type = 'erase_held_cmed_silent' "
                "AND detail->>'hospital_id' = 'HOSPERASE'")
        assert silent == "2"            # both still waiting then

        # CMED is talking again; one of them is confirmed just in time.
        await dbs.repo.cmed_heard_from("HOSPERASE")
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE sessions SET confirmation = 'confirmed' "
                               "WHERE session_id = $1", kept)
        await api_v2._settle_unconfirmed()

        async with dbs.rec.acquire() as conn:
            rows = {r["session_id"]: r for r in await conn.fetch(
                "SELECT session_id, confirmation, patient_id, erase_after FROM sessions "
                "WHERE session_id = ANY($1::text[])", [waiting, kept, held, young])}
            audited = await conn.fetchval(
                "SELECT detail->>'reason' FROM audit_log WHERE session_id = $1 "
                "AND event_type = 'session.expired'", waiting)
        assert (rows[waiting]["confirmation"], rows[waiting]["patient_id"]) \
            == ("expired", "REDACTED")
        assert rows[kept]["confirmation"] == "confirmed"
        assert rows[kept]["erase_after"] is None              # cleared by the database
        assert rows[held]["confirmation"] == "unconfirmed"    # a legal hold is never erased
        assert rows[young]["confirmation"] == "unconfirmed"
        assert rows[young]["erase_after"] is not None         # its date is set, and shown
        assert audited == "not confirmed by CMED"
    finally:
        _unserve()


async def test_a_clinic_whose_recordings_would_mostly_be_erased_stops_until_an_admin_looks(
        dbs, monkeypatch):
    """030: the circuit breaker - a confirmation fault must not erase a clinic's week."""
    from datetime import timedelta as days_ago
    device = await enrolled_device(dbs.repo)
    await dbs.repo.upsert_hospital("HOSPBRK", "Breaker clinic", "Asia/Dhaka")
    await dbs.repo.cmed_heard_from("HOSPBRK")                 # not an outage
    old = days_ago(days=8)
    lost = [await a_session(dbs.repo, device, opened_ago=old) for _ in range(25)]
    fine = [await a_session(dbs.repo, device, opened_ago=old) for _ in range(5)]
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET hospital_id = 'HOSPBRK', confirmation = 'unconfirmed' "
                           "WHERE session_id = ANY($1::text[])", lost)
        await conn.execute("UPDATE sessions SET hospital_id = 'HOSPBRK', confirmation = 'confirmed' "
                           "WHERE session_id = ANY($1::text[])", fine)

    async def states():
        async with dbs.rec.acquire() as conn:
            return {r["confirmation"] for r in await conn.fetch(
                "SELECT confirmation FROM sessions WHERE session_id = ANY($1::text[])", lost)}

    _server(dbs)
    try:
        # 25 of 30 would go: far beyond stray clicks. Nothing is erased; one critical alert.
        result = await api_v2._settle_unconfirmed()
        assert result[0] == 0 and result[4] == 1
        assert await states() == {"unconfirmed"}
        async with dbs.rec.acquire() as conn:
            alert = await conn.fetchrow(
                "SELECT severity, detail FROM integrity_alerts WHERE alert_type = 'erase_breaker' "
                "AND detail->>'hospital_id' = 'HOSPBRK'")
        assert alert["severity"] == "critical"
        assert json.loads(alert["detail"])["unconfirmed"] == 25

        # Paused altogether: nothing either, whatever the breaker says.
        monkeypatch.setenv("AIMS_ERASE_PAUSED", "true")
        await dbs.repo.release_erase("HOSPBRK", by="tests", reason="checked: strays", hours=1)
        assert (await api_v2._settle_unconfirmed())[0] == 0
        assert await states() == {"unconfirmed"}
        status = await api_v2.admin_erase_status()
        assert status["paused"] is True
        assert status["clinics"][0]["breaker"] == "released"

        # An admin has looked and released it: now they go.
        monkeypatch.delenv("AIMS_ERASE_PAUSED")
        erased = 0
        for _ in range(3):
            erased += (await api_v2._settle_unconfirmed())[0]
        assert erased == 25 and await states() == {"expired"}
    finally:
        _unserve()


async def test_a_pc_that_registers_and_never_records_is_let_go(dbs):
    """033: registered, recorded nothing for AIMS_PENDING_SILENT_DAYS (30): let go."""
    await enrolled_device(dbs.repo)
    _server(dbs)
    try:
        reply = await api_v2.register_device(_registration(), _caller())
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE devices SET enrolled_at = now() - interval '8 days' "
                               "WHERE device_id = $1::uuid", reply["device_id"])
        await api_v2._settle_unconfirmed()
        assert await dbs.repo.device_by_token(reply["device_token"]) is not None   # a week: kept
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE devices SET enrolled_at = now() - interval '31 days' "
                               "WHERE device_id = $1::uuid", reply["device_id"])
        await api_v2._settle_unconfirmed()
        async with dbs.rec.acquire() as conn:
            pc = await conn.fetchrow("SELECT approval, revoked_at FROM devices "
                                     "WHERE device_id = $1::uuid", reply["device_id"])
        assert pc["approval"] == "rejected" and pc["revoked_at"] is not None
        assert await dbs.repo.device_by_token(reply["device_token"]) is None
    finally:
        _unserve()


async def _pending_pc_with_recordings(dbs, n, *, ago_hours, confirmed=0):
    """A self-registered PC at HOSP003 with n uploaded recordings, ago_hours old."""
    import random
    from core.spool import new_ulid
    await enrolled_device(dbs.repo)
    async with dbs.rec.acquire() as conn:
        # Earlier tests' PCs would fill the clinic's pending places (the cap is 5).
        await conn.execute("UPDATE devices SET approval = 'approved' "
                           "WHERE hospital_id = 'HOSP003' AND approval = 'pending'")
    reply = await api_v2.register_device(
        _registration(), _caller(f"203.0.113.{random.randint(20, 250)}"))
    assert isinstance(reply, dict), reply.body
    opened = datetime.now(timezone.utc) - timedelta(hours=ago_hours)
    async with dbs.rec.acquire() as conn:
        for i in range(n):
            await conn.execute("""
                INSERT INTO sessions (session_id, patient_id, doctor_id, hospital_id, device_id,
                                      protocol_version, status, session_date, opened_at,
                                      segment_count, confirmation)
                VALUES ($1, 'P1', 'DR0042', 'HOSP003', $2::uuid, 2, 'closed', $3, $4, 3, $5)
            """, new_ulid(), reply["device_id"], opened.date(), opened + timedelta(minutes=i),
                "confirmed" if i < confirmed else "unconfirmed")
    return reply


async def _cmed_heard(dbs, ago_hours):
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE hospitals SET cmed_last_message_at = now() - "
                           "make_interval(hours => $1) WHERE hospital_id = 'HOSP003'", ago_hours)


async def _approval(dbs, device_id):
    async with dbs.rec.acquire() as conn:
        return await conn.fetchrow("SELECT approval, revoked_at, blocked_at FROM devices "
                                   "WHERE device_id = $1::uuid", device_id)


async def test_an_outage_never_blocks_a_new_pc(dbs):
    """033: CMED not heard from since the recordings: no evidence, nothing judged."""
    _server(dbs)
    try:
        pc = await _pending_pc_with_recordings(dbs, 5, ago_hours=48)
        await _cmed_heard(dbs, 60)                      # last heard before they were made
        await api_v2._settle_unconfirmed()
        assert (await _approval(dbs, pc["device_id"]))["approval"] == "pending"
    finally:
        _unserve()


async def test_a_pc_cmed_works_for_but_never_confirms_is_blocked_and_can_be_unblocked(dbs):
    """033: CMED working for the clinic, none of the PC's 3 recordings confirmed."""
    _server(dbs)
    try:
        pc = await _pending_pc_with_recordings(dbs, 3, ago_hours=3)
        await _cmed_heard(dbs, 0)                       # CMED talking for this clinic now
        await api_v2._settle_unconfirmed()
        row = await _approval(dbs, pc["device_id"])
        assert row["approval"] == "rejected" and row["blocked_at"] is not None
        assert (await dbs.repo.device_by_token(pc["device_token"]))["revoked_at"] is not None

        await api_v2.admin_unblock_device(pc["device_id"], api_v2.DeviceDecision(
            decided_by="Tester", reason="CMED's outbox was stuck"), None)
        row = await _approval(dbs, pc["device_id"])
        assert row["approval"] == "pending" and row["revoked_at"] is None
        assert (await dbs.repo.device_by_token(pc["device_token"]))["revoked_at"] is None
        await api_v2._settle_unconfirmed()             # its old recordings are not judged again
        assert (await _approval(dbs, pc["device_id"]))["approval"] == "pending"
    finally:
        _unserve()


async def test_one_confirmed_recording_means_it_is_ours(dbs):
    _server(dbs)
    try:
        pc = await _pending_pc_with_recordings(dbs, 4, ago_hours=30, confirmed=1)
        await _cmed_heard(dbs, 0)
        await api_v2._settle_unconfirmed()
        assert (await _approval(dbs, pc["device_id"]))["approval"] == "pending"
    finally:
        _unserve()


async def test_a_clinic_recording_while_cmed_is_silent_raises_one_alert(dbs):
    _server(dbs)
    try:
        await _pending_pc_with_recordings(dbs, 2, ago_hours=0.5)
        await _cmed_heard(dbs, 5)
        async with dbs.rec.acquire() as conn:          # an earlier test's sweep may have alerted
            await conn.execute("UPDATE hospitals SET cmed_silence_alerted_at = NULL "
                               "WHERE hospital_id = 'HOSP003'")
        first = await dbs.repo.cmed_silent_clinics(window_minutes=120, min_recordings=2,
                                                    repeat_hours=6)
        again = await dbs.repo.cmed_silent_clinics(window_minutes=120, min_recordings=2,
                                                    repeat_hours=6)
        assert [c["hospital_id"] for c in first] == ["HOSP003"] and again == []
    finally:
        _unserve()


async def test_trusted_origins_are_versioned_and_signed(dbs):
    import integrity
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    repo = dbs.repo
    _server(dbs)
    key = Ed25519PrivateKey.generate()
    api_v2.ctx.signer = integrity.ReceiptSigner(key)
    try:
        start = await repo.trusted_origins_version()
        await api_v2.admin_add_trusted_origin(api_v2.TrustedOriginRequest(
            origin="https://EMR.cmed.example/", by="Tester"), None)
        v1 = await repo.trusted_origins_version()
        assert v1 > start
        bundle = await api_v2._trusted_origins_bundle()
        payload = bundle["payload"]
        # 25 Nov 2026: the version ends with this server's digit (1, the real one).
        assert "https://emr.cmed.example" in payload["origins"]
        assert payload["version"] == v1 * 10 + 1
        # A PC that has not joined yet gets the same signed list with no token,
        # and nothing when it already holds this version.
        assert (await api_v2.trusted_origins_for_new_pc(have=0))["trusted_origins"] == bundle
        assert (await api_v2.trusted_origins_for_new_pc(have=payload["version"])
                )["trusted_origins"] is None
        # A PC that holds another server's list - beta's, numbered higher - is
        # sent this server's list, numbered above it, and then holds this one.
        beta = (v1 + 5_000) * 10 + 2
        taken = (await api_v2.trusted_origins_for_new_pc(have=beta))["trusted_origins"]
        assert taken["payload"]["version"] > beta and taken["payload"]["version"] % 10 == 1
        assert taken["payload"]["origins"] == payload["origins"]
        assert (await api_v2.trusted_origins_for_new_pc(have=taken["payload"]["version"])
                )["trusted_origins"] is None
        # An older list of this server (an old PC's, before the digit) is replaced.
        assert (await api_v2.trusted_origins_for_new_pc(have=start))["trusted_origins"] == bundle
        key.public_key().verify(bytes.fromhex(bundle["signature"]), integrity.digest(
            integrity.ORIGINS_DOMAIN, integrity.canonical_json(payload)))
        with pytest.raises(Exception):
            await api_v2.admin_add_trusted_origin(api_v2.TrustedOriginRequest(
                origin="https://*.cmed.example", by="Tester"), None)
        await api_v2.admin_remove_trusted_origin(api_v2.TrustedOriginRequest(
            origin="https://emr.cmed.example", by="Tester"), None)
        assert await repo.trusted_origins_version() >= v1
        assert "https://emr.cmed.example" not in (await api_v2._trusted_origins_bundle()
                                                  )["payload"]["origins"]
    finally:
        api_v2.ctx.signer = None
        _unserve()


# ============================================================
# 026: the portal - Google sign-in, roles, and who may change what
# ============================================================

def _portal_app(dbs, monkeypatch, *, google_email, owner="owner@uiu.example"):
    """The sign-in routes and the dashboard on one app; Google's two calls stood in."""
    import httpx
    import portal
    import dashboard
    from fastapi import FastAPI

    monkeypatch.setenv("AIMS_GOOGLE_CLIENT_ID", "client-123.apps.googleusercontent.com")
    monkeypatch.setenv("AIMS_GOOGLE_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("AIMS_PUBLIC_HOST", "aims.test")
    monkeypatch.setenv("AIMS_PORTAL_OWNER_EMAIL", owner)
    monkeypatch.setenv("AIMS_ADMIN_KEY", "the-admin-key")

    async def exchange(code, verifier):
        assert len(verifier) >= 43                         # PKCE verifier sent back
        return {"id_token": "signed-by-google"}

    def verify(token, nonce):
        return {"email": google_email["value"], "email_verified": True, "name": "Test Person",
                "nonce": nonce}

    monkeypatch.setattr(portal, "_exchange", exchange)
    monkeypatch.setattr(portal, "_verify_id_token", verify)
    _server(dbs)
    app = FastAPI()
    app.include_router(portal.router)
    app.include_router(dashboard.router)
    app.include_router(api_v2.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="https://aims.test")


async def _sign_in(client, next_path="/dashboard"):
    from urllib.parse import parse_qs, urlparse
    start = await client.get(f"/auth/login?next={next_path}")
    assert start.status_code == 302
    query = parse_qs(urlparse(start.headers["location"]).query)
    assert query["code_challenge_method"] == ["S256"] and query["code_challenge"][0]
    assert query["redirect_uri"] == ["https://aims.test/auth/callback"]
    return await client.get(f"/auth/callback?state={query['state'][0]}&code=abc")


async def test_only_people_on_the_list_get_in_and_the_owner_always_does(dbs, monkeypatch):
    who = {"value": "stranger@gmail.example"}
    async with _portal_app(dbs, monkeypatch, google_email=who) as client:
        refused = await _sign_in(client)
        assert refused.status_code == 403 and "aims_portal" not in refused.cookies
        assert (await client.get("/auth/me")).status_code == 401

        who["value"] = "Owner@UIU.example"                 # Google's case, any case
        signed = await _sign_in(client, "/db/")
        assert signed.status_code == 302 and signed.headers["location"] == "/db/"
        assert "httponly" in signed.headers["set-cookie"].lower()
        assert "secure" in signed.headers["set-cookie"].lower()
        me = (await client.get("/auth/me")).json()
        assert (me["email"], me["role"]) == ("owner@uiu.example", "admin")
        assert me["audit_url"].endswith(":8444/")     # 9 Dec 2026: Dibya's audit system
    try:
        async with dbs.rec.acquire() as conn:
            refused_logged = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE event_type = 'portal.refused' "
                "AND actor_id = 'stranger@gmail.example'")
        assert refused_logged >= 1
    finally:
        _unserve()


async def test_a_researcher_looks_but_cannot_change_anything(dbs, monkeypatch):
    who = {"value": "owner@uiu.example"}
    async with _portal_app(dbs, monkeypatch, google_email=who) as client:
        await _sign_in(client)
        added = await client.post("/api/v2/admin/people",
                                  json={"email": "Researcher@uni.example", "role": "researcher"},
                                  headers={"X-AIMS-Portal": "1"})
        assert added.status_code == 200 and added.json()["email"] == "researcher@uni.example"

        # The same admin session, from another site: no X-AIMS-Portal, refused.
        forged = await client.post("/api/v2/admin/people",
                                   json={"email": "evil@x.example", "role": "admin"})
        assert forged.status_code == 403

        client.cookies.clear()
        who["value"] = "researcher@uni.example"
        await _sign_in(client)
        assert (await client.get("/api/v2/dashboard/clinics")).status_code == 200
        assert (await client.get("/api/v2/admin/people")).status_code == 403
        tried = await client.post("/api/v2/admin/people/remove",
                                  json={"email": "owner@uiu.example"},
                                  headers={"X-AIMS-Portal": "1"})
        assert tried.status_code == 403

        # The gateway's question, for the viewer and for an admin route.
        ok = await client.get("/auth/check", headers={"X-Forwarded-Uri": "/db/"})
        assert ok.status_code == 200 and ok.headers["x-portal-role"] == "researcher"
        assert (await client.get("/auth/check",
                                 headers={"X-Forwarded-Uri": "/api/v2/admin/people"})
                ).status_code == 403
    _unserve()


async def test_removing_a_person_ends_their_session_at_once(dbs, monkeypatch):
    who = {"value": "owner@uiu.example"}
    async with _portal_app(dbs, monkeypatch, google_email=who) as client:
        await _sign_in(client)
        await client.post("/api/v2/admin/people", json={"email": "leaver@uni.example",
                                                        "role": "researcher"},
                          headers={"X-AIMS-Portal": "1"})
        owner_cookie = client.cookies.get("aims_portal")
        client.cookies.clear()
        who["value"] = "leaver@uni.example"
        await _sign_in(client)
        assert (await client.get("/auth/me")).status_code == 200

        leaver_cookie = client.cookies.get("aims_portal")
        client.cookies.clear()
        client.cookies.set("aims_portal", owner_cookie, domain="aims.test")
        removed = await client.post("/api/v2/admin/people/remove",
                                    json={"email": "leaver@uni.example"},
                                    headers={"X-AIMS-Portal": "1"})
        assert removed.status_code == 200
        assert (await client.post("/api/v2/admin/people/remove",
                                  json={"email": "owner@uiu.example"},
                                  headers={"X-AIMS-Portal": "1"})).status_code == 409

        client.cookies.clear()
        client.cookies.set("aims_portal", leaver_cookie, domain="aims.test")
        assert (await client.get("/auth/me")).status_code == 401
        check = await client.get("/auth/check", headers={"X-Forwarded-Uri": "/dashboard",
                                                         "Accept": "text/html"})
        assert check.status_code == 302 and check.headers["location"].startswith("/auth/login")
    _unserve()


def test_sign_in_never_sends_anyone_to_another_site():
    import portal
    for bad in ("https://evil.example/", "//evil.example", "/\\evil", "", None, "/auth/logout"):
        assert portal.safe_next(bad) == "/dashboard"
    assert portal.safe_next("/db/?pgsql=postgres") == "/db/?pgsql=postgres"


# ============================================================
# 027: downloading a recording - decrypted by the archive worker, logged
# ============================================================

_DL_WAV = b"RIFF" + bytes(range(256)) * 40


def _download_app(dbs, monkeypatch, who, worker):
    """The portal app with downloads; the copy store and the archive worker stood in."""
    import httpx
    import downloads
    client = _portal_app(dbs, monkeypatch, google_email=who)
    client._transport.app.include_router(downloads.router)
    monkeypatch.setenv("AIMS_DECRYPT_URL", "http://archive-worker:7070")
    monkeypatch.setenv("AIMS_WORKER_KEY", "the-worker-key")
    api_v2.ctx.copy.get_presigned_download_url = \
        lambda key, expires: f"https://copies/get/{key}?expires={expires}"
    monkeypatch.setattr(downloads, "_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(worker)))
    return client


async def _copied_recording(dbs, patient, *, plain=_DL_WAV):
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id=patient)
    stem = f"{patient}_DR0042_HOSP003_101432_102847_20260913"
    sid = await _archived(dbs, device, v, stem=stem)
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="audio", object_key=f"copies/HOSP003/DR0042/2026-09-13/{stem}.v1.wav.enc",
        version=1, byte_length=len(plain) + 200, sha256=b"\x22" * 32,
        plain_sha256=hashlib.sha256(plain).digest())
    await dbs.repo.mark_copied(sid)
    return sid, stem


async def _researcher(client, who, email="researcher@uni.example", hospitals=("HOSP003",)):
    """049: a researcher downloads only the hospitals assigned to them - HOSP003,
    the test recordings' clinic, unless the test says otherwise."""
    who["value"] = "owner@uiu.example"
    await _sign_in(client)
    await client.post("/api/v2/admin/people", json={"email": email, "role": "researcher"},
                      headers={"X-AIMS-Portal": "1"})
    import portal
    async with portal._pool().acquire() as conn:          # the People page's "Looks after"
        for hid in hospitals:
            await conn.execute("""
                INSERT INTO researcher_hospitals (email, hospital_id, added_by)
                VALUES ($1, $2, 'download-test')
                ON CONFLICT (email, hospital_id) DO UPDATE SET removed_at = NULL,
                    added_by = 'download-test'
            """, email.lower(), hid)
    client.cookies.clear()
    who["value"] = email
    await _sign_in(client)


async def test_a_researcher_downloads_the_archived_wav_and_it_is_logged(dbs, monkeypatch):
    sid, stem = await _copied_recording(dbs, "PDOWN1")
    asked = []

    def worker(request):
        asked.append((request.headers.get("x-worker-key"), json.loads(request.content)))
        return httpx.Response(200, content=_DL_WAV,
                              headers={"Content-Length": str(len(_DL_WAV))})

    import httpx
    who = {"value": ""}
    async with _download_app(dbs, monkeypatch, who, worker) as client:
        await _researcher(client, who)
        got = await client.get(f"/api/v2/dashboard/recordings/{sid}/audio",
                               headers={"Sec-Fetch-Site": "same-origin"})
        assert got.status_code == 200 and got.content == _DL_WAV
        assert got.headers["content-type"] == "audio/wav"
        disposition = got.headers["content-disposition"]
        assert sid in disposition and "PDOWN1" not in disposition   # no patient id
        assert got.headers["cache-control"] == "no-store"

        # Not signed in, or started from another site: nothing.
        assert (await client.get(f"/api/v2/dashboard/recordings/{sid}/audio",
                                 headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        client.cookies.clear()
        assert (await client.get(f"/api/v2/dashboard/recordings/{sid}/audio")).status_code == 401
    try:
        key, body = asked[0]
        assert key == "the-worker-key"
        assert body["url"].startswith("https://copies/get/copies/HOSP003/")
        assert body["plain_sha256"] == hashlib.sha256(_DL_WAV).hexdigest()
        assert body["expect"] == {"session_id": sid, "kind": "audio",
                                  "stem_sha256": hashlib.sha256(stem.encode()).hexdigest()}
        async with dbs.rec.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM portal_downloads WHERE session_id = $1", sid)
            logged = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE event_type = 'recording.downloaded' "
                "AND actor_id = 'researcher@uni.example' AND session_id = $1", sid)
        assert (row["email"], row["outcome"], row["bytes"]) == (
            "researcher@uni.example", "completed", len(_DL_WAV))
        assert logged == 1
    finally:
        _unserve()


async def test_an_admin_and_a_researcher_download_the_clinical_record(dbs, monkeypatch):
    """17 Nov: the JSON CMED sent, decrypted like the audio, for the same people; logged."""
    import httpx
    record = json.dumps({"patient": "PDOWNJ", "rx": ["paracetamol"]}).encode()
    sid, stem = await _copied_recording(dbs, "PDOWNJ")
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="json",
        object_key=f"copies/HOSP003/DR0042/2026-09-13/{stem}.v1.json.enc",
        version=1, byte_length=len(record) + 200, sha256=b"3" * 32,
        plain_sha256=hashlib.sha256(record).digest())
    asked = []

    def worker(request):
        asked.append(json.loads(request.content))
        return httpx.Response(200, content=record,
                              headers={"Content-Length": str(len(record))})

    who = {"value": "owner@uiu.example"}
    async with _download_app(dbs, monkeypatch, who, worker) as client:
        await _sign_in(client)
        got = await client.get(f"/api/v2/dashboard/recordings/{sid}/record",
                               headers={"Sec-Fetch-Site": "same-origin"})
        assert got.status_code == 200 and got.content == record
        assert got.headers["content-type"].startswith("application/json")
        disposition = got.headers["content-disposition"]
        assert disposition.endswith('.json"') and "PDOWNJ" not in disposition

        await _researcher(client, who, email="reader@uni.example")
        theirs = await client.get(f"/api/v2/dashboard/recordings/{sid}/record",
                                  headers={"Sec-Fetch-Site": "same-origin"})
        assert theirs.status_code == 200 and theirs.content == record
        # Started from another site: nothing, as for the audio.
        assert (await client.get(f"/api/v2/dashboard/recordings/{sid}/record",
                                 headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    try:
        assert len(asked) == 2
        assert asked[1] == asked[0]
        assert asked[0]["expect"] == {"session_id": sid, "kind": "json",
                                      "stem_sha256": hashlib.sha256(stem.encode()).hexdigest()}
        assert asked[0]["url"].endswith(".json.enc?expires=300")
        assert asked[0]["plain_sha256"] == hashlib.sha256(record).hexdigest()
        async with dbs.rec.acquire() as conn:
            logged = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE event_type = 'recording.downloaded' "
                "AND actor_id = 'owner@uiu.example' AND session_id = $1", sid)
        assert logged == 1
        async with dbs.rec.acquire() as conn:
            theirs_logged = await conn.fetchval(
                "SELECT count(*) FROM portal_downloads WHERE session_id = $1 "
                "AND email = 'reader@uni.example' AND outcome = 'completed' "
                "AND object_key LIKE '%.json.enc'", sid)
        assert theirs_logged == 1
    finally:
        _unserve()


async def test_a_download_the_worker_refuses_or_cuts_short_is_logged_as_failed(dbs, monkeypatch):
    import httpx
    refused_sid, _ = await _copied_recording(dbs, "PDOWN2")
    short_sid, _ = await _copied_recording(dbs, "PDOWN3")

    def worker(request):
        if json.loads(request.content)["expect"]["session_id"] == refused_sid:
            return httpx.Response(409, json={"detail": "not the copy asked for"})
        return httpx.Response(200, content=_DL_WAV[:100],
                              headers={"Content-Length": str(len(_DL_WAV))})

    who = {"value": ""}
    async with _download_app(dbs, monkeypatch, who, worker) as client:
        await _researcher(client, who, "failing@uni.example")
        refused = await client.get(f"/api/v2/dashboard/recordings/{refused_sid}/audio",
                                   headers={"Accept": "text/html"})
        assert refused.status_code == 409 and "did not pass its check" in refused.text
        try:
            await client.get(f"/api/v2/dashboard/recordings/{short_sid}/audio")
        except Exception:
            pass                                   # the transport may notice the short body
    try:
        async with dbs.rec.acquire() as conn:
            rows = {r["session_id"]: r for r in await conn.fetch(
                "SELECT session_id, outcome, reason FROM portal_downloads "
                "WHERE session_id = ANY($1::text[])", [refused_sid, short_sid])}
        assert rows[refused_sid]["outcome"] == "failed"
        assert "not the copy asked for" in rows[refused_sid]["reason"]
        assert rows[short_sid]["outcome"] == "failed"
    finally:
        _unserve()


async def test_downloads_have_a_daily_limit_and_need_a_confirmed_copy(dbs, monkeypatch):
    import httpx
    sid, _ = await _copied_recording(dbs, "PDOWN4")
    bare_device = await enrolled_device(dbs.repo)
    uncopied = await _archived(dbs, bare_device, visit(patient_id="PDOWN5"),
                               stem="PDOWN5_DR0042_HOSP003_101432_102847_20260913")
    monkeypatch.setenv("AIMS_DOWNLOAD_DAILY_LIMIT", "1")

    def worker(request):
        return httpx.Response(200, content=_DL_WAV,
                              headers={"Content-Length": str(len(_DL_WAV))})

    who = {"value": ""}
    async with _download_app(dbs, monkeypatch, who, worker) as client:
        await _researcher(client, who, "limited@uni.example")
        assert (await client.get(f"/api/v2/dashboard/recordings/{uncopied}/audio")
                ).status_code == 409
        assert (await client.get(f"/api/v2/dashboard/recordings/{sid}/audio")).status_code == 200
        limited = await client.get(f"/api/v2/dashboard/recordings/{sid}/audio")
        assert limited.status_code == 429 and "limit" in limited.json()["detail"]
    _unserve()


# ============================================================
# 029: downloading in numbered batches - never a file twice, never one skipped
# ============================================================

def _wav_for(sid: str) -> bytes:
    return b"RIFF" + sid.encode("ascii") * 64


async def _bulk_recording(dbs, patient, doctor, day, minute):
    """A confirmed, copied recording by this doctor on this day, at 10:<minute>."""
    device = await enrolled_device(dbs.repo)
    v = visit(patient_id=patient, doctor_id=doctor, visit_date=day.isoformat())
    stem = f"{patient}_{doctor}_HOSP003_10{minute:02d}00_10{minute:02d}59_{day:%Y%m%d}"
    sid = await _archived(dbs, device, v, stem=stem)
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            UPDATE sessions SET session_date = $2, doctor_id = $3, local_start = $4,
                                opened_at = $5, total_duration_seconds = 600
             WHERE session_id = $1
        """, sid, day, doctor, datetime(2000, 1, 1, 10, minute).time(),
            datetime(day.year, day.month, day.day, 4, minute, tzinfo=timezone.utc))
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="audio", version=1,
        object_key=f"copies/HOSP003/{doctor}/{day.isoformat()}/{stem}.v1.wav.enc",
        byte_length=len(_wav_for(sid)) + 200, sha256=b"\x22" * 32,
        plain_sha256=hashlib.sha256(_wav_for(sid)).digest())
    await dbs.repo.mark_copied(sid)
    return sid


def _bulk_app(dbs, monkeypatch, who, worker):
    import bulk
    client = _download_app(dbs, monkeypatch, who, worker)
    client._transport.app.include_router(bulk.router)
    monkeypatch.setenv("AIMS_BULK_HOURS", "")
    return client


def _zip_of(response):
    import io
    import zipfile
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(response.content))
    assert z.testzip() is None
    rows = list(__import__("csv").DictReader(io.StringIO(z.read("manifest.csv").decode())))
    return z, rows


async def test_a_zip_of_a_list_holds_exactly_the_list_in_its_order(dbs, monkeypatch):
    """2 Jan 2027: the owner's list of problem recordings, across days and doctors."""
    import httpx
    made = [await _bulk_recording(dbs, f"PLIST{n}", doc, day, n) for n, (doc, day) in enumerate(
        [("DRLISTA", date(2026, 7, 1)), ("DRLISTB", date(2026, 7, 1)),
         ("DRLISTA", date(2026, 7, 9)), ("DRLISTB", date(2026, 7, 9))])]
    wanted = [made[3], made[0], made[2]]            # not made[1]; the newest is first
    unknown = "01ZZZZZZZZZZZZZZZZZZZZZZZZ"

    def worker(request):
        body = _wav_for(json.loads(request.content)["expect"]["session_id"])
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    who, H = {"value": ""}, {"X-AIMS-Portal": "1"}
    url = "/api/v2/dashboard/bulk/batches"
    async with _bulk_app(dbs, monkeypatch, who, worker) as client:
        await _researcher(client, who, "list@uni.example")
        body = {"hospital_id": "HOSP003", "recordings": [*wanted, unknown, wanted[0]],
                "size": 2, "contents": ["audio"]}
        got = []
        for no, expect in ((1, wanted[:2]), (2, wanted[2:])):
            batch = (await client.post(url, json=body, headers=H)).json()
            assert (batch["batch_no"], batch["files"], batch["selection_total"]) == (
                no, len(expect), 3)
            assert batch["not_available"] == [unknown]
            z, rows = _zip_of(await client.get(batch["url"]))
            assert [(r["session_id"], r["status"]) for r in rows] == [(x, "OK") for x in expect]
            got += [z.read(r["file"]) for r in rows]
        assert got == [_wav_for(x) for x in wanted]
        assert (await client.post(url, json=body, headers=H)).status_code == 409      # all there
        for bad in ([], ["x"], ["' OR 1=1 --"]):
            assert (await client.post(url, json={**body, "recordings": bad}, headers=H)
                    ).status_code == 400
        assert (await client.post(url, json={**body, "recordings": [unknown]}, headers=H)
                ).status_code == 404
        # A researcher still names one of their hospitals, and days are needed without a list.
        assert (await client.post(url, json={"recordings": wanted}, headers=H)).status_code == 403
        assert (await client.post(url, json={"hospital_id": "HOSP003"}, headers=H)
                ).status_code == 422


async def test_batches_hand_out_a_selection_without_repeats_or_gaps(dbs, monkeypatch):
    import httpx
    d1, d2 = date(2026, 8, 1), date(2026, 8, 2)
    made = [await _bulk_recording(dbs, f"PBULK{n}", doc, day, n) for n, (doc, day) in enumerate(
        [("DRBULKA", d1)] * 3 + [("DRBULKA", d2)] * 2 + [("DRBULKB", d2)] * 2)]
    short = set()

    def worker(request):
        sid = json.loads(request.content)["expect"]["session_id"]
        body = _wav_for(sid)
        if sid in short:                       # fails its check: cut short
            return httpx.Response(200, content=body[:50],
                                  headers={"Content-Length": str(len(body))})
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    monkeypatch.setenv("AIMS_BULK_BATCH_SIZE", "3")
    who = {"value": ""}
    sel = {"hospital_id": "HOSP003", "from": "2026-08-01", "to": "2026-08-02"}
    got: list = []
    async with _bulk_app(dbs, monkeypatch, who, worker) as client:
        await _researcher(client, who, "bulk@uni.example")
        H = {"X-AIMS-Portal": "1"}
        first = (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()
        assert (first["total"], first["downloaded"], first["remaining"]) == (7, 0, 7)
        assert {(d["doctor_id"], d["files"]) for d in first["doctors"]} == {
            ("DRBULKA", 5), ("DRBULKB", 2)}
        assert first["next"] == {**first["next"], "batch_no": 1, "first_no": 1, "last_no": 3}

        # Without X-AIMS-Portal (another site's form): refused.
        assert (await client.post("/api/v2/dashboard/bulk/batches", json=sel)).status_code == 403

        for expect_no, expect_files in ((1, 3), (2, 3)):
            batch = (await client.post("/api/v2/dashboard/bulk/batches",
                                       json={**sel, "size": 50}, headers=H)).json()
            assert (batch["batch_no"], batch["files"]) == (expect_no, expect_files)
            assert (await client.get(f"/api/v2/dashboard/bulk/batches/{batch['id']}/check")
                    ).json() == {"ok": True}
            z, rows = _zip_of(await client.get(batch["url"]))
            assert "README.txt" in z.namelist()
            assert all(r["status"] == "OK" for r in rows)
            for r in rows:
                assert z.read(r["file"]) == _wav_for(r["session_id"])
                # 058: the archive's own folders and names (the owner's choice, 2 Dec)
                assert r["file"].startswith("HOSP003/DRBULK") and r["file"].endswith(".v1.wav")
                assert r["folder"] + r["file"].rsplit("/", 1)[-1] == r["file"]
                assert (r["prescription"], r["transcript"], r["ner"]) == ("none yet",) * 3
                assert r["sha256"] == hashlib.sha256(_wav_for(r["session_id"])).hexdigest()
            got += [r["session_id"] for r in rows]

        middle = (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()
        assert (middle["downloaded"], middle["remaining"]) == (6, 1)
        assert middle["next"]["first_no"] == 7 and middle["next"]["batch_no"] == 3

        # The last file fails its check: the batch completes, the file does not count.
        last = (set(made) - set(got)).pop()
        short.add(last)
        batch = (await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)).json()
        z, rows = _zip_of(await client.get(batch["url"]))
        assert [(r["session_id"], r["status"]) for r in rows] == [(last, "FAILED")]
        assert (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()["remaining"] == 1

        # ... so it is in the next batch, and then the selection is done.
        short.clear()
        batch = (await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)).json()
        z, rows = _zip_of(await client.get(batch["url"]))
        assert [(r["session_id"], r["status"]) for r in rows] == [(last, "OK")]
        got.append(last)
        done = await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)
        assert done.status_code == 409 and "already have all 7" in done.json()["detail"]

        # One doctor of the same days: already all downloaded.
        one = (await client.get("/api/v2/dashboard/bulk/preview",
                                params={**sel, "doctor": "DRBULKB"})).json()
        assert (one["total"], one["remaining"]) == (2, 0)
        listed = (await client.get("/api/v2/dashboard/bulk/batches")).json()["batches"]
        assert [b["outcome"] for b in listed] == ["completed"] * 4
    _unserve()
    assert sorted(got) == sorted(made)                         # every file, once


_RX = '{"medicines": [{"name": "Napa", "dose": "500 mg"}]}'.encode("utf-8")


async def _with_prescription_and_lab(dbs, sid, *, lab: bool):
    """058: give a bulk recording CMED's prescription copy and, if asked, a finished
    lab run with its transcript and NER."""
    async with dbs.rec.acquire() as conn:
        akey = await conn.fetchval("SELECT object_key FROM cloud_copies "
                                   "WHERE session_id = $1 AND kind = 'audio'", sid)
    await dbs.repo.record_cloud_copy(
        session_id=sid, kind="json", version=1,
        object_key=akey.replace(".wav.enc", ".json.enc"), byte_length=len(_RX) + 200,
        sha256=b"\x33" * 32, plain_sha256=hashlib.sha256(_RX).digest())
    if not lab:
        return akey
    job = "lab_" + hashlib.sha256(sid.encode()).hexdigest()[:32]
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            INSERT INTO pipeline_jobs (job_id, kind, rec, session_id, copy_object_key,
                                       audio_sha256, audio_bytes, state, done_at)
            VALUES ($1, 'lab', $2, $3, $4, $5, 100, 'done', now())
        """, job, "rec_" + job[4:], sid, akey, hashlib.sha256(_wav_for(sid)).digest())
        for kind, body in (("transcript", {"language": "bn", "text": "জ্বর তিন দিন",
                                           "segments": []}),
                           ("ner", {"entities": [{"type": "symptom", "text": "জ্বর"}]})):
            await conn.execute("""
                INSERT INTO pipeline_results (job_id, kind, body, body_sha256, model,
                                              model_version)
                VALUES ($1, $2, $3::jsonb, $4, 'lab-model', '1')
            """, job, kind, json.dumps(body, ensure_ascii=False), b"\x01" * 32)
    return akey


async def test_a_batch_carries_prescription_transcript_and_ner_in_archive_folders(dbs,
                                                                                 monkeypatch):
    """058 (the Data & Lab page): each recording's folder in the ZIP holds the audio,
    CMED's prescription and the lab's transcript and NER, named as in the archive;
    a lab-finished-only selection leaves out what the lab has not done."""
    import httpx
    day = date(2026, 8, 9)
    finished = await _bulk_recording(dbs, "PLABA", "DRLABX", day, 1)
    waiting = await _bulk_recording(dbs, "PLABB", "DRLABX", day, 2)
    fkey = await _with_prescription_and_lab(dbs, finished, lab=True)
    await _with_prescription_and_lab(dbs, waiting, lab=False)
    asked = []

    def worker(request):
        expect = json.loads(request.content)["expect"]
        asked.append(expect["kind"])
        body = _RX if expect["kind"] == "json" else _wav_for(expect["session_id"])
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    who = {"value": ""}
    sel = {"hospital_id": "HOSP003", "from": day.isoformat(), "to": day.isoformat(),
           "doctors": ["DRLABX"]}
    H = {"X-AIMS-Portal": "1"}
    async with _bulk_app(dbs, monkeypatch, who, worker) as client:
        await _researcher(client, who, "lab-bulk@uni.example")
        view = (await client.get("/api/v2/dashboard/bulk/preview",
                                 params={**sel, "doctor": "DRLABX", "lab_only": "true"})).json()
        assert (view["total"], view["lab_finished"], view["with_prescription"]) == (1, 1, 1)
        assert view["selection"]["lab_only"] is True

        # Lab finished only, all four files: the one finished recording.
        batch = (await client.post("/api/v2/dashboard/bulk/batches",
                                   json={**sel, "lab_only": True}, headers=H)).json()
        assert batch["contents"] == ["audio", "prescription", "transcript", "ner"]
        assert batch["lab_only"] is True and batch["files"] == 1
        z, rows = _zip_of(await client.get(batch["url"]))
        [row] = rows
        assert row["session_id"] == finished and row["status"] == "OK"
        folder = fkey.rsplit("/", 1)[0].replace("copies/", "", 1) + "/"
        stem = fkey.rsplit("/", 1)[1][:-len(".v1.wav.enc")]
        assert row["folder"] == folder
        assert row["file"] == f"{folder}{stem}.v1.wav"
        assert row["prescription"] == f"{folder}{stem}.v1.json"
        assert row["transcript"] == f"{folder}{stem}.v1.transcript.json"
        assert row["ner"] == f"{folder}{stem}.v1.ner.json"
        assert z.read(row["file"]) == _wav_for(finished)
        assert z.read(row["prescription"]) == _RX
        assert json.loads(z.read(row["transcript"]))["text"] == "জ্বর তিন দিন"
        assert json.loads(z.read(row["ner"]))["entities"][0]["type"] == "symptom"
        assert "PLABA" in row["file"]                       # the archive's own name
        assert sorted(asked) == ["audio", "json"]

        # Every recording, prescription only: the waiting one, with no lab files.
        batch = (await client.post("/api/v2/dashboard/bulk/batches",
                                   json={**sel, "contents": ["prescription"]},
                                   headers=H)).json()
        z, rows = _zip_of(await client.get(batch["url"]))
        [row] = rows
        assert row["session_id"] == waiting and row["status"] == "OK"
        assert (row["file"], row["transcript"], row["ner"]) == ("not asked for",) * 3
        assert z.read(row["prescription"]) == _RX
        assert not any(n.endswith(".wav") for n in z.namelist())

        bad = await client.post("/api/v2/dashboard/bulk/batches",
                                json={**sel, "contents": ["photos"]}, headers=H)
        assert bad.status_code == 400
    _unserve()


async def test_the_data_and_lab_page_shows_each_step_of_a_researchers_hospital(dbs,
                                                                             monkeypatch):
    """The Data & Lab page (2 Dec 2026): each recording's steps, its archive folder,
    and whether you downloaded it; a researcher sees only their own hospitals."""
    import httpx
    import datalab
    day = date(2026, 8, 11)
    done = await _bulk_recording(dbs, "PDLA", "DRDLAB", day, 1)
    waiting = await _bulk_recording(dbs, "PDLB", "DRDLAB", day, 2)
    old = await _bulk_recording(dbs, "PDLC", "DRDLAB", day, 3)
    unconfirmed = await _bulk_recording(dbs, "PDLD", "DRDLAB", day, 4)
    fkey = await _with_prescription_and_lab(dbs, done, lab=True)
    for sid, note in ((waiting, None), (old, datalab.HELD)):
        async with dbs.rec.acquire() as conn:
            akey = await conn.fetchval("SELECT object_key FROM cloud_copies "
                                       "WHERE session_id = $1 AND kind = 'audio'", sid)
            await conn.execute("""
                INSERT INTO pipeline_jobs (job_id, kind, rec, session_id, copy_object_key,
                                           audio_sha256, last_error)
                VALUES ($1, 'lab', $2, $3, $4, $5, $6)
            """, "lab_" + hashlib.sha256(sid.encode()).hexdigest()[:32], "rec_x" + sid[:20],
                sid, akey, b"\x00" * 32, note)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET confirmation = 'unconfirmed' "
                           "WHERE session_id = $1", unconfirmed)

    def worker(request):
        body = _wav_for(json.loads(request.content)["expect"]["session_id"])
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    who = {"value": ""}
    async with _bulk_app(dbs, monkeypatch, who, worker) as client:
        client._transport.app.include_router(datalab.router)
        await _researcher(client, who, "lab-page@uni.example")
        q = {"hospital_id": "HOSP003", "from": day.isoformat(), "to": day.isoformat()}
        listed = (await client.get("/api/v2/dashboard/lab/recordings", params=q)).json()
        mine = {r["session_id"]: r for r in listed["recordings"]
                if r["doctor_id"] == "DRDLAB"}
        assert mine[done]["lab"] == "finished" and mine[done]["filed"] is False
        assert mine[done]["transcript_chars"] == len("জ্বর তিন দিন")
        assert mine[done]["ner_entities"] == 1 and mine[done]["prescription"] is True
        folder = fkey.rsplit("/", 1)[0].replace("copies/", "", 1)
        assert mine[done]["folder"].endswith("/" + folder + "/")
        assert mine[done]["visit"] == folder.rsplit("/", 1)[-1]
        assert (mine[waiting]["lab"], mine[old]["lab"]) == ("waiting", "old")
        assert mine[unconfirmed]["lab"] == "not_confirmed"
        assert not any(r["downloaded_by_you"] for r in mine.values())

        found = (await client.get("/api/v2/dashboard/lab/recordings",
                                  params={**q, "find": "PDLA"})).json()["recordings"]
        assert [r["session_id"] for r in found] == [done]
        todo = (await client.get("/api/v2/dashboard/lab/recordings",
                                 params={**q, "state": "not_mine"})).json()["recordings"]
        assert done in [r["session_id"] for r in todo]

        # Downloaded in a batch: no longer "not downloaded by you".
        H = {"X-AIMS-Portal": "1"}
        batch = (await client.post("/api/v2/dashboard/bulk/batches",
                                   json={**q, "doctors": ["DRDLAB"], "lab_only": True},
                                   headers=H)).json()
        _zip_of(await client.get(batch["url"]))
        todo = (await client.get("/api/v2/dashboard/lab/recordings",
                                 params={**q, "state": "not_mine"})).json()["recordings"]
        assert done not in [r["session_id"] for r in todo]

        summary = (await client.get("/api/v2/dashboard/lab/summary")).json()
        [h] = [h for h in summary["hospitals"] if h["hospital_id"] == "HOSP003"]
        assert h["transcribed_total"] >= 1 and h["old_waiting"] >= 1 and h["at_lab"] >= 1
        assert summary["you"]["hospitals"] == ["HOSP003"]

        other = await client.get("/api/v2/dashboard/lab/recordings",
                                 params={**q, "hospital_id": "HOSP999"})
        assert other.status_code == 403 and "Not your hospital" in other.json()["detail"]
        assert (await client.get("/api/v2/dashboard/lab/recordings",
                                 params={**q, "find": "50%"})).status_code == 400
    _unserve()


async def test_batch_hours_no_daily_limit_and_a_stopped_batch(dbs, monkeypatch):
    import httpx
    day = date(2026, 8, 5)
    made = [await _bulk_recording(dbs, f"PLIM{n}", "DRLIMIT", day, n) for n in range(4)]

    def worker(request):
        body = _wav_for(json.loads(request.content)["expect"]["session_id"])
        return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})

    sel = {"hospital_id": "HOSP003", "from": "2026-08-05", "to": "2026-08-05"}
    H = {"X-AIMS-Portal": "1"}
    who = {"value": ""}
    async with _bulk_app(dbs, monkeypatch, who, worker) as client:
        # Outside the hours: a researcher is told when they open; an admin is not held.
        now = datetime.now()
        later = (now + timedelta(hours=2)).strftime("%H:%M")
        much_later = (now + timedelta(hours=3)).strftime("%H:%M")
        monkeypatch.setenv("AIMS_BULK_HOURS", f"{later}-{much_later}")
        await _researcher(client, who, "night@uni.example")
        closed = await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)
        assert closed.status_code == 403 and "open" in closed.json()["detail"]
        assert (await client.get("/api/v2/dashboard/bulk/preview", params=sel)
                ).json()["limits"]["window"]["open"] is False

        # Any time, and no daily limit (2 Jan 2027, the owner): the old setting
        # no longer holds anyone back; batches of 2.
        monkeypatch.setenv("AIMS_BULK_HOURS", "")
        monkeypatch.setenv("AIMS_BULK_DAILY_FILES", "1")
        monkeypatch.setenv("AIMS_BULK_BATCH_SIZE", "2")
        batch = (await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)).json()
        assert batch["files"] == 2
        _zip_of(await client.get(batch["url"]))
        view = (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()
        assert view["limits"]["daily_files"] is None and view["next"]["files"] == 2

        # A batch whose download stopped part way: not running any more, and
        # its files are left for the next batch.
        stuck = (await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)).json()
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE portal_batches SET outcome = 'started', started_at = now(), "
                               "progress_at = now() WHERE id = $1", stuck["id"])
        busy = await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)
        assert busy.status_code == 409 and "downloading now" in busy.json()["detail"]
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE portal_batches SET progress_at = now() - interval '1 hour' "
                               "WHERE id = $1", stuck["id"])
        view = (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()
        assert (view["downloaded"], view["remaining"], view["running"]) == (2, 2, None)
        again = (await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)).json()
        assert again["first_no"] == 3 and again["files"] == 2
        z, rows = _zip_of(await client.get(again["url"]))
        assert sorted(r["session_id"] for r in rows) == sorted(made[2:])

        # The admin: no hours, no daily limit, and may see everyone's batches.
        monkeypatch.setenv("AIMS_BULK_HOURS", f"{later}-{much_later}")
        monkeypatch.setenv("AIMS_BULK_DAILY_FILES", "1")
        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        mine = (await client.post("/api/v2/dashboard/bulk/batches", json=sel, headers=H)).json()
        assert mine["files"] == 4                               # the admin has none yet
        _zip_of(await client.get(mine["url"]))
        everyone = (await client.get("/api/v2/dashboard/bulk/batches",
                                     params={"everyone": "true"})).json()["batches"]
        assert {"night@uni.example", "owner@uiu.example"} <= {b["email"] for b in everyone}
        # Someone else's batch is not theirs to download.
        theirs = next(b for b in everyone if b["email"] == "night@uni.example")
        assert (await client.get(theirs["url"])).status_code == 404
    _unserve()


# ============================================================
# 028: each researcher's own read-only database login
# ============================================================

ROLE_SCRIPTS = BACKEND / "scripts" / "roles"


async def _role_setup(pg):
    """What the migration runner does as the superuser on every update."""
    for uri, name in ((pg.recordings, "researcher_logins_recordings.sql"),
                      (pg.clinical, "researcher_logins_clinical.sql")):
        conn = await asyncpg.connect(uri)
        try:
            await conn.execute((ROLE_SCRIPTS / name).read_text(encoding="utf-8"))
            await conn.execute((ROLE_SCRIPTS / name).read_text(encoding="utf-8"))   # twice: safe
        finally:
            await conn.close()


def _as(uri, user, password):
    root, db = uri.rsplit("/", 1)
    host = root.split("@", 1)[1]
    return asyncpg.connect(f"postgresql://{user}:{password}@{host}/{db}")


async def test_a_researcher_gets_their_own_read_only_login(pg, dbs, monkeypatch):
    import portal
    await _role_setup(pg)
    who = {"value": "owner@uiu.example"}
    async with _portal_app(dbs, monkeypatch, google_email=who) as client:
        await _sign_in(client)
        added = (await client.post("/api/v2/admin/people",
                                   json={"email": "Dr.Analyst@uni.example", "role": "researcher"},
                                   headers={"X-AIMS-Portal": "1"})).json()
        login = added["db_login"]
        assert login["db_user"] == portal.db_user_for("dr.analyst@uni.example")
        assert login["db_user"].startswith("r_dr_analyst_")

        # Reads both databases; changes nothing; sees no sign-in secrets.
        for uri in (pg.recordings, pg.clinical):
            conn = await _as(uri, login["db_user"], login["password"])
            try:
                await conn.fetchval("SELECT count(*) FROM pg_class")
                table = "sessions" if uri == pg.recordings else "encounters"
                await conn.fetchval(f"SELECT count(*) FROM {table}")
                for right in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not await conn.fetchval(
                        "SELECT has_table_privilege(current_user, $1, $2)", table, right)
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(f"BEGIN READ WRITE; DELETE FROM {table}; COMMIT")
                await conn.execute("ROLLBACK")
                if uri == pg.recordings:
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.fetchval("SELECT count(*) FROM portal_logins")
                    with pytest.raises(asyncpg.PostgresError):
                        await conn.execute("CREATE ROLE intruder LOGIN")
            finally:
                await conn.close()

        # The gateway hands the viewer this person's login name, and only it.
        client.cookies.clear()
        who["value"] = "dr.analyst@uni.example"
        await _sign_in(client)
        check = await client.get("/auth/check", headers={"X-Forwarded-Uri": "/db/"})
        assert check.headers["x-portal-db-user"] == login["db_user"]

        # A new password: the old one stops working.
        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        again = (await client.post("/api/v2/admin/people/db-login",
                                   json={"email": "dr.analyst@uni.example"},
                                   headers={"X-AIMS-Portal": "1"})).json()
        assert again["db_user"] == login["db_user"] and again["password"] != login["password"]
        with pytest.raises(asyncpg.InvalidPasswordError):
            await _as(pg.recordings, login["db_user"], login["password"])
        (await _as(pg.recordings, again["db_user"], again["password"])).terminate()

        # Removed from the portal: the login is gone too.
        removed = await client.post("/api/v2/admin/people/remove",
                                    json={"email": "dr.analyst@uni.example"},
                                    headers={"X-AIMS-Portal": "1"})
        assert removed.status_code == 200
        with pytest.raises(asyncpg.PostgresError):
            await _as(pg.recordings, again["db_user"], again["password"])
    try:
        async with dbs.rec.acquire() as conn:
            left = await conn.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = $1",
                                       login["db_user"])
            logged = await conn.fetchval(
                "SELECT count(*) FROM audit_log WHERE event_type = 'portal.db_login_set'")
        assert left == 0 and logged >= 2
    finally:
        _unserve()


async def test_the_role_functions_make_researcher_logins_and_nothing_else(pg, dbs):
    import portal
    await _role_setup(pg)
    async with dbs.rec.acquire() as conn:
        for bad in ("aims_api", "postgres", "r_x; DROP ROLE aims_api", "R_upper"):
            with pytest.raises(asyncpg.PostgresError):
                await conn.execute("SELECT portal_db_login_set($1, $2)", bad,
                                   portal.scram_verifier("x"))
        with pytest.raises(asyncpg.PostgresError, match="verifier"):
            await conn.execute("SELECT portal_db_login_set('r_plain_abc123', 'a plain password')")
        await conn.execute("CREATE ROLE r_not_ours_000000 LOGIN")
        try:
            with pytest.raises(asyncpg.PostgresError, match="not a researcher login"):
                await conn.execute("SELECT portal_db_login_set($1, $2)", "r_not_ours_000000",
                                   portal.scram_verifier("x"))
            await conn.execute("SELECT portal_db_login_drop('r_not_ours_000000')")
            assert await conn.fetchval("SELECT rolcanlogin FROM pg_roles "
                                       "WHERE rolname = 'r_not_ours_000000'")
        finally:
            await conn.execute("DROP ROLE r_not_ours_000000")


# ============================================================
# Odd values: accepted, read the way clinics write them, never lost
# ============================================================

async def test_a_message_full_of_odd_values_still_confirms_its_recording(dbs):
    """
    The capital F, the Fahrenheit, the pounds, the "7 days": each once
    quarantined API 2 or API 3, which left the recording unconfirmed and
    eventually erased. Now accepted, read correctly, warned about.
    """
    repo = dbs.repo
    device = await enrolled_device(repo)
    key = await repo.create_cmed_key(label="cmed", created_by="tests", expires_at=None,
                                     cmed_hospital_ids=["CMED-DHOLPUR"])
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from grants import GrantIssuer
    api_v2.ctx.repo, api_v2.ctx.clinical = repo, dbs.clinical
    api_v2.ctx.grants = GrantIssuer(Ed25519PrivateKey.generate())
    sent = {}

    class Request:
        headers = {"x-cmed-key": key}

        async def body(self):
            return json.dumps(sent).encode()

    try:
        v = visit()
        five = {"patient_id": v.patient_id, "doctor_id": v.doctor_id,
                "hospital_id": v.cmed_hospital_id, "start_time": v.start_time,
                "date": v.visit_date}
        sent.update(five, demographics={"name": "Rahima", "sex": "F", "age_years": "34 years",
                                        "date_of_birth": "11/03/1992"},
                    paramedic={"weight_kg": "128 lb", "height_cm": "5.2",
                               "temperature_c": "৯৮.৬", "blood_pressure": "120/80 mmHg",
                               "spo2_percent": "98%"})          # previous_visit left out
        reply = await clinical.receive(Request(), "patient_information")
        answer = json.loads(reply.body)
        assert (reply.status_code, answer["code"]) == (202, "ACCEPTED")
        warned = {w["field"] for w in answer["warnings"]}
        assert {"demographics.sex", "paramedic.weight_kg", "paramedic.height_cm",
                "paramedic.temperature_c", "previous_visit"} <= warned

        sent.clear()
        sent.update(five, issued_at="2026-09-13 10:40:00", diagnoses="Fever",
                    items=[{"medicine": "Napa 500", "dosage": "1 tab"}, {"dose": "2 tab"}],
                    investigations=[], follow_up="৭ দিন পর")
        reply = await clinical.receive(Request(), "prescription")
        assert (reply.status_code, json.loads(reply.body)["code"]) == (202, "ACCEPTED")

        minted = await api_v2.mint_grant(five, device=device)
        assert minted["confirmation"] == "confirmed"

        async with dbs.cli.acquire() as conn:
            d = await conn.fetchrow(
                "SELECT d.sex, d.age_years, d.date_of_birth FROM encounter_demographics d "
                "JOIN encounters e USING (encounter_id) WHERE e.patient_id = $1", v.patient_id)
            o = await conn.fetchrow(
                "SELECT o.weight_kg, o.height_cm, o.temperature_c, o.systolic, o.spo2_percent,"
                " o.other FROM paramedic_observations o JOIN encounters e USING (encounter_id)"
                " WHERE e.patient_id = $1", v.patient_id)
            rx = await conn.fetchrow(
                "SELECT p.prescription_id, p.follow_up_date, p.issued_at FROM prescriptions p "
                "JOIN encounters e USING (encounter_id) WHERE e.patient_id = $1", v.patient_id)
            drugs = await conn.fetch("SELECT drug, dose FROM prescription_items "
                                     "WHERE prescription_id = $1 ORDER BY line_no",
                                     rx["prescription_id"])
            diagnoses = await conn.fetch("SELECT * FROM diagnoses WHERE prescription_id = $1",
                                         rx["prescription_id"])
            quarantined = await conn.fetchval("SELECT count(*) FROM intake_quarantine")
        assert (d["sex"], d["age_years"], str(d["date_of_birth"])) == ("female", 34, "1992-03-11")
        assert (float(o["weight_kg"]), float(o["temperature_c"]), o["systolic"],
                o["spo2_percent"]) == (58.1, 37.0, 120, 98)
        other = o["other"] if isinstance(o["other"], dict) else json.loads(o["other"])
        assert o["height_cm"] is None and other["height_cm"] == "5.2"   # not guessed, kept
        assert str(rx["follow_up_date"]) == "2026-09-20"
        assert rx["issued_at"].utcoffset() is not None
        assert [(r["drug"], r["dose"]) for r in drugs] == [("Napa 500", "1 tab")]
        assert len(diagnoses) == 1 and quarantined == 0
    finally:
        api_v2.ctx.repo = api_v2.ctx.clinical = api_v2.ctx.grants = None


async def test_api3_brings_the_doctors_findings_and_api2_keeps_no_name(dbs):
    """API 2: the paramedic's data, no name. API 3: the whole consultation."""
    repo = dbs.repo
    device = await enrolled_device(repo)
    key = await repo.create_cmed_key(label="cmed", created_by="tests", expires_at=None,
                                     cmed_hospital_ids=["CMED-DHOLPUR"])
    api_v2.ctx.repo, api_v2.ctx.clinical = repo, dbs.clinical
    sent = {}

    class Request:
        headers = {"x-cmed-key": key}

        async def body(self):
            return json.dumps(sent).encode()

    try:
        v = visit()
        five = {"patient_id": v.patient_id, "doctor_id": v.doctor_id,
                "hospital_id": v.cmed_hospital_id, "start_time": v.start_time,
                "date": v.visit_date}
        sent.update(five, demographics={"name": "Rahima", "phone": "017", "sex": "female",
                                        "date_of_birth": "1992-03-11"},
                    paramedic={"blood_pressure": "120/80"}, previous_visit=None)
        reply = json.loads((await clinical.receive(Request(), "patient_information")).body)
        assert reply["code"] == "ACCEPTED"
        assert any(w["field"] == "demographics" and "not stored" in w["note"]
                   for w in reply["warnings"])

        rx = {**five, "issued_at": "2026-09-13T10:40:00+06:00",
              "chief_complaints": [{"complaint": "Fever", "duration": "3 days"}],
              "on_examination": {"jaundice": "absent"},
              "items": [{"drug": "Napa 500"}], "diagnoses": ["Fever"], "investigations": []}
        sent.clear(); sent.update(rx)
        assert (await clinical.receive(Request(), "prescription")).status_code == 202
        # The same prescription with a corrected examination: the next version.
        sent.clear(); sent.update({**rx, "on_examination": {"jaundice": "mild"}})
        again = json.loads((await clinical.receive(Request(), "prescription")).body)
        assert (again["code"], again["version"]) == ("ACCEPTED", 2)

        async with dbs.cli.acquire() as conn:
            names = await conn.fetchrow(
                "SELECT p.full_name, p.phone, d.full_name AS shown, d.sex "
                "FROM patients p JOIN encounters e USING (patient_id) "
                "JOIN encounter_demographics d USING (encounter_id) WHERE p.patient_id = $1",
                v.patient_id)
            raw = await conn.fetchval("SELECT body::text FROM intake_records "
                                      "WHERE patient_id = $1 AND kind = 'patient_information'",
                                      v.patient_id)
            rows = await conn.fetch(
                "SELECT p.version, f.section, f.item, f.value, f.detail FROM consultation_findings f "
                "JOIN prescriptions p USING (prescription_id) JOIN encounters e USING (encounter_id) "
                "WHERE e.patient_id = $1 ORDER BY p.version, f.line_no", v.patient_id)
        assert (names["full_name"], names["phone"], names["shown"], names["sex"]) == (
            None, None, None, "female")
        assert "Rahima" not in raw and "017" not in raw          # not even in the stored message
        assert [(r["version"], r["section"], r["item"], r["value"]) for r in rows] == [
            (1, "chief_complaint", "Fever", None), (1, "on_examination", "jaundice", "absent"),
            (2, "chief_complaint", "Fever", None), (2, "on_examination", "jaundice", "mild")]
        detail = rows[0]["detail"]
        assert (json.loads(detail) if isinstance(detail, str) else detail) == {"duration": "3 days"}
    finally:
        api_v2.ctx.repo = api_v2.ctx.clinical = None


# ============================================================
# 036: data collectors - their place's hospitals only, view only, shifts, mails
# ============================================================

def _with_collectors(client):
    import bulk
    import collectors
    import downloads
    app = client._transport.app
    app.include_router(collectors.router)
    app.include_router(collectors.admin_router)
    app.include_router(downloads.router)
    app.include_router(bulk.router)
    return client


async def _two_hospitals(dbs):
    """A recording at HOSP003 on two microphones, and one at HOSP777 (another place)."""
    device = await enrolled_device(dbs.repo)
    await dbs.repo.upsert_hospital("HOSP777", "Korail", "Asia/Dhaka")
    token = await dbs.repo.create_enrollment_token(hospital_id="HOSP777", doctor_id="",
                                                   created_by="tests")
    enrolled = await dbs.repo.enroll_device(token=token, tpm_pubkey=os.urandom(32),
                                            machine_name="PC-K", os_version="",
                                            app_version="3", protocol_version=2)
    other = await dbs.repo.device_by_token(enrolled["device_token"])
    mine = await a_session(dbs.repo, device)
    theirs = await a_session(dbs.repo, other)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET hospital_id = 'HOSP777' WHERE session_id = $1",
                           theirs)
        await conn.execute("UPDATE sessions SET microphones = $2 WHERE session_id = $1", mine,
                           ["Echo Cancelling Speakerphone (J", "Microphone Array (Realtek)"])
    await dbs.repo.raise_alert(alert_type="microphone_switched", session_id=mine,
                               device_id=device["device_id"],
                               detail={"detail": "the microphone stopped"})
    return device, mine, theirs


async def _make_collector(client, who, email, hospitals=("HOSP003",)):
    """As the owner: a new place with these hospitals and a collector in it; then sign in as them."""
    import uuid as _uuid
    h = {"X-AIMS-Portal": "1"}
    client.cookies.clear()
    who["value"] = "owner@uiu.example"
    await _sign_in(client)
    made = await client.post("/api/v2/admin/places",
                             json={"name": f"Place {_uuid.uuid4().hex[:8]}"}, headers=h)
    assert made.status_code == 200, made.text
    place = made.json()["place_id"]
    for hid in hospitals:
        added = await client.post(f"/api/v2/admin/places/{place}/hospitals",
                                  json={"hospital_id": hid}, headers=h)
        assert added.status_code == 200, added.text
    person = await client.post("/api/v2/admin/people",
                               json={"email": email, "role": "collector", "place_id": place},
                               headers=h)
    assert person.status_code == 200, person.text
    client.cookies.clear()
    who["value"] = email
    await _sign_in(client)
    return place


async def test_a_collector_sees_only_their_places_hospitals(dbs, monkeypatch):
    who = {"value": "owner@uiu.example"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "seer@gmail.example")
        me = (await client.get("/auth/me")).json()
        assert me["role"] == "collector" and me["place_id"]

        listed = (await client.get("/api/v2/dashboard/recordings")).json()["recordings"]
        ids = {r["session_id"] for r in listed}
        assert mine in ids and theirs not in ids
        assert {r["hospital_id"] for r in listed} == {"HOSP003"}
        row = next(r for r in listed if r["session_id"] == mine)
        assert row["microphone"]["kind"] == "mixed"
        assert row["microphone"]["label"] == "Jabra, then PC microphone (1 switch)"
        not_jabra = (await client.get("/api/v2/dashboard/recordings",
                                      params={"state": "not_jabra"})).json()["recordings"]
        assert mine in {r["session_id"] for r in not_jabra}

        # Asking for another place's hospital by name gives nothing.
        asked = (await client.get("/api/v2/dashboard/recordings",
                                  params={"hospital_id": "HOSP777"})).json()
        assert asked["count"] == 0
        clinics = (await client.get("/api/v2/dashboard/clinics")).json()
        assert [c["hospital_id"] for c in clinics["clinics"]] == ["HOSP003"]
        assert {d["hospital_id"] for d in clinics["doctors"]} <= {"HOSP003"}
        summary = (await client.get("/api/v2/dashboard/summary")).json()
        assert {c["hospital_id"] for c in summary["volume"]["by_clinic"]} <= {"HOSP003"}
        assert {r["hospital_id"] for r in summary["recorders"]["rooms"]} == {"HOSP003"}

        # The owner still sees both.
        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        everyone = (await client.get("/api/v2/dashboard/recordings")).json()["recordings"]
        assert {mine, theirs} <= {r["session_id"] for r in everyone}
    _unserve()


async def test_a_collector_views_but_never_downloads_or_opens_the_database(dbs, monkeypatch):
    who = {"value": "owner@uiu.example"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "viewer@gmail.example")
        assert (await client.get("/auth/check", headers={"X-Forwarded-Uri": "/db/"})
                ).status_code == 403
        assert (await client.get("/auth/check",
                                 headers={"X-Forwarded-Uri": "/api/v2/dashboard/bulk/preview"})
                ).status_code == 403
        assert (await client.get("/auth/check",
                                 headers={"X-Forwarded-Uri": "/api/v2/dashboard/recordings"})
                ).status_code == 200
        assert (await client.get("/api/v2/admin/people")).status_code == 403
        assert (await client.get("/api/v2/admin/shifts.csv")).status_code == 403
        audio = await client.get(f"/api/v2/dashboard/recordings/{mine}/audio",
                                 headers={"Accept": "application/json"})
        assert audio.status_code == 403
        record = await client.get(f"/api/v2/dashboard/recordings/{mine}/record",
                                  headers={"Accept": "application/json"})
        assert record.status_code == 403
        assert (await client.get("/api/v2/dashboard/bulk/preview")).status_code == 403
        batch = await client.post("/api/v2/dashboard/bulk/batches", json={},
                                  headers={"X-AIMS-Portal": "1"})
        assert batch.status_code in (403, 422)

        # An admin cannot give a collector a database login either.
        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        login = await client.post("/api/v2/admin/people/db-login",
                                  json={"email": "viewer@gmail.example"},
                                  headers={"X-AIMS-Portal": "1"})
        assert login.status_code == 409
        # A collector without a place is refused.
        bare = await client.post("/api/v2/admin/people",
                                 json={"email": "noplace@gmail.example", "role": "collector"},
                                 headers={"X-AIMS-Portal": "1"})
        assert bare.status_code == 422
    _unserve()


async def test_shifts_are_logged_for_salaries_and_summarised(dbs, monkeypatch):
    import collectors
    sent = []

    async def fake_send(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_send)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        await _two_hospitals(dbs)
        await _make_collector(client, who, "shifter@gmail.example")
        started = await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
        assert started.status_code == 200 and started.json()["status"] == "started"
        again = await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
        assert again.json()["status"] == "already on shift"
        mine = (await client.get("/api/v2/dashboard/collector/me")).json()
        assert mine["shift"]["id"] == started.json()["shift"]["id"]
        assert mine["hospitals"] == ["HOSP003"]
        forged = await client.post("/api/v2/dashboard/collector/shift/end")
        assert forged.status_code == 403                     # no X-AIMS-Portal: refused
        ended = await client.post("/api/v2/dashboard/collector/shift/end", headers=h)
        assert ended.status_code == 200 and ended.json()["shift"]["ended_by"] == "collector"
        assert any(to == "shifter@gmail.example" and subject.startswith("Shift summary")
                   for to, subject, _ in sent)

        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        month = datetime.now(collectors.zone()).strftime("%Y-%m")
        log = await client.get(f"/api/v2/admin/shifts.csv?month={month}")
        assert log.status_code == 200
        assert log.headers["content-type"].startswith("text/csv")
        assert f"shift-log-{month}.csv" in log.headers["content-disposition"]
        text = log.content.decode("utf-8-sig")
        header, *rows = text.strip().splitlines()
        assert header == ",".join(collectors.CSV_COLUMNS)
        ours = [r for r in rows if "shifter@gmail.example" in r]
        assert len(ours) == 1 and ",collector," in ours[0]
        assert (await client.get("/api/v2/admin/shifts.csv?month=2026-13")).status_code == 400
        # Nothing was deleted: the shift row is still there.
        async with dbs.rec.acquire() as conn:
            assert await conn.fetchval("SELECT count(*) FROM collector_shifts "
                                       "WHERE email = 'shifter@gmail.example'") == 1
    _unserve()


async def test_the_collector_on_shift_is_mailed_and_an_unseen_alert_escalates(
        dbs, monkeypatch, caplog):
    import logging
    import collectors
    sent = []

    async def fake_send(to, subject, text):
        sent.append((to, subject))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_send)
    monkeypatch.setenv("AIMS_ALERT_EMAIL", "lab@uiu.example")
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        place = await _make_collector(client, who, "onduty@gmail.example")
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        # A second collector of the same place, off shift: the reserve.
        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        await client.post("/api/v2/admin/people", headers=h, json={
            "email": "reserve@gmail.example", "role": "collector", "place_id": place})

        notifier = collectors.Notifier()
        async with dbs.rec.acquire() as conn:
            await notifier.alerts(conn)                  # sets where the mailer starts
            await dbs.repo.raise_alert(
                alert_type="microphone_switched", session_id=mine, device_id=device["device_id"],
                detail={"detail": "the microphone stopped; recording continued on Microphone "
                                  "Array after about 3s",
                        "microphone": "Microphone Array (Realtek)"})
            await notifier.alerts(conn)
            unplugged = [s for s in sent if s[0] == "onduty@gmail.example"
                         and s[1].startswith("Jabra unplugged")]
            assert len(unplugged) == 1
            assert not any(s[0] == "reserve@gmail.example" for s in sent)   # someone is on shift

            # The same again within ten minutes: not mailed twice.
            before = len(sent)
            await dbs.repo.raise_alert(
                alert_type="microphone_switched", session_id=mine, device_id=device["device_id"],
                detail={"detail": "the microphone stopped", "microphone": "Microphone Array"})
            await notifier.alerts(conn)
            assert len(sent) == before

            # 22 Nov: the Jabra came back seconds later - the problem is over,
            # so 20 minutes on nobody is told it was "not seen".
            await conn.execute("""
                UPDATE collector_notifications SET created_at = now() - interval '20 minutes',
                       resolved_at = now() - interval '19 minutes',
                       resolution = 'the Jabra is back in use'
                 WHERE email = 'onduty@gmail.example' AND event = 'jabra_unplugged'
            """)
            before = len(sent)
            await notifier.escalate(conn)
            assert len(sent) == before
            assert not await conn.fetchval("SELECT count(*) FROM collector_notifications "
                                           "WHERE event = 'escalation'")

            # Still unplugged and nobody marks it seen for 20 minutes: the
            # reserve and the lab are told.
            await conn.execute("""
                UPDATE collector_notifications SET resolved_at = NULL, resolution = NULL
                 WHERE email = 'onduty@gmail.example' AND event = 'jabra_unplugged'
            """)
            await notifier.escalate(conn)
            assert any(s[0] == "reserve@gmail.example" and s[1].startswith("Not yet seen")
                       for s in sent)
            assert any(s[0] == "lab@uiu.example" for s in sent)

            # Every other round runs without an error on a real database.
            with caplog.at_level(logging.WARNING, logger="collectors"):
                await notifier.round(conn)
            assert not [r for r in caplog.records if "failed" in r.getMessage()]

        # The collector sees the mail and marks it seen.
        client.cookies.clear()
        who["value"] = "onduty@gmail.example"
        await _sign_in(client)
        notes = (await client.get("/api/v2/dashboard/collector/me")).json()["notifications"]
        mail = next(n for n in notes if n["event"] == "jabra_unplugged")
        assert mail["delivered"] is True and mail["urgent"] is True
        seen = await client.post(f"/api/v2/dashboard/collector/notifications/{mail['id']}/seen",
                                 headers=h)
        assert seen.json()["status"] == "seen"
    _unserve()


async def test_a_forgotten_shift_closes_itself_and_is_marked_auto(dbs, monkeypatch):
    import collectors

    async def fake_send(to, subject, text):
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_send)
    who = {"value": "owner@uiu.example"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        await _two_hospitals(dbs)
        place = await _make_collector(client, who, "forgetful@gmail.example")
        async with dbs.rec.acquire() as conn:
            await conn.execute("""
                INSERT INTO collector_shifts (email, place_id, shift, shift_date, started_at)
                VALUES ('forgetful@gmail.example', $1, 'other', current_date,
                        now() - interval '10 hours')
            """, place)
            await collectors.Notifier().close_forgotten_shifts(conn)
            row = await conn.fetchrow("SELECT * FROM collector_shifts "
                                      "WHERE email = 'forgetful@gmail.example'")
        assert row["ended_by"] == "auto" and row["summary_sent_at"] is not None
        assert (row["ended_at"] - row["started_at"]) == timedelta(hours=6)
    _unserve()


async def test_a_new_collector_is_invited_by_email_through_resend(dbs, monkeypatch):
    import collectors
    sent = []

    async def fake_send(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_send)
    monkeypatch.setenv("AIMS_RESEND_API_KEY", "re_test")
    monkeypatch.setenv("AIMS_COLLECTOR_MAIL_FROM", "AIMScribe <alerts@aims.example>")
    monkeypatch.delenv("AIMS_SMTP_HOST", raising=False)
    who = {"value": "owner@uiu.example"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        await _two_hospitals(dbs)
        await _make_collector(client, who, "invited@gmail.example")
        invitation = [m for m in sent if m[0] == "invited@gmail.example"]
        assert len(invitation) == 1
        assert invitation[0][1] == "You are an AIMScribe data collector"
        assert "Start my shift" in invitation[0][2] and "Place " in invitation[0][2]

        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        people = (await client.get("/api/v2/admin/people")).json()
        assert people["mail"] is True and people["mail_status"]["ready"] is True
        test = (await client.post("/api/v2/admin/mail-test", json={},
                                  headers={"X-AIMS-Portal": "1"})).json()
        assert test["sent"] is True and test["to"] == "owner@uiu.example"

        # When Resend refuses, the admin is told why instead of a silent nothing.
        async def refused(to, subject, text):
            return False, "Resend answered 403: You can only send testing emails to your own address"

        monkeypatch.setattr(collectors, "send_mail", refused)
        added = (await client.post("/api/v2/admin/people", headers={"X-AIMS-Portal": "1"},
                                   json={"email": "late@uni.example", "role": "researcher"})
                 ).json()
        assert added["invited"] is False and "403" in added["invite_error"]
    _unserve()


class _FakeTelegram:
    """Telegram's Bot API, as far as the collectors' alerts use it."""

    def __init__(self):
        self.calls = []
        self.updates = []

    async def __call__(self, method, payload, timeout=15):
        self.calls.append((method, payload))
        if method == "getMe":
            return {"username": "AIMScribeTestBot"}, None
        if method == "getUpdates":
            return [u for u in self.updates if u["update_id"] >= payload["offset"]], None
        if method == "sendMessage":
            return {"message_id": len(self.calls)}, None
        return True, None

    def sent_to(self, chat):
        return [p for m, p in self.calls if m == "sendMessage" and p["chat_id"] == chat]


async def test_a_collector_connects_telegram_and_urgent_alerts_reach_it(dbs, monkeypatch):
    import collectors
    mails = []

    async def fake_mail(to, subject, text):
        mails.append((to, subject))
        return True, None

    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "phone@gmail.example")
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        me = (await client.get("/api/v2/dashboard/collector/me")).json()
        assert me["telegram"] == {"ready": True, "linked": False, "username": None,
                                  "linked_at": None}
        link = (await client.post("/api/v2/dashboard/collector/telegram/link", headers=h)).json()
        assert link["url"].startswith("https://t.me/AIMScribeTestBot?start=")
        code = link["url"].split("start=")[1]

        notifier = collectors.Notifier()
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE collector_notifier_state SET last_id = 0 "
                               "WHERE name = 'telegram'")
            fake.updates = [
                {"update_id": 900001, "message": {"chat": {"id": 555, "type": "private"},
                                                  "from": {"username": "col_one"},
                                                  "text": f"/start {code}"}},
                # the same link pressed again: it is used up
                {"update_id": 900002, "message": {"chat": {"id": 777, "type": "private"},
                                                  "text": f"/start {code}"}}]
            await notifier.telegram_updates(conn)
            assert await conn.fetchval("SELECT chat_id FROM collector_telegram "
                                       "WHERE email = 'phone@gmail.example'") == 555
            assert fake.sent_to(555)[0]["text"].startswith("Connected: phone@gmail.example")
            assert "expired" in fake.sent_to(777)[0]["text"]
            assert await conn.fetchval("SELECT last_id FROM collector_notifier_state "
                                       "WHERE name = 'telegram'") == 900002

            # The Jabra is unplugged: the alert goes to Telegram, with a Seen button.
            await notifier.alerts(conn)
            await dbs.repo.raise_alert(
                alert_type="microphone_switched", session_id=mine, device_id=device["device_id"],
                detail={"detail": "the microphone stopped", "microphone": "Microphone Array"})
            await notifier.alerts(conn)
            alert = fake.sent_to(555)[-1]
            # 18 Nov: the first alert of a lasting problem is its card.
            assert alert["text"].startswith("\U0001F534 Jabra off")
            button = alert["reply_markup"]["inline_keyboard"][0][0]
            assert button["callback_data"].startswith("seen:")
            note = await conn.fetchrow("SELECT * FROM collector_notifications WHERE id = $1",
                                       int(button["callback_data"][5:]))
            assert (note["email"], note["event"]) == ("phone@gmail.example", "jabra_unplugged")
            assert note["delivered"] and note["channel"] == "telegram"
            assert not [m for m in mails if m[0] == "phone@gmail.example"]   # not mailed too

            # Someone else's chat cannot mark it; the collector's Seen does.
            fake.updates = [
                {"update_id": 900003, "callback_query": {
                    "id": "q1", "data": f"seen:{note['id']}",
                    "message": {"message_id": 5, "chat": {"id": 777}}}},
                {"update_id": 900004, "callback_query": {
                    "id": "q2", "data": f"seen:{note['id']}",
                    "message": {"message_id": 6, "chat": {"id": 555}}}}]
            await notifier.telegram_updates(conn)
            answers = [p["text"] for m, p in fake.calls if m == "answerCallbackQuery"]
            assert answers[-2:] == ["Not found", "Marked seen"]
            assert await conn.fetchval("SELECT seen_at FROM collector_notifications "
                                       "WHERE id = $1", note["id"]) is not None

        # The shift summary still comes by email.
        ended = await client.post("/api/v2/dashboard/collector/shift/end", headers=h)
        assert ended.status_code == 200
        assert any(m[0] == "phone@gmail.example" and m[1].startswith("Shift summary")
                   for m in mails)
        test = (await client.post("/api/v2/dashboard/collector/telegram/test", headers=h)).json()
        assert test["sent"] is True

        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        people = (await client.get("/api/v2/admin/people")).json()["people"]
        assert next(p for p in people if p["email"] == "phone@gmail.example")["telegram"] is True
        places = (await client.get("/api/v2/admin/places")).json()
        assert places["telegram"] == {"ready": True, "bot": "AIMScribeTestBot", "problem": None}
    _unserve()


async def test_a_patient_recorded_without_the_jabra_alerts_but_a_saved_one_does_not(
        dbs, monkeypatch):
    import collectors
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "watcher@gmail.example")
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        # The doctor unplugged the Jabra for the last patient and left it out:
        # the next patient's recording starts on the laptop's microphone.
        nxt = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=2))
        async with dbs.rec.acquire() as conn:
            await conn.execute("""
                UPDATE devices SET microphone = 'Microphone Array (Realtek)',
                       microphone_is_clinic = FALSE, last_seen_at = now()
                 WHERE device_id = $1
            """, device["device_id"])
            # The recording with the switch inside it has finished.
            await conn.execute("UPDATE sessions SET closed_at = now() WHERE session_id = $1",
                               mine)
            notifier = collectors.Notifier()
            await notifier.recordings_without_jabra(conn)
            alerts = [s for s in sent if s[0] == "watcher@gmail.example"
                      and s[1].startswith("Patient recorded without the Jabra")]
            assert len(alerts) == 1
            row = await conn.fetchrow("SELECT * FROM collector_notifications "
                                      "WHERE event_key = $1 AND email = 'watcher@gmail.example'",
                                      f"nojabra:{nxt}")
            assert row["urgent"] and row["delivered"]
            # Not again for the same recording, and the one with the switch is not named.
            await notifier.recordings_without_jabra(conn)
            assert len([s for s in sent if s[0] == "watcher@gmail.example"
                        and s[1].startswith("Patient recorded")]) == len(alerts)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event_key = $1", f"nojabra:{mine}")
            # A whole round: no "Recording saved" message for anything.
            await notifier.round(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event = 'recording_finished' "
                                           "AND email = 'watcher@gmail.example'")
    _unserve()


async def test_an_alert_that_could_not_be_sent_is_tried_again_and_the_lab_is_told(
        dbs, monkeypatch):
    import collectors
    answers = []
    sent = []

    async def flaky_mail(to, subject, text):
        sent.append((to, subject))
        return answers.pop(0) if answers else (True, None)

    monkeypatch.setattr(collectors, "send_mail", flaky_mail)
    monkeypatch.setenv("AIMS_ALERT_EMAIL", "lab@uiu.example")
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "retry@gmail.example")
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        notifier = collectors.Notifier()
        async with dbs.rec.acquire() as conn:
            # Straight to this collector, so no other test's collector takes the answer.
            answers[:] = [(False, "Resend could not be reached: ConnectTimeout")]
            first = await collectors._record(conn, email="retry@gmail.example",
                                             event="jabra_unplugged", subject="Jabra unplugged: t",
                                             body="b", event_key=f"t-{mine}-retry", urgent=True)
            await collectors._deliver(conn, first)
            note = await conn.fetchrow("SELECT * FROM collector_notifications WHERE id = $1",
                                       first)
            assert note["delivered"] is False and note["attempts"] == 1
            assert note["next_try_at"] is not None                  # a passing failure
            await notifier.retry_failed(conn)                      # not yet due
            assert (await conn.fetchval("SELECT attempts FROM collector_notifications "
                                        "WHERE id = $1", note["id"])) == 1
            await conn.execute("UPDATE collector_notifications SET next_try_at = now() "
                               "- interval '1 second' WHERE id = $1", note["id"])
            await notifier.retry_failed(conn)
            again = await conn.fetchrow("SELECT * FROM collector_notifications WHERE id = $1",
                                        note["id"])
            assert again["delivered"] is True and again["attempts"] == 2
            assert again["next_try_at"] is None and again["error"] is None

            # A refusal that will not pass is not retried.
            answers[:] = [(False, "Resend answered 403: domain not verified")]
            nid = await collectors._record(conn, email="retry@gmail.example", event="pc_silent",
                                           subject="PC not reporting", body="b",
                                           event_key=f"t-{mine}-403", urgent=True)
            await collectors._deliver(conn, nid)
            assert await conn.fetchval("SELECT next_try_at FROM collector_notifications "
                                       "WHERE id = $1", nid) is None

            # Many failures in half an hour: AIMS LAB is told once.
            for i in range(collectors.FAILURES_ALARM):
                await conn.execute("""
                    INSERT INTO collector_notifications (email, event, subject, body, event_key,
                                                        delivered, error)
                    VALUES ('retry@gmail.example', 'pc_silent', 's', 'b', $1, FALSE, 'down')
                """, f"t-{mine}-fail-{i}")
            await notifier.failure_alarm(conn)
            await notifier.failure_alarm(conn)
            told = [s for s in sent if s[0] == "lab@uiu.example" and "could not be sent" in s[1]]
            assert len(told) == 1
    _unserve()


def _with_watchers(client):
    import watchers
    _with_collectors(client)
    app = client._transport.app
    app.include_router(watchers.router)
    app.include_router(watchers.admin_router)
    return client


async def _watching_researcher(client, who, email, hospitals=("HOSP003",)):
    """As the owner: a researcher who looks after these hospitals."""
    h = {"X-AIMS-Portal": "1"}
    import portal
    async with portal._pool().acquire() as conn:
        # The download tests' researchers (049) are not the alert tests' watchers.
        await conn.execute("UPDATE researcher_hospitals SET removed_at = now() "
                           "WHERE added_by = 'download-test' AND removed_at IS NULL")
    client.cookies.clear()
    who["value"] = "owner@uiu.example"
    await _sign_in(client)
    added = await client.post("/api/v2/admin/people", headers=h,
                              json={"email": email, "role": "researcher"})
    assert added.status_code == 200, added.text
    for hid in hospitals:
        given = await client.post("/api/v2/admin/people/watch", headers=h,
                                  json={"email": email, "hospital_id": hid})
        assert given.status_code == 200, given.text


async def test_an_alert_for_someone_without_telegram_waits_and_arrives_when_they_connect(
        dbs, monkeypatch):
    """17 Nov: 27 alerts were lost - tried once by email, not set up, never again."""
    import collectors
    from datetime import datetime, timezone

    async def no_mail(to, subject, text):
        return False, "mail is not set up on this server (AIMS_RESEND_API_KEY)"

    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "send_mail", no_mail)
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        await dbs.repo.upsert_hospital("HOSP9W1", "Waiting clinic", "Asia/Dhaka")
        await _make_collector(client, who, "late@gmail.example", hospitals=("HOSP9W1",))
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        async with dbs.rec.acquire() as conn:
            await collectors.notify(conn, hospital_id="HOSP9W1", event="pc_silent",
                                    subject="PC not reporting: HOSP9W1", body="Please check.",
                                    event_key="waittest:1", urgent=True,
                                    happened_at=datetime.now(timezone.utc))
            note = await conn.fetchrow("SELECT * FROM collector_notifications "
                                       "WHERE email = 'late@gmail.example' "
                                       "AND event_key = 'waittest:1'")
            assert (note["delivered"], note["channel"]) == (False, "waiting")
            assert "Telegram not connected" in note["error"] and note["next_try_at"] is None
            # One lost before this change, the old way, is picked up too.
            old = await collectors._record(conn, email="late@gmail.example", event="pc_silent",
                                           subject="Older alert", body="b",
                                           event_key="waittest:0", hospital_id="HOSP9W1")
            await conn.execute("UPDATE collector_notifications SET channel = 'email', "
                               "error = 'email: mail is not set up on this server "
                               "(AIMS_RESEND_API_KEY)' WHERE id = $1", old)
            # Waiting is not a failure to alarm AIMS LAB about.
            assert await conn.fetchval("""
                SELECT count(*) FROM collector_notifications
                 WHERE email = 'late@gmail.example' AND delivered = FALSE
                   AND channel IS DISTINCT FROM 'held' AND channel IS DISTINCT FROM 'waiting'
            """) == 1

        link = (await client.post("/api/v2/dashboard/collector/telegram/link", headers=h)).json()
        code = link["url"].split("start=")[1]
        notifier = collectors.Notifier()
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE collector_notifier_state SET last_id = 0 "
                               "WHERE name = 'telegram'")
            fake.updates = [{"update_id": 910001, "message": {
                "chat": {"id": 4242, "type": "private"}, "text": f"/start {code}"}}]
            await notifier.telegram_updates(conn)
            texts = [m["text"] for m in fake.sent_to(4242)]
            assert texts[0].startswith("Connected: late@gmail.example")
            assert len(texts) == 3
            assert all("Sent late (from " in t for t in texts[1:])
            # 18 Nov: both are a PC problem's first alert, so both are its card.
            assert sum("PC not reporting · HOSP9W1" in t for t in texts[1:]) == 2
            rows = await conn.fetch("SELECT delivered, channel, subject FROM "
                                    "collector_notifications WHERE email = 'late@gmail.example' "
                                    "AND event_key LIKE 'waittest:%' ORDER BY id")
            assert [(r["delivered"], r["channel"]) for r in rows] == [(True, "telegram")] * 2
            assert await conn.fetchval("SELECT count(*) FROM collector_notifications "
                                       "WHERE email = 'late@gmail.example' "
                                       "AND event_key LIKE 'waittest:%' "
                                       "AND delivered_at IS NOT NULL") == 2
            # The stored alert is kept as it was; only the message says "late".
            assert sorted(r["subject"] for r in rows) == ["Older alert",
                                                          "PC not reporting: HOSP9W1"]


async def test_the_first_consultation_without_the_jabra_is_alerted_at_once(dbs, monkeypatch):
    """
    17 Nov: the 10-minute wait per PC held the next patient's alert, or dropped
    it - now the first goes at once. 18 Nov: the next ones, and the cable
    coming out again, while that problem is open are its card's news, not new
    alerts (38 messages for one Jabra in two hours).
    """
    import collectors
    sent = []

    async def fake_mail(to, subject, text):
        sent.append(subject)
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_collectors(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await dbs.repo.upsert_hospital("HOSP9J1", "Jabra clinic", "Asia/Dhaka")
        await _make_collector(client, who, "jabra@gmail.example", hospitals=("HOSP9J1",))
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        async with dbs.rec.acquire() as conn:
            for n in (1, 2):
                await collectors.notify(
                    conn, hospital_id="HOSP9J1", event="recording_without_jabra",
                    subject=f"Patient {n} recorded without the Jabra", body="b",
                    event_key=f"nojabra:test{n}", urgent=True, device_id=device["device_id"])
            # A flapping cable is still held to one alert per 10 minutes.
            for n in (1, 2):
                await collectors.notify(
                    conn, hospital_id="HOSP9J1", event="jabra_unplugged",
                    subject=f"Jabra unplugged {n}", body="b",
                    event_key=f"unplug:test{n}", urgent=True, device_id=device["device_id"])
    assert any("Patient 1 recorded without the Jabra" in x for x in sent)
    assert not any("Patient 2 recorded without the Jabra" in x for x in sent)
    assert not any("Jabra unplugged" in x for x in sent)


async def test_an_alert_reaches_everyone_at_once_and_its_speed_is_kept(dbs, monkeypatch):
    """18 Nov: delivered_at for every alert, sent to several people in parallel."""
    import asyncio
    import collectors
    import watchers
    from datetime import datetime, timedelta, timezone
    starts = []

    async def slow_mail(to, subject, text):
        starts.append(asyncio.get_running_loop().time())
        await asyncio.sleep(0.4)
        return True, None

    monkeypatch.setattr(collectors, "send_mail", slow_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        await dbs.repo.upsert_hospital("HOSP9S1", "Speed clinic", "Asia/Dhaka")
        for email in ("fast1@gmail.example", "fast2@gmail.example", "fast3@gmail.example"):
            await _make_collector(client, who, email, hospitals=("HOSP9S1",))
            assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                    ).status_code == 200
        _server(dbs)
        try:
            happened = datetime.now(timezone.utc) - timedelta(seconds=5)
            async with dbs.rec.acquire() as conn:
                await collectors.notify(conn, hospital_id="HOSP9S1", event="jabra_unplugged",
                                        subject="Jabra unplugged: HOSP9S1", body="b",
                                        event_key="speed:1", urgent=True,
                                        happened_at=happened)
                rows = await conn.fetch("SELECT delivered, delivered_at FROM "
                                        "collector_notifications WHERE event_key = 'speed:1' "
                                        "AND audience = 'collector'")
                assert len(rows) == 3 and all(r["delivered"] and r["delivered_at"] for r in rows)
                # In parallel: all three began within the first send's 0.4 s.
                assert max(starts) - min(starts) < 0.35
                today = datetime.now(collectors.zone()).date()
                start, end, _ = watchers.shift_window(today, "day")
                line = await watchers.alert_speed(conn, "HOSP9S1", start, end)
                assert line.startswith("Alert speed, from the event to the collector's "
                                       "Telegram: typically ") and "(3 alerts" in line
        finally:
            _unserve()


async def test_telegram_calls_share_one_kept_connection(monkeypatch):
    """18 Nov: 0.49 s per message on a new connection, 0.16 s on a kept one."""
    import asyncio
    import httpx
    import collectors
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    seen = []

    def answer(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {"username": "B"}})

    kept = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setitem(collectors._KEPT, "loop", asyncio.get_running_loop())
    monkeypatch.setitem(collectors._KEPT, "client", kept)
    for _ in range(3):
        result, error = await collectors._telegram("getMe", {})
        assert result == {"username": "B"} and error is None
    assert collectors._KEPT["client"] is kept and len(seen) == 3
    assert collectors.TELEGRAM_TIMEOUT == 8.0
    await kept.aclose()


async def test_a_newly_assigned_researcher_gets_only_what_happens_afterwards(dbs, monkeypatch):
    """17 Nov: assigned at 16:29, a researcher was sent a 10:09 refusal at once."""
    import collectors
    import watchers
    from datetime import datetime, timedelta, timezone
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        # Its own hospital: the test database is shared, and HOSP003's researchers
        # are counted by the tests after this one.
        await dbs.repo.upsert_hospital("HOSP9N1", "Newcomer clinic", "Asia/Dhaka")
        await _watching_researcher(client, who, "newcomer@uni.example",
                                   hospitals=("HOSP9N1",))
        now = datetime.now(timezone.utc)
        async with dbs.rec.acquire() as conn:
            await watchers.copy_to_watchers(
                conn, hospital_id="HOSP9N1", event="stopped_unusually", subject="Morning stop",
                body="b", event_key="newcomer:old", urgent=True,
                happened_at=now - timedelta(hours=6))
            await watchers.copy_to_watchers(
                conn, hospital_id="HOSP9N1", event="stopped_unusually", subject="Fresh stop",
                body="b", event_key="newcomer:new", urgent=True,
                happened_at=now + timedelta(seconds=1))
            # A follow-up about a problem that began before they were assigned: no.
            await watchers._to_watchers(conn, ["HOSP9N1"], since=now - timedelta(hours=2),
                                        event="still_not_fixed", subject="Old problem still",
                                        body="b", event_key="newcomer:still", urgent=True)
            await watchers._to_watchers(conn, ["HOSP9N1"], since=now + timedelta(seconds=1),
                                        event="still_not_fixed", subject="New problem still",
                                        body="b", event_key="newcomer:still2", urgent=True)
    mine = [subject for to, subject in sent if to == "newcomer@uni.example"]
    assert any("Fresh stop" in x for x in mine) and any("New problem still" in x for x in mine)
    assert not any("Morning stop" in x or "Old problem still" in x for x in mine)


async def test_a_researcher_looks_after_hospitals_and_hears_whether_alerts_were_handled(
        dbs, monkeypatch):
    import collectors
    import watchers
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "sentinel@gmail.example")
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        await _watching_researcher(client, who, "res@uni.example")
        # A collector's hospitals come from their place, never from here.
        refused = await client.post("/api/v2/admin/people/watch", headers=h, json={
            "email": "sentinel@gmail.example", "hospital_id": "HOSP003"})
        assert refused.status_code == 409
        people = (await client.get("/api/v2/admin/people")).json()["people"]
        assert next(p for p in people if p["email"] == "res@uni.example")["watching"] == \
            ["HOSP003"]

        async with dbs.rec.acquire() as conn:
            # The collector's alert, and the researcher's version: who is on shift.
            key = f"t-watch-{mine}"
            await collectors.notify(conn, hospital_id="HOSP003", event="jabra_unplugged",
                                    subject="Jabra unplugged: HOSP003, PC", body="b"
                                    + collectors._footer(), event_key=key, urgent=True,
                                    everyone_if_nobody=True, device_id=None)
            copy = await conn.fetchrow("SELECT * FROM collector_notifications "
                                       "WHERE email = 'res@uni.example' AND event_key = $1", key)
            assert copy["audience"] == "watcher" and copy["urgent"] and copy["delivered"]
            assert "Data collector on shift at " in copy["body"]
            assert "no phone given, Telegram not connected" in copy["body"]
            assert "Open " not in copy["body"]           # the collector's footer is left off
            note = await conn.fetchval("SELECT id FROM collector_notifications "
                                       "WHERE email = 'sentinel@gmail.example' AND event_key = $1",
                                       key)

        # The collector deals with it: the researcher hears who, and how fast.
        client.cookies.clear()
        who["value"] = "sentinel@gmail.example"
        await _sign_in(client)
        assert (await client.post(f"/api/v2/dashboard/collector/notifications/{note}/seen",
                                  headers=h)).status_code == 200
        async with dbs.rec.acquire() as conn:
            await watchers.handled_followups(conn)
            await watchers.handled_followups(conn)            # once only
            handled = await conn.fetch("SELECT * FROM collector_notifications "
                                       "WHERE email = 'res@uni.example' AND event = 'handled'")
            assert len(handled) == 1 and "pressed Seen at" in handled[0]["body"]

            # One nobody deals with: the researcher hears it was not handled.
            key2 = f"t-watch2-{mine}"
            await collectors.notify(conn, hospital_id="HOSP003", event="pc_silent",
                                    subject="PC not reporting: HOSP003, PC", body="b",
                                    event_key=key2, urgent=True)
            await conn.execute("UPDATE collector_notifications SET created_at = now() - "
                               "interval '20 minutes' WHERE event_key = $1", key2)
            await collectors.Notifier().escalate(conn)
            assert await conn.fetchval("""
                SELECT subject FROM collector_notifications
                 WHERE email = 'res@uni.example' AND event_key = $1
            """, f"esc:{key2}") == "Not seen in 15 min: PC not reporting: HOSP003, PC"

        # 'Only problems': no copy of the routine, still the problems.
        client.cookies.clear()
        who["value"] = "res@uni.example"
        await _sign_in(client)
        assert (await client.post("/api/v2/dashboard/watch/mode", headers=h,
                                  json={"mode": "problems"})).status_code == 200
        async with dbs.rec.acquire() as conn:
            assert await watchers.copy_to_watchers(
                conn, hospital_id="HOSP003", event="jabra_back", subject="s", body="b",
                event_key=f"t-back-{mine}") == 0
            assert await watchers.copy_to_watchers(
                conn, hospital_id="HOSP003", event="pc_silent", subject="s", body="b",
                event_key=f"t-down-{mine}") == 1

        # "Only my hospitals" narrows what a researcher sees; without it, all.
        me = (await client.get("/api/v2/dashboard/watch/me")).json()
        assert [x["hospital_id"] for x in me["hospitals"]] == ["HOSP003"]
        assert me["mode"] == "problems"
        assert any(n["event"] == "handled" for n in me["notifications"])
        everything = (await client.get("/api/v2/dashboard/recordings")).json()["recordings"]
        assert {mine, theirs} <= {r["session_id"] for r in everything}
        narrowed = (await client.get("/api/v2/dashboard/recordings",
                                     params={"mine": "1"})).json()["recordings"]
        assert {r["hospital_id"] for r in narrowed} == {"HOSP003"}

        # Taking a hospital away is marked, never deleted.
        client.cookies.clear()
        who["value"] = "owner@uiu.example"
        await _sign_in(client)
        assert (await client.post("/api/v2/admin/people/watch", headers=h, json={
            "email": "res@uni.example", "hospital_id": "HOSP003", "remove": True})
        ).status_code == 200
        async with dbs.rec.acquire() as conn:
            assert await watchers.watched_hospitals("res@uni.example", conn) == []
            assert await conn.fetchval("SELECT removed_at FROM researcher_hospitals "
                                       "WHERE email = 'res@uni.example'") is not None
    _unserve()


async def test_the_evening_report_says_what_happened_and_what_to_do_tomorrow(
        dbs, monkeypatch):
    import collectors
    import watchers
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        # A hospital of its own, so other tests' places do not crowd the report.
        await dbs.repo.upsert_hospital("HOSP555", "Report Clinic", "Asia/Dhaka")
        await dbs.repo.upsert_hospital("HOSP556", "Unplaced Clinic", "Asia/Dhaka")
        token = await dbs.repo.create_enrollment_token(hospital_id="HOSP555", doctor_id="",
                                                       created_by="tests")
        enrolled = await dbs.repo.enroll_device(token=token, tpm_pubkey=os.urandom(32),
                                                machine_name="PC-R", os_version="",
                                                app_version="3", protocol_version=2)
        device = await dbs.repo.device_by_token(enrolled["device_token"])
        await _make_collector(client, who, "reporter@gmail.example", hospitals=("HOSP555",))
        await _watching_researcher(client, who, "boss@uni.example", hospitals=("HOSP555", "HOSP556"))
        # Both a few seconds apart, and the report for their day: a test run just
        # after midnight in Dhaka would otherwise split them over two days.
        quiet = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=30))
        brief = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=30, seconds=-10))
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE sessions SET hospital_id = 'HOSP555' "
                               "WHERE session_id = ANY($1::text[])", [quiet, brief])
            await conn.execute("UPDATE sessions SET closed_at = opened_at + interval '20 seconds', "
                               "total_duration_seconds = 20, confirmation = 'unconfirmed' "
                               "WHERE session_id = $1", brief)
            await conn.execute("UPDATE devices SET pending_segments = 4 WHERE device_id = $1",
                               device["device_id"])
        await dbs.repo.raise_alert(alert_type="silent_session", session_id=quiet,
                                   device_id=device["device_id"],
                                   detail={"detail": "2 consecutive segments of digital silence"})

        today = (datetime.now(collectors.zone()) - timedelta(minutes=30)).date()
        async with dbs.rec.acquire() as conn:
            text = await watchers.hospital_report(conn, "HOSP555", today)
            other = await watchers.hospital_report(conn, "HOSP556", today)
        assert text.startswith("\U0001F4CB Daily report: HOSP555")
        assert "\U0001F534 Needs attention" in text and "with no sound" in text
        for part in ("RECORDINGS", "MICROPHONE", "WHAT WILL BE KEPT", "DATA COLLECTORS",
                     "PCs", "TO DO TOMORROW"):
            assert part in text, part
        assert "no sound at all: 1" in text
        assert "not confirmed 1" in text
        assert "4 clips still to upload" in text
        assert "Telegram: 0 of 1 collectors connected" in text
        assert len(text) <= 3900
        assert "No place includes this hospital" in other

        # The researcher sees it on the dashboard; a collector cannot.
        client.cookies.clear()
        who["value"] = "boss@uni.example"
        await _sign_in(client)
        shown = (await client.get("/api/v2/dashboard/watch/report",
                                  params={"hospital_id": "HOSP555"})).json()
        assert shown["text"].startswith("\U0001F4CB Daily report: HOSP555")
        evening = (await client.get("/api/v2/dashboard/watch/report", params={
            "hospital_id": "HOSP555", "shift": "evening"})).json()
        assert evening["text"].startswith("\U0001F4CB Evening shift summary: HOSP555")
        assert "(14:30 to 21:00)" in evening["text"].splitlines()[0]
        assert (await client.get("/api/v2/dashboard/watch/report", params={
            "hospital_id": "HOSP555", "shift": "night"})).status_code == 400
        client.cookies.clear()
        who["value"] = "reporter@gmail.example"
        await _sign_in(client)
        assert (await client.get("/api/v2/dashboard/watch/report",
                                 params={"hospital_id": "HOSP555"})).status_code == 403

        # Two summaries a day, each once, one per hospital, then one CSV.
        from datetime import time as dtime
        tz = collectors.zone()
        at = {t: datetime.combine(today, dtime(*t), tzinfo=tz) for t in
              ((14, 0), (14, 45), (20, 0), (21, 15))}
        mine = lambda: [s[1] for s in sent if s[0] == "boss@uni.example"]   # noqa: E731
        async with dbs.rec.acquire() as conn:
            await watchers.shift_summaries(conn, now=at[(14, 0)])
            assert not mine()
            await watchers.shift_summaries(conn, now=at[(14, 45)])
            await watchers.shift_summaries(conn, now=at[(20, 0)])
            morning = mine()
            assert sorted(x.split(",")[0] for x in morning) == [
                "Morning shift summary workbook: HOSP555",
                "Morning shift summary workbook: HOSP556", "Morning shift summary: HOSP555",
                "Morning shift summary: HOSP556"]
            await watchers.shift_summaries(conn, now=at[(21, 15)])
            await watchers.shift_summaries(conn, now=at[(21, 15)])
        evening = [x for x in mine() if x not in morning]
        assert sorted(x.split(",")[0] for x in evening) == [
            "Evening shift summary workbook: HOSP555", "Evening shift summary workbook: HOSP556",
            "Evening shift summary: HOSP555",
            "Evening shift summary: HOSP556"]
    _unserve()


async def test_an_unusual_stop_is_told_with_the_doctor_the_pc_and_the_consultation(
        dbs, monkeypatch):
    import collectors
    import watchers
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device, mine, theirs = await _two_hospitals(dbs)
        await _make_collector(client, who, "stops@gmail.example")
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        await _watching_researcher(client, who, "stopwatch@uni.example")
        left = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=12))
        broke = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=8))
        done = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=6))
        declined = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=3))
        async with dbs.rec.acquire() as conn:
            await conn.execute("""
                INSERT INTO doctors (doctor_id, hospital_id, full_name)
                VALUES ('DR0042', 'HOSP003', 'Dr Nusrat Jahan')
                ON CONFLICT (doctor_id, hospital_id) DO UPDATE SET full_name = EXCLUDED.full_name
            """)
            await conn.execute("UPDATE devices SET machine_name = 'ROOM-2' WHERE device_id = $1",
                               device["device_id"])
            await conn.execute("UPDATE sessions SET closed_at = now(), close_reason = $2 "
                               "WHERE session_id = $1", left, "doctor_stopped:patient_left")
            await conn.execute("UPDATE sessions SET closed_at = now(), close_reason = $2 "
                               "WHERE session_id = $1", broke, "doctor_stopped:technical_problem")
            await conn.execute("UPDATE sessions SET closed_at = now(), close_reason = $2 "
                               "WHERE session_id = $1", done, "doctor_stopped")
            notifier = collectors.Notifier()
            await notifier.alerts(conn)
        for sid, reason in ((left, "doctor_stopped:patient_left"),
                            (broke, "doctor_stopped:technical_problem"),
                            (done, "consultation_finished")):
            await dbs.repo.raise_alert(alert_type="abnormal_close", session_id=sid,
                                       device_id=device["device_id"],
                                       detail={"reason": reason, "duration_seconds": 540})
        async with dbs.rec.acquire() as conn:
            await notifier.alerts(conn)
            await conn.execute("""
                INSERT INTO session_refusals (session_id, device_id, hospital_id, doctor_id)
                VALUES ($1, $2, 'HOSP003', 'DR0042')
            """, declined, device["device_id"])
            await notifier.refusals(conn)
            notes = {(r["session_id"], r["email"]): r for r in await conn.fetch(
                "SELECT * FROM collector_notifications WHERE session_id = ANY($1::text[])",
                [left, broke, done, declined])}

        patient_left = notes[(left, "stops@gmail.example")]
        assert patient_left["event"] == "stopped_unusually" and not patient_left["urgent"]
        assert patient_left["subject"] == \
            "Recording stopped: the patient left the room - Dr Nusrat Jahan"
        body = patient_left["body"]
        assert "Doctor: Dr Nusrat Jahan (DR0042)" in body and "PC: ROOM-2" in body
        assert "Hospital: HOSP003" in body and "Consultation: " in body
        technical = notes[(broke, "stops@gmail.example")]
        assert technical["event"] == "stopped_technical" and technical["urgent"]
        assert (done, "stops@gmail.example") not in notes            # an ordinary end
        refused = notes[(declined, "stops@gmail.example")]
        assert refused["subject"].startswith("Recording stopped: the patient did not consent")
        # The researcher gets each one too - 18 Nov: as one line, without sound.
        copy = notes[(left, "stopwatch@uni.example")]
        assert copy["audience"] == "watcher" and "DR0042" in copy["subject"]
        assert "ROOM-2" in copy["subject"] and "the patient left the room" in copy["subject"]
        assert (declined, "stopwatch@uni.example") in notes

        # The report of the clinic day the recording started on - not "today":
        # run between 00:00 and 00:12 Dhaka time, a recording opened 12
        # minutes ago belongs to yesterday's report (CI failed so at 00:09 on
        # 19 Nov 2026).
        async with dbs.rec.acquire() as conn:
            opened = await conn.fetchval("SELECT opened_at FROM sessions WHERE session_id = $1",
                                         left)
            day = opened.astimezone(collectors.zone()).date()
            text = await watchers.hospital_report(conn, "HOSP003", day)
        assert "stopped unusually" in text and "Stopped because:" in text
        assert "the patient left the room" in text
    _unserve()


def _ago(minutes: int) -> datetime:
    # The Notifier counts minutes on the app's clock (datetime.now), so the test
    # sets "N minutes ago" on that clock too. Postgres's now() can run a few ms
    # ahead of it on Windows, which turned 31 minutes into "30 min" (21 Nov 2026).
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


async def test_a_problem_that_lasts_reaches_the_researcher_with_who_to_call(dbs, monkeypatch):
    """
    039: the researcher gets the alert at once with the collector on shift and
    their phone and Telegram; still wrong 30 minutes on, the collector is
    reminded and the researcher told again; fixed, the researcher hears how.
    """
    import collectors
    import watchers
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await _make_collector(client, who, "caller@gmail.example")
        # The collector gives their phone; nonsense is refused.
        assert (await client.post("/api/v2/dashboard/collector/phone", headers=h,
                                  json={"phone": "call me"})).status_code == 422
        saved = await client.post("/api/v2/dashboard/collector/phone", headers=h,
                                  json={"phone": "01711-000000"})
        assert saved.status_code == 200 and saved.json()["phone"] == "01711-000000"
        assert (await client.get("/api/v2/dashboard/collector/me")).json()["phone"] == \
            "01711-000000"
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        await _watching_researcher(client, who, "lead@uni.example")
        # An admin may correct it.
        fixed = await client.post("/api/v2/admin/people/phone", headers=h,
                                  json={"email": "caller@gmail.example",
                                        "phone": "+880 1711 000000"})
        assert fixed.status_code == 200, fixed.text
        people = (await client.get("/api/v2/admin/people")).json()["people"]
        assert next(p for p in people if p["email"] == "caller@gmail.example")["phone"] == \
            "+880 1711 000000"

        key = f"t-last-{device['device_id']}"
        async with dbs.rec.acquire() as conn:
            await conn.execute("INSERT INTO collector_telegram (email, chat_id, username) "
                               "VALUES ('caller@gmail.example', 990011, 'caller_tg') "
                               "ON CONFLICT (email) DO NOTHING")
            await conn.execute("UPDATE devices SET microphone_is_clinic = FALSE, "
                               "microphone = 'Laptop mic', last_seen_at = now() "
                               "WHERE device_id = $1", device["device_id"])
            await collectors.notify(
                conn, hospital_id="HOSP003", event="jabra_unplugged",
                subject="Jabra unplugged: HOSP003, PC",
                body=("At 10:05 the recording moved off the Jabra.\n\nPlease go to the room "
                      "and plug the Jabra back in.") + collectors._footer(),
                event_key=key, urgent=True, everyone_if_nobody=True,
                device_id=device["device_id"])
            copy = await conn.fetchrow("SELECT * FROM collector_notifications "
                                       "WHERE email = 'lead@uni.example' AND event_key = $1", key)
            # At once: what happened, what the collector was asked, who to call.
            assert copy["audience"] == "watcher" and copy["urgent"]
            body = copy["body"]
            assert "At 10:05 the recording moved off the Jabra." in body
            assert "The collector was asked to: go to the room" in body
            assert "phone +880 1711 000000, Telegram @caller_tg" in body
            assert "Open " not in body

            # Fixed within 30 minutes: nothing more yet.
            await watchers.persisting(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event_key = $1", f"still:{key}:1")
            # 31 minutes on and still on the laptop microphone.
            await conn.execute("UPDATE collector_notifications SET created_at = $2 "
                               "WHERE event_key = $1", key, _ago(31))
            await watchers.persisting(conn)
            await watchers.persisting(conn)                        # once only
            still = {r["email"]: r for r in await conn.fetch(
                "SELECT * FROM collector_notifications WHERE event_key = $1", f"still:{key}:1")}
            reminder = still["caller@gmail.example"]
            assert reminder["audience"] == "collector" and reminder["urgent"]
            assert reminder["subject"].startswith("Still not fixed after 3")     # 30 or 31 min
            assert "Jabra unplugged" in reminder["subject"]
            # 18 Nov: the researcher's card says 30 minutes; the message comes at 60.
            assert "lead@uni.example" not in still
            await conn.execute("UPDATE collector_notifications SET created_at = $2 "
                               "WHERE event_key = $1", key, _ago(61))
            await watchers.persisting(conn)
            still = {r["email"]: r for r in await conn.fetch(
                "SELECT * FROM collector_notifications WHERE event_key = $1", f"still:{key}:2")}
            told = still["lead@uni.example"]
            assert told["audience"] == "watcher"
            assert "The PC is still on Laptop mic" in told["body"]
            assert "Nobody has pressed Seen." in told["body"]
            assert "Telegram @caller_tg" in told["body"]
            await conn.execute("UPDATE collector_notifications SET created_at = $2 "
                               "WHERE event_key = $1", key, _ago(31))

            # The Jabra is plugged back in. 21 Nov: the card turning green is the
            # notice - no second "fixed" message.
            await conn.execute("UPDATE devices SET microphone_is_clinic = TRUE "
                               "WHERE device_id = $1", device["device_id"])
            await watchers.persisting(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE email = 'lead@uni.example' "
                                           "AND event_key = $1", f"fixed:{key}")
            assert await conn.fetchval("SELECT resolution FROM collector_notifications "
                                       "WHERE event_key = $1 AND audience = 'collector' "
                                       "LIMIT 1", key) == \
                "the Jabra is back in use"
            today = (datetime.now(collectors.zone()) - timedelta(minutes=31)).date()
            text = await watchers.hospital_report(conn, "HOSP003", today)
            assert "Not fixed within 30 min:" in text and "the Jabra is back in use" in text

            # Three unusual stops by one doctor in two hours: a pattern worth a call.
            for _ in range(3):
                sid = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=10))
                await conn.execute("UPDATE sessions SET closed_at = now(), "
                                   "close_reason = 'doctor_stopped:patient_left' "
                                   "WHERE session_id = $1", sid)
            await watchers.repeated_stops(conn)
            pattern = await conn.fetchrow("SELECT * FROM collector_notifications "
                                          "WHERE email = 'lead@uni.example' "
                                          "AND event = 'repeated_stops'")
            assert "unusual stops in 2 hours" in pattern["subject"]
            assert "the patient left the room" in pattern["body"]
            assert "Telegram @caller_tg" in pattern["body"]

        # The researcher's page: who to call now.
        client.cookies.clear()
        who["value"] = "lead@uni.example"
        await _sign_in(client)
        me = (await client.get("/api/v2/dashboard/watch/me")).json()
        people = [p for g in me["contacts"] for p in g["people"]]
        caller = next(p for p in people if p["email"] == "caller@gmail.example")
        assert caller["phone"] == "+880 1711 000000" and caller["telegram"] == "caller_tg"
        assert any(g["on_shift"] for g in me["contacts"])
    _unserve()


async def test_a_collector_saves_their_official_name_and_lab_id(dbs, monkeypatch):
    """
    040: the collector saves official name, lab ID and phone on My shift; no two
    collectors hold one ID; an admin corrects them; researchers' alerts, the
    evening report and the attendance CSV name them so.
    """
    import collectors
    import watchers
    sent = []

    async def fake_mail(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        await _make_collector(client, who, "first@gmail.example")
        mine = await client.post("/api/v2/dashboard/collector/details", headers=h, json={
            "official_name": "Md.  Sakib Zaman", "collector_code": "dc-907",
            "phone": "01711-000000"})
        assert mine.status_code == 200, mine.text
        assert mine.json()["official_name"] == "Md. Sakib Zaman"
        assert mine.json()["collector_code"] == "DC-907"
        me = (await client.get("/api/v2/dashboard/collector/me")).json()
        assert (me["official_name"], me["collector_code"], me["phone"]) == \
            ("Md. Sakib Zaman", "DC-907", "01711-000000")
        # Nonsense is refused, and leaves what was saved.
        assert (await client.post("/api/v2/dashboard/collector/details", headers=h,
                                  json={"collector_code": "DC 907"})).status_code == 422
        # Saving only the phone keeps the name and ID.
        only = await client.post("/api/v2/dashboard/collector/details", headers=h,
                                 json={"phone": "01811-111111"})
        assert only.json()["collector_code"] == "DC-907"
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200

        # A second collector cannot take the same ID, in any case.
        await _make_collector(client, who, "second@gmail.example")
        taken = await client.post("/api/v2/dashboard/collector/details", headers=h,
                                  json={"official_name": "Rahim Uddin",
                                        "collector_code": "Dc-907"})
        assert taken.status_code == 409 and "another data collector" in taken.json()["detail"]
        assert (await client.get("/api/v2/dashboard/collector/me")).json()["official_name"] \
            is None                                           # nothing half-saved

        # An admin corrects them.
        await _watching_researcher(client, who, "boss@uni.example")
        fixed = await client.post("/api/v2/admin/people/details", headers=h, json={
            "email": "second@gmail.example", "official_name": "Md. Rahim Uddin",
            "collector_code": "DC-908"})
        assert fixed.status_code == 200, fixed.text
        assert (await client.post("/api/v2/admin/people/details", headers=h, json={
            "email": "second@gmail.example", "collector_code": "DC-907"})).status_code == 409
        people = {p["email"]: p for p in (await client.get("/api/v2/admin/people")).json()["people"]}
        assert people["second@gmail.example"]["collector_code"] == "DC-908"
        assert people["first@gmail.example"]["official_name"] == "Md. Sakib Zaman"

        # The researcher's alert names them so.
        key = f"t-identity-{len(sent)}"
        async with dbs.rec.acquire() as conn:
            await collectors.notify(conn, hospital_id="HOSP003", event="recording_problem",
                                    subject="Recording problem: HOSP003, PC",
                                    body="b" + collectors._footer(), event_key=key, urgent=True)
            copy = await conn.fetchval("SELECT body FROM collector_notifications "
                                       "WHERE email = 'boss@uni.example' AND event_key = $1",
                                       key)
            assert "- Md. Sakib Zaman (DC-907): phone 01811-111111" in copy
            today = datetime.now(collectors.zone()).date()
            text = await watchers.hospital_report(conn, "HOSP003", today)
            assert "Md. Sakib Zaman (DC-907)" in text
            # The second never started a shift and has no phone: the report says so.
            assert "Details missing: Md. Rahim Uddin (DC-908) has not saved phone" in text

        # The attendance sheet carries the ID and the official name.
        log = await client.get(f"/api/v2/admin/shifts.csv?month={today:%Y-%m}")
        lines = log.text.splitlines()
        assert lines[0].lstrip("\ufeff").startswith("date,collector_id,official_name,")
        assert any(",DC-907,Md. Sakib Zaman," in line for line in lines[1:])

        # Who to call now, on the researcher's page.
        client.cookies.clear()
        who["value"] = "boss@uni.example"
        await _sign_in(client)
        page = (await client.get("/api/v2/dashboard/watch/me")).json()
        found = [p for g in page["contacts"] for p in g["people"]
                 if p["email"] == "first@gmail.example"]
        assert found and found[0]["name"] == "Md. Sakib Zaman" and found[0]["code"] == "DC-907"
        assert found[0]["missing"] == []
    _unserve()


async def test_nothing_is_sent_at_night_and_each_shift_has_a_summary_and_a_csv(
        dbs, monkeypatch):
    """
    16 Nov: from the evening summary until the morning shift nobody is messaged
    - it is kept, marked held, and is in the next summary; a PC switched off after
    the shift is no alert; at 14:30 and 20:30 researchers get each hospital's
    summary and one CSV of every recording and alert.
    """
    import csv
    import io
    import collectors
    import watchers
    from datetime import time as dtime
    sent, files = [], []

    async def fake_mail(to, subject, text):
        sent.append((to, subject, text))
        return True, None

    async def fake_telegram(method, payload, timeout=15):
        if method == "sendMessage":
            sent.append((payload["chat_id"], payload["text"].split("\n")[0], payload["text"]))
        return {"message_id": 1}, None

    async def fake_upload(method, fields, filename, content, timeout=60):
        files.append((fields["chat_id"], filename, content, fields["caption"]))
        return {"message_id": 2}, None

    monkeypatch.setattr(collectors, "send_mail", fake_mail)
    monkeypatch.setattr(collectors, "_telegram", fake_telegram)
    monkeypatch.setattr(collectors, "_telegram_upload", fake_upload)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "1:fake")
    who = {"value": "owner@uiu.example"}
    h = {"X-AIMS-Portal": "1"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        async with dbs.rec.acquire() as conn:
            await conn.execute("INSERT INTO hospitals (hospital_id, name, timezone) VALUES "
                               "('HOSP661', 'Night Clinic', 'Asia/Dhaka') ON CONFLICT DO NOTHING")
            await conn.execute("UPDATE devices SET hospital_id = 'HOSP661', machine_name = 'PC-N', "
                               "microphone_is_clinic = FALSE, last_seen_at = now() "
                               "WHERE device_id = $1", device["device_id"])
        place = await _make_collector(client, who, "night@gmail.example", hospitals=("HOSP661",))
        assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
                ).status_code == 200
        await _watching_researcher(client, who, "nightwatch@uni.example", hospitals=("HOSP661",))
        async with dbs.rec.acquire() as conn:
            await conn.execute("INSERT INTO collector_telegram (email, chat_id, username) VALUES "
                               "('night@gmail.example', 661001, 'night_dc'), "
                               "('nightwatch@uni.example', 661002, 'night_res')")
            sid = f"N{device['device_id'].hex[:25]}"[:26]
            await conn.execute("""
                INSERT INTO sessions (session_id, patient_id, doctor_id, hospital_id, device_id,
                                      protocol_version, status, session_date, opened_at)
                VALUES ($1, 'P9', 'DR0661', 'HOSP661', $2, 2, 'active', now()::date, now())
            """, sid, device["device_id"])

            # ------------------------------------------------ the night: held, not sent
            monkeypatch.setenv("AIMS_QUIET_HOURS", "on")
            monkeypatch.setenv("AIMS_REPORT_AT", "00:00")          # quiet from midnight: now
            assert await watchers.quiet_for(conn, "HOSP661")
            before = len(sent)
            await collectors.notify(conn, hospital_id="HOSP661", event="jabra_unplugged",
                                    subject="Jabra unplugged: HOSP661, PC-N",
                                    body="b" + collectors._footer(), event_key="night-1",
                                    urgent=True, everyone_if_nobody=True,
                                    device_id=device["device_id"], session_id=sid)
            assert len(sent) == before                          # nobody messaged
            held = await conn.fetch("SELECT email, channel, delivered FROM "
                                    "collector_notifications WHERE event_key = 'night-1'")
            assert {r["email"] for r in held} == {"night@gmail.example",
                                                  "nightwatch@uni.example"}
            assert all(r["channel"] == "held" and not r["delivered"] for r in held)
            # Held is not a failure, is not escalated and is not chased all night.
            await conn.execute("UPDATE collector_notifications SET created_at = now() - "
                               "interval '40 minutes' WHERE event_key = 'night-1'")
            notifier = collectors.Notifier()
            await notifier.escalate(conn)
            await watchers.persisting(conn)
            await notifier.failure_alarm(conn)
            assert len(sent) == before
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications WHERE "
                                           "event_key IN ('esc:night-1', 'still:night-1:1')")
            # A new place starts on the lab's shifts: 08:00-14:00 and 14:30-20:30.
            times = await conn.fetchrow("SELECT * FROM places WHERE place_id = $1", place)
            assert (f"{times['morning_start']:%H:%M}", f"{times['morning_end']:%H:%M}",
                    f"{times['evening_start']:%H:%M}", f"{times['evening_end']:%H:%M}") == \
                ("08:00", "14:00", "14:30", "20:30")
            tz = collectors.zone()
            on_day = datetime.now(tz).date()
            assert not await watchers.in_shift_hours(           # the break between shifts
                conn, "HOSP661", now=datetime.combine(on_day, dtime(14, 15), tzinfo=tz))
            assert await watchers.in_shift_hours(
                conn, "HOSP661", now=datetime.combine(on_day, dtime(15, 0), tzinfo=tz))
            # A PC switched off after the shift hours is no alert at all.
            await conn.execute("UPDATE places SET morning_start = '00:00', morning_end = '00:00', "
                               "evening_start = '00:00', evening_end = '00:00' "
                               "WHERE place_id = $1", place)
            await conn.execute("UPDATE devices SET last_seen_at = now() - interval '5 minutes' "
                               "WHERE device_id = $1", device["device_id"])
            assert not await watchers.in_shift_hours(conn, "HOSP661")
            await notifier.silent_pcs(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event = 'pc_silent' AND hospital_id = 'HOSP661'")
            # A message that failed before the summary is not retried into the night.
            retry = await collectors._record(conn, email="night@gmail.example", event="pc_silent",
                                             subject="s", body="b", event_key="night-retry",
                                             urgent=True, hospital_id="HOSP661")
            await conn.execute("UPDATE collector_notifications SET delivered = FALSE, "
                               "next_try_at = now() - interval '1 minute' WHERE id = $1", retry)
            await notifier.retry_failed(conn)
            assert len(sent) == before
            # A shift the server closes at night: 22 Nov, its summary is still sent -
            # an evening shift closes itself in quiet hours, and holding it meant the
            # collector never had their evening summary.
            shift = await conn.fetchrow("UPDATE collector_shifts SET ended_at = now(), "
                                        "ended_by = 'auto' WHERE email = 'night@gmail.example' "
                                        "AND ended_at IS NULL RETURNING *")
            await collectors.send_shift_summary(conn, dict(shift))
            assert len(sent) == before + 1
            assert await conn.fetchval("SELECT channel FROM collector_notifications "
                                       "WHERE event_key = $1", f"summary:{shift['id']}") != "held"

            # ------------------------------------------------ the summaries
            monkeypatch.setenv("AIMS_REPORT_AT", "20:30")
            tz = collectors.zone()
            day = datetime.now(tz).date()
            # The rows of the last hours: both are in them, whatever the hour.
            now = datetime.now(timezone.utc)
            rows = await watchers.summary_rows(conn, ["HOSP661"], now - timedelta(hours=2),
                                               now + timedelta(hours=1))
            kinds = {r["type"] for r in rows}
            assert kinds == {"recording", "alert"}
            alert = next(r for r in rows if r["type"] == "alert")
            assert alert["sent"] == "held (quiet hours)" and alert["pc"] == "PC-N"
            rec = next(r for r in rows if r["type"] == "recording")
            assert rec["how_it_ended"] == "still open" and rec["session_id"] == sid
            assert rec["collector_on_shift"] not in ("", "nobody")    # who was on shift
            text = watchers.csv_text(rows)
            assert text.startswith(b"\xef\xbb\xbf")                   # Excel reads it right
            header = next(csv.reader(io.StringIO(text.decode("utf-8-sig"))))
            assert header == watchers.CSV_COLUMNS
            assert b"P9" not in text                                 # no patient details

            # Sent at the summary time: a message per hospital, then the CSV as a file.
            evening = datetime.combine(day, dtime(20, 45), tzinfo=tz)
            sent.clear()
            await watchers.shift_summaries(conn, now=evening)
            await watchers.shift_summaries(conn, now=evening)          # once only
            subjects = [x[1] for x in sent if x[0] == 661002]
            assert any(x.startswith("\U0001F4CB Evening shift summary: HOSP661") or
                       "Evening shift summary: HOSP661" in x for x in subjects)
            # 20 Nov: one Excel workbook per hospital they look after, per shift.
            mine = [f for f in files if f[0] == 661002]
            assert len(mine) == 2                                      # morning and evening
            assert {f[1] for f in mine} == {
                f"aimscribe_HOSP661_{day.isoformat()}_morning.xlsx",
                f"aimscribe_HOSP661_{day.isoformat()}_evening.xlsx"}
            assert all(f[2].startswith(b"PK") for f in mine)           # an .xlsx is a zip
            # 22 Nov, the lab: data collectors get no workbook or CSV.
            assert not [f for f in files if f[0] == 661001]

        # And on the dashboard, for any day and shift.
        client.cookies.clear()
        who["value"] = "nightwatch@uni.example"
        await _sign_in(client)
        got = await client.get("/api/v2/dashboard/watch/summary.csv",
                               params={"day": day.isoformat(), "shift": "day"})
        assert got.status_code == 200 and "text/csv" in got.headers["content-type"]
        assert "attachment" in got.headers["content-disposition"]
        assert got.content.decode("utf-8-sig").count("\n") >= 2      # header and the recording
        assert (await client.get("/api/v2/dashboard/watch/summary.csv",
                                 params={"shift": "night"})).status_code == 400
        book = await client.get("/api/v2/dashboard/watch/summary.xlsx",
                                params={"hospital_id": "HOSP661", "day": day.isoformat(),
                                        "shift": "day"})
        assert book.status_code == 200 and book.content.startswith(b"PK")
        assert (await client.get("/api/v2/dashboard/watch/summary.xlsx",
                                 params={"hospital_id": "HOSP003"})).status_code == 403
        page = (await client.get("/api/v2/dashboard/watch/me")).json()
        assert page["midday_at"] == "14:30" and page["report_at"] == "20:30"  # set above
    _unserve()


async def test_an_unknown_clinic_code_is_named_shown_and_fixed_on_the_dashboard(dbs):
    """
    16 Nov: CMED's developer saw only UNKNOWN_CLINIC. The refusal now names the
    code and what to do; the dashboard lists the PC and its code; linking the code
    to a clinic lets the same PC join at its next try; one code, one clinic.
    """
    await enrolled_device(dbs.repo)                       # HOSP003 <- CMED-DHOLPUR
    _server(dbs)
    try:
        key = _p256()
        refused = await api_v2.register_device(
            _registration("CMED-ARMAN-01", key=key, machine="ARMAN-PC"), _caller())
        body = json.loads(refused.body)
        assert (refused.status_code, body["code"]) == (403, "UNKNOWN_CLINIC")
        assert "'CMED-ARMAN-01'" in body["message"] and "Clinic codes" in body["message"]
        assert body["cmed_hospital_id"] == "CMED-ARMAN-01"
        # Tried again: still one line on the dashboard, its detail the latest try.
        await api_v2.register_device(
            _registration("CMED-ARMAN-01", key=key, machine="ARMAN-PC"), _caller())

        codes = await api_v2.admin_clinic_codes()
        mine = [r for r in codes["refused"] if r["cmed_hospital_id"] == "CMED-ARMAN-01"]
        assert len(mine) == 1
        assert mine[0]["code"] == "UNKNOWN_CLINIC" and mine[0]["machine_name"] == "ARMAN-PC"
        assert mine[0]["address"] == "203.0.113.7" and not mine[0]["linked_now"]
        clinic = next(c for c in codes["clinics"] if c["hospital_id"] == "HOSP003")
        assert clinic["cmed_hospital_id"] == "CMED-DHOLPUR"

        # Linked on the dashboard (to its own clinic): the same PC joins.
        await dbs.repo.upsert_hospital("HOSP_ARMAN", "Arman test clinic", "Asia/Dhaka")
        saved = await api_v2.admin_hospital(api_v2.HospitalRequest(
            hospital_id="HOSP_ARMAN", name="Arman test clinic", timezone="Asia/Dhaka",
            cmed_hospital_id="CMED-ARMAN-01"))
        assert saved["cmed_hospital_id"] == "CMED-ARMAN-01"
        joined = await api_v2.register_device(
            _registration("CMED-ARMAN-01", key=key, machine="ARMAN-PC"), _caller())
        assert joined["hospital_id"] == "HOSP_ARMAN" and joined["approval"] == "pending"
        again = await api_v2.admin_clinic_codes()
        assert next(r for r in again["refused"]
                    if r["cmed_hospital_id"] == "CMED-ARMAN-01")["linked_now"]

        # One CMED code belongs to one clinic: a second link is refused, by name.
        with pytest.raises(api_v2.HTTPException) as clash:
            await api_v2.admin_hospital(api_v2.HospitalRequest(
                hospital_id="HOSP003", name="Dholpur", timezone="Asia/Dhaka",
                cmed_hospital_id="CMED-ARMAN-01"))
        assert clash.value.status_code == 409 and "HOSP_ARMAN" in clash.value.detail
    finally:
        _unserve()


async def test_the_device_log_keeps_what_every_pc_was_told(dbs, monkeypatch):
    """
    042: through the real middleware, as a PC sees it. A refused join is kept
    with the exact message; a join that works too; the same refusal repeated is
    one line with a count; a malformed request keeps the field names, never the
    values; only an admin can read it.
    """
    import asyncio
    import httpx
    from fastapi import FastAPI
    import device_log
    from api_v2 import router as v2_router

    await enrolled_device(dbs.repo)                       # HOSP003 <- CMED-DHOLPUR
    _server(dbs)
    monkeypatch.setenv("AIMS_ADMIN_KEY", "admin-key-for-tests")
    app = FastAPI()
    device_log.install(app)
    app.include_router(v2_router)
    app.include_router(device_log.router)

    async def settle():
        await asyncio.gather(*list(device_log._PENDING), return_exceptions=True)

    def as_json(req):
        return json.loads(req.model_dump_json())

    try:
        transport = httpx.ASGITransport(app=app, client=("198.51.100.9", 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://server") as http:
            key = _p256()
            refused = await http.post("/api/v2/device/register", json=as_json(
                _registration("CMED-NOT-LINKED", key=key, machine="AMIR-MACBOOK")))
            assert refused.status_code == 403
            joined = await http.post("/api/v2/device/register", json=as_json(
                _registration(key=_p256(), machine="CLINIC-PC-9")))
            assert joined.status_code == 200
            # A lost PC, heartbeating - three at the same moment: still one line
            # (the line is found-or-made as one step, 16 Nov).
            beats_sent = await asyncio.gather(*(
                http.post("/api/v2/heartbeat", json={},
                          headers={"X-Device-Token": "not-a-real-token"}) for _ in range(3)))
            assert all(b.status_code == 401 for b in beats_sent)
            unjoined = await http.post("/api/v2/heartbeat", json={})     # no token at all
            assert unjoined.status_code == 401
            assert "has not joined the AIMS LAB server yet" in unjoined.text
            assert "Clinic codes" in unjoined.text
            bad = await http.post("/api/v2/session/open", json={"patient_ref": "SECRET-P123"},
                                  headers={"X-Device-Token": "not-a-real-token"})
            assert bad.status_code in (401, 422)
            await settle()

            # Only an admin reads it.
            assert (await http.get("/api/v2/admin/device-log")).status_code in (401, 403, 503)
            rows = (await http.get("/api/v2/admin/device-log", params={"days": 1},
                                   headers={"X-Admin-Key": "admin-key-for-tests"})).json()["rows"]
            csv_text = (await http.get("/api/v2/admin/device-log.csv",
                                       headers={"X-Admin-Key": "admin-key-for-tests"})).text

        amir = next(r for r in rows if r["machine_name"] == "AMIR-MACBOOK")
        assert amir["step"] == "join by itself (no token)" and amir["status"] == 403
        assert amir["code"] == "UNKNOWN_CLINIC" and amir["cmed_hospital_id"] == "CMED-NOT-LINKED"
        assert "'CMED-NOT-LINKED' is not set up" in amir["message"]
        assert amir["address"] == "198.51.100.9" and amir["device_id"]
        ok = next(r for r in rows if r["machine_name"] == "CLINIC-PC-9")
        assert ok["status"] == 200 and ok["code"] == "JOINED_PENDING"
        assert "joined clinic HOSP003" in ok["message"]
        beats = [r for r in rows if r["step"] == "heartbeat" and r["address"] == "198.51.100.9"
                 and r["message"] == "unknown device token"]
        assert len(beats) == 1 and beats[0]["repeats"] == 3
        never = [r for r in rows if r["step"] == "heartbeat"
                 and "has not joined" in (r["message"] or "")]
        assert len(never) == 1 and never[0]["repeats"] == 1     # its own line, not folded in
        assert "SECRET-P123" not in json.dumps(rows)       # never a value the PC sent
        assert "SECRET-P123" not in csv_text and "AMIR-MACBOOK" in csv_text

        # 043: what the PC sent - its fields as sent, secrets only by fingerprint.
        sent = amir["sent"]["fields"]
        assert sent["machine_name"] == "AMIR-MACBOOK"
        assert sent["cmed_hospital_id"] == "CMED-NOT-LINKED"
        assert sent["device_pubkey"].startswith("TPM P-256 key, fingerprint ")
        assert sent["key_proof"].startswith("sent (") and "fingerprint" in sent["key_proof"]
        raw_proof = json.loads(_registration("CMED-NOT-LINKED", key=key,
                                             machine="AMIR-MACBOOK").model_dump_json())["key_proof"]
        assert raw_proof not in json.dumps(rows) and raw_proof not in csv_text
        assert amir["sent"]["content_type"].startswith("application/json")
        beat_sent = beats[0]["sent"]
        assert beat_sent["device_token"].startswith("sent (16 chars, fingerprint ")
        assert beat_sent["device_token"].endswith("no PC here has this token")
        assert "not-a-real-token" not in json.dumps(rows) and "not-a-real-token" not in csv_text
        opened = next(r for r in rows if r["path"] == "/api/v2/session/open")
        assert opened["sent"]["fields"]["patient_ref"] == "sent (11 chars)"
        assert "device_token:" in csv_text or "device_token: sent" in csv_text

        # Researchers' database logins are refused the table (scripts/roles).
        roles = (Path(__file__).resolve().parent.parent / "scripts" / "roles"
                 / "researcher_logins_recordings.sql").read_text(encoding="utf-8")
        assert "REVOKE ALL ON device_events FROM aims_researchers" in roles
    finally:
        _unserve()


async def test_the_same_refusal_arriving_at_once_is_one_line(dbs, pg):
    """
    16 Nov (GitHub caught it once): identical refusals written at the same moment
    each found no line and each made one. Found-or-made is now one step. Eight
    connections opened beforehand, so the eight writes really meet.
    """
    import asyncio
    import device_log
    _server(dbs)
    wide = await asyncpg.create_pool(pg.recordings, min_size=8, max_size=8)
    own = dbs.repo._pool
    dbs.repo._pool = wide
    try:
        row = {"step": "heartbeat", "method": "POST", "path": "/api/v2/heartbeat",
               "status": 401, "code": "HTTP_401", "message": "race check",
               "device_id": None, "address": "192.0.2.77", "machine_name": None,
               "app_version": None, "hospital_id": None, "cmed_hospital_id": None,
               "request_id": None, "sent": None}
        await asyncio.gather(*(device_log._write(dict(row)) for _ in range(8)))
        async with dbs.rec.acquire() as conn:
            lines = await conn.fetch("SELECT repeats FROM device_events "
                                     "WHERE address = '192.0.2.77' AND message = 'race check'")
        assert [r["repeats"] for r in lines] == [8]
    finally:
        dbs.repo._pool = own
        await wide.close()
        _unserve()


async def test_a_new_clinic_with_its_cmed_code_lets_the_pc_join(dbs):
    """
    16 Nov (Nabila's PC): a CMED connection for 'Susastho-Clinic-Test-1' was
    registered, but no clinic answered to the code, so the PC was refused. A new
    clinic made with the code (the dashboard's Add a clinic, or the connection
    form's new clinic) lets the same PC join at its next try.
    """
    await enrolled_device(dbs.repo)
    _server(dbs)
    try:
        key = _p256()
        refused = await api_v2.register_device(
            _registration("Susastho-Clinic-Test-1", key=key, machine="Nabila"), _caller())
        assert json.loads(refused.body)["code"] == "UNKNOWN_CLINIC"
        made = await api_v2.admin_hospital(api_v2.HospitalRequest(
            hospital_id="HOSP_SUSASTHO_TEST", name="Susastho Clinic (test 1)",
            timezone="Asia/Dhaka", cmed_hospital_id="Susastho-Clinic-Test-1"))
        assert made["cmed_hospital_id"] == "Susastho-Clinic-Test-1"
        joined = await api_v2.register_device(
            _registration("Susastho-Clinic-Test-1", key=key, machine="Nabila"), _caller())
        assert joined["hospital_id"] == "HOSP_SUSASTHO_TEST" and joined["approval"] == "pending"
        codes = await api_v2.admin_clinic_codes()
        clinic = next(c for c in codes["clinics"] if c["hospital_id"] == "HOSP_SUSASTHO_TEST")
        assert clinic["active"] and clinic["pcs"] == 1
    finally:
        _unserve()


# ============================================================
# 18 Nov 2026: one card per problem, pauses seen, the live board
# ============================================================

async def _card_setup(dbs, monkeypatch, client, who, hospital, collector, lead,
                      collector_chat, lead_chat, mode="problems"):
    """A collector on shift and a researcher, both on Telegram, for one clinic of its own."""
    h = {"X-AIMS-Portal": "1"}
    await dbs.repo.upsert_hospital(hospital, f"Clinic {hospital}", "Asia/Dhaka")
    await _make_collector(client, who, collector, hospitals=(hospital,))
    assert (await client.post("/api/v2/dashboard/collector/shift/start", headers=h)
            ).status_code == 200
    await _watching_researcher(client, who, lead, hospitals=(hospital,))
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE portal_people SET alert_mode = $2 WHERE email = $1",
                           lead, mode)
        await conn.execute("UPDATE researcher_hospitals SET added_at = now() - interval '1 hour' "
                           "WHERE email = $1", lead)
        for email, chat in ((collector, collector_chat), (lead, lead_chat)):
            await conn.execute("INSERT INTO collector_telegram (email, chat_id, username) "
                               "VALUES ($1, $2, NULL) ON CONFLICT (email) DO UPDATE "
                               "SET chat_id = EXCLUDED.chat_id", email, chat)


async def _clinic_session(dbs, device, hospital, *, opened_ago=timedelta(seconds=5)):
    from core.spool import new_ulid
    sid = new_ulid()
    opened = datetime.now(timezone.utc) - opened_ago
    async with dbs.rec.acquire() as conn:
        await conn.execute("""
            INSERT INTO sessions (session_id, patient_id, doctor_id, hospital_id, device_id,
                                  protocol_version, status, session_date, opened_at)
            VALUES ($1, 'P9', 'DR9CARD', $2, $3, 2, 'active', $4, $5)
        """, sid, hospital, device["device_id"], opened.date(), opened)
    return sid


async def test_one_problem_is_one_card_edited_not_a_message_per_consultation(dbs, monkeypatch):
    """
    18 Nov: one unplugged Jabra made 38 messages for one researcher in two
    hours - a new alert per consultation, each with its own reminders. Now the
    first alert is a card; later consultations, Seen and the fix edit it.
    """
    import collectors
    import watchers
    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "1:fake")
    monkeypatch.setenv("AIMS_QUIET_HOURS", "off")
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await _card_setup(dbs, monkeypatch, client, who, "HOSP9C1", "card@gmail.example",
                          "cardlead@uni.example", 9101, 9102)
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE devices SET microphone_is_clinic = FALSE, "
                               "microphone = 'Laptop mic', last_seen_at = now() "
                               "WHERE device_id = $1", device["device_id"])
            sids = []
            for n in range(3):
                sid = await _clinic_session(dbs, device, "HOSP9C1")
                sids.append(sid)
                await collectors.notify(
                    conn, hospital_id="HOSP9C1", event="recording_without_jabra",
                    subject="Patient recorded without the Jabra: HOSP9C1, PC",
                    body="A new recording started on the laptop mic.",
                    event_key=f"nojabra:{sid}", urgent=True, everyone_if_nobody=True,
                    device_id=device["device_id"], session_id=sid)
            # One alert each, for the first consultation only.
            assert len(fake.sent_to(9101)) == 1 and len(fake.sent_to(9102)) == 1
            card = fake.sent_to(9102)[0]
            assert card["text"].startswith("\U0001F534 Jabra off")
            assert "Seen" in str(fake.sent_to(9101)[0].get("reply_markup"))
            assert await conn.fetchval("SELECT count(DISTINCT event_key) FROM "
                                       "collector_notifications WHERE hospital_id = 'HOSP9C1'"
                                       " AND event = 'recording_without_jabra'") == 1
            edits = [p for m, p in fake.calls if m == "editMessageText" and p["chat_id"] == 9102]
            assert edits and "3 consultations so far" in edits[-1]["text"]

            # The collector presses Seen in Telegram: the researcher's card says who.
            note = await conn.fetchval("SELECT id FROM collector_notifications "
                                       "WHERE email = 'card@gmail.example' "
                                       "AND event = 'recording_without_jabra'")
            await collectors.Notifier()._seen_pressed(conn, {
                "id": "q1", "data": f"seen:{note}",
                "message": {"chat": {"id": 9101}, "message_id": 1}})
            edits = [p for m, p in fake.calls if m == "editMessageText" and p["chat_id"] == 9102]
            assert "Seen: " in edits[-1]["text"] and "Seen: nobody" not in edits[-1]["text"]

            # Plugged back in: the card says fixed; the researcher's note is silent,
            # under the card.
            await conn.execute("UPDATE devices SET microphone_is_clinic = TRUE "
                               "WHERE device_id = $1", device["device_id"])
            await watchers.persisting(conn)
            edits = [p for m, p in fake.calls if m == "editMessageText" and p["chat_id"] == 9102]
            # 21 Nov: the card turns green; no second "fixed" message.
            assert edits[-1]["text"].startswith("\U0001F7E2 Fixed after")
            assert "Jabra off" in edits[-1]["text"]
            assert len(fake.sent_to(9102)) == 1
            # A new problem later is a new card again.
            await conn.execute("UPDATE devices SET microphone_is_clinic = FALSE "
                               "WHERE device_id = $1", device["device_id"])
            sid = await _clinic_session(dbs, device, "HOSP9C1")
            await collectors.notify(
                conn, hospital_id="HOSP9C1", event="recording_without_jabra",
                subject="Patient recorded without the Jabra: HOSP9C1, PC", body="again",
                event_key=f"nojabra:{sid}", urgent=True, everyone_if_nobody=True,
                device_id=device["device_id"], session_id=sid)
            assert fake.sent_to(9102)[-1]["text"].startswith("\U0001F534 Jabra off")


async def test_a_pause_is_seen_at_once_and_still_paused_after_two_minutes_is_urgent(
        dbs, monkeypatch):
    """
    18 Nov: a doctor's pause reached the server but nobody saw it - the
    dashboard said active and no message went. Now: the collector and the
    researcher are told at once (the researcher in one silent line), the
    dashboard says Paused, two minutes on it is urgent, and a researcher on
    'problems' gets refusals too.
    """
    import collectors
    import watchers
    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "1:fake")
    monkeypatch.setenv("AIMS_QUIET_HOURS", "off")
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await _card_setup(dbs, monkeypatch, client, who, "HOSP9P1", "pause@gmail.example",
                          "pauselead@uni.example", 9201, 9202)
        sid = await _clinic_session(dbs, device, "HOSP9P1", opened_ago=timedelta(minutes=4))
        notifier = collectors.Notifier()
        async with dbs.rec.acquire() as conn:
            await notifier.pauses(conn)                       # starts reading from here
            began = datetime.now(timezone.utc) - timedelta(minutes=3)
            await dbs.repo.note_pause(sid, began.isoformat(), "sensitive_personal_matter")
            await dbs.repo.audit(event_type="session.pause", actor_type="device",
                                 actor_id="DR9CARD", device_id=device["device_id"],
                                 session_id=sid,
                                 detail={"reason": "sensitive_personal_matter",
                                         "reason_detail": "", "authorised_by": "DR9CARD",
                                         "supervisor_required": False})
            # The Stop form's own hold is not a pause anyone is told about.
            await dbs.repo.audit(event_type="session.pause", actor_type="device",
                                 actor_id="DR9CARD", device_id=device["device_id"],
                                 session_id=sid, detail={"reason": "stop_requested"})
            await notifier.pauses(conn)
            told = fake.sent_to(9201)
            # 21 Nov: short, with its orange circle.
            assert len(told) == 1 and told[0]["text"].startswith(
                "\U0001F7E0 Paused: sensitive personal matter \u00b7 HOSP9P1") \
                and not told[0].get("disable_notification")
            line = fake.sent_to(9202)
            assert len(line) == 1 and line[0].get("disable_notification") is True
            assert "paused: sensitive personal matter" in line[0]["text"]
            assert line[0]["text"].startswith("🟠 ")         # orange: unusual

        # The dashboard shows it paused.
        listed = (await client.get("/api/v2/dashboard/recordings",
                                   params={"hospital_id": "HOSP9P1"})).json()["recordings"]
        row = next(r for r in listed if r["session_id"] == sid)
        assert row["paused_since"] and row["pause_reason"] == "sensitive_personal_matter"

        async with dbs.rec.acquire() as conn:
            # Two minutes on: urgent, a card, with the Seen button for the collector.
            await notifier.still_paused(conn)
            await notifier.still_paused(conn)                 # once only
            assert fake.sent_to(9201)[-1]["text"].startswith("\U0001F534 Still paused")
            assert fake.sent_to(9202)[-1]["text"].startswith("\U0001F534 Still paused")
            assert await conn.fetchval("SELECT count(*) FROM collector_notifications "
                                       "WHERE event = 'still_paused' AND session_id = $1",
                                       sid) == 2
            # Resumed: a silent line, and the card says it is over.
            await dbs.repo.note_pause(sid, None, None)
            await dbs.repo.audit(event_type="session.resume", actor_type="device",
                                 device_id=device["device_id"], session_id=sid, detail={})
            await notifier.pauses(conn)
            assert "resumed" in fake.sent_to(9202)[-1]["text"]
            assert fake.sent_to(9202)[-1]["text"].startswith("🟢 ")  # green: normal again
            assert fake.sent_to(9202)[-1].get("disable_notification") is True
            await watchers.persisting(conn)
            edits = [p for m, p in fake.calls if m == "editMessageText" and p["chat_id"] == 9202]
            assert edits and edits[-1]["text"].startswith("\U0001F7E2 Fixed after")

            # A refusal reaches the researcher on 'problems' - as one silent line.
            await collectors.notify(
                conn, hospital_id="HOSP9P1", event="stopped_unusually",
                subject="Recording stopped: the patient did not consent", body="b",
                event_key=f"refused:{sid}", device_id=device["device_id"], session_id=sid,
                line="12:21 · HOSP9P1 · PC · DR9CARD - patient did not consent")
            got = fake.sent_to(9202)[-1]
            assert got["text"].endswith("patient did not consent")
            assert got.get("disable_notification") is True


async def test_each_researcher_has_one_pinned_live_board_per_hospital(dbs, monkeypatch):
    """18 Nov: what is recording or paused now, the open problems and the counts - one
    pinned message, edited when it changes, not a stream of messages."""
    import cards
    import collectors
    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "1:fake")
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await _card_setup(dbs, monkeypatch, client, who, "HOSP9B1", "board@gmail.example",
                          "boardlead@uni.example", 9301, 9302)
        local = datetime.now(collectors.zone()).replace(hour=10, minute=0, second=0,
                                                        microsecond=0)
        at = local.astimezone(timezone.utc)
        async with dbs.rec.acquire() as conn:
            await cards.boards(conn, now=at, force=True)
            sent = fake.sent_to(9302)
            assert len(sent) == 1 and sent[0].get("disable_notification") is True
            assert "HOSP9B1" in sent[0]["text"] and "nothing recording" in sent[0]["text"]
            assert any(m == "pinChatMessage" and p["chat_id"] == 9302 for m, p in fake.calls)
            calls = len(fake.calls)
            await cards.boards(conn, now=at, force=True)          # nothing changed
            assert not [c for c in fake.calls[calls:] if c[1].get("chat_id") == 9302]
            sid = await _clinic_session(dbs, device, "HOSP9B1")
            await dbs.repo.note_pause(sid, datetime.now(timezone.utc).isoformat(),
                                      "non_clinical_interruption")
            await cards.boards(conn, now=at, force=True)
            edits = [p for m, p in fake.calls if m == "editMessageText" and p["chat_id"] == 9302]
            assert edits and "PAUSED since" in edits[-1]["text"]
            assert "non clinical interruption" in edits[-1]["text"]
            assert len(fake.sent_to(9302)) == 1


async def test_the_event_log_lists_pauses_and_what_cmed_never_sent(dbs, monkeypatch):
    """18 Nov: one page with every start, end, pause and CMED message, and a CSV of the
    recordings CMED's API 2 or API 3 never reached us for."""
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await dbs.repo.upsert_hospital("HOSP9E1", "Event clinic", "Asia/Dhaka")
        await _sign_in(client)
        sid = await _clinic_session(dbs, device, "HOSP9E1", opened_ago=timedelta(minutes=30))
        async with dbs.rec.acquire() as conn:
            await conn.execute("""
                INSERT INTO chain_entries (session_id, entry_no, entry_type, payload,
                    payload_sha256, prev_hash, entry_hash, device_signature, occurred_at)
                VALUES ($1, 2, 'pause', $2::jsonb, $3, $3, $3, $3, now() - interval '20 minutes'),
                       ($1, 3, 'resume', $4::jsonb, $5, $5, $5, $5, now() - interval '18 minutes'),
                       ($1, 4, 'pause', $6::jsonb, $7, $7, $7, $7, now() - interval '15 minutes')
            """, sid, json.dumps({"reason": "patient_declined"}), os.urandom(32),
                json.dumps({"paused_seconds": 125.0}), os.urandom(32),
                json.dumps({"reason": "stop_requested"}), os.urandom(32))
            await conn.execute("UPDATE sessions SET closed_at = now() - interval '14 minutes', "
                               "close_reason = 'superseded_by_new_patient', "
                               "total_duration_seconds = 600, paused_seconds = 125 "
                               "WHERE session_id = $1", sid)
        got = await client.get("/api/v2/dashboard/events", params={"hospital_id": "HOSP9E1"})
        assert got.status_code == 200, got.text
        events = [(e["event"], e["detail"]) for e in got.json()["events"]
                  if e["session_id"] == sid]
        assert ("Paused by the doctor", "patient declined") in events
        assert ("Resumed", "after 2 min 05 s paused") in events
        assert not any("stop requested" in d for _, d in events)
        assert any(e == "Recording ended" and "2.1 min paused" in d for e, d in events)
        only = await client.get("/api/v2/dashboard/events",
                                params={"hospital_id": "HOSP9E1", "kind": "pause"})
        assert {e["kind"] for e in only.json()["events"]} == {"pause"}
        csv_file = await client.get("/api/v2/dashboard/events",
                                    params={"hospital_id": "HOSP9E1", "format": "csv"})
        assert csv_file.status_code == 200 and b"Paused by the doctor" in csv_file.content
        missing = await client.get("/api/v2/dashboard/cmed-missing.csv",
                                   params={"hospital_id": "HOSP9E1"})
        assert missing.status_code == 200
        assert missing.content.decode("utf-8-sig").startswith("cmed_hospital_id,")


async def test_the_shift_workbook_has_four_sheets_built_around_the_audio_file(dbs, monkeypatch):
    """
    20 Nov 2026, the lab's design: per hospital, a Summary by doctor; every audio
    file as one block with its pauses (when, how long, why) and how it stopped,
    and where its audio is; what CMED did not send; and each file's alerts.
    """
    import io as _io
    import collectors
    import workbook
    from openpyxl import load_workbook
    device = await enrolled_device(dbs.repo)
    await dbs.repo.upsert_hospital("HOSP9X1", "Workbook clinic", "Asia/Dhaka")
    # Within the last ten minutes, so both fall on today whatever the hour.
    sid = await _clinic_session(dbs, device, "HOSP9X1", opened_ago=timedelta(minutes=9))
    other = await _clinic_session(dbs, device, "HOSP9X1", opened_ago=timedelta(seconds=30))
    async with dbs.rec.acquire() as conn:
        began = datetime.now(timezone.utc) - timedelta(minutes=8)
        await conn.execute("""
            INSERT INTO chain_entries (session_id, entry_no, entry_type, payload,
                payload_sha256, prev_hash, entry_hash, device_signature, occurred_at)
            VALUES ($1, 2, 'pause', $2::jsonb, $3, $3, $3, $3, $4),
                   ($1, 3, 'resume', $5::jsonb, $6, $6, $6, $6, $4),
                   ($1, 4, 'pause', $7::jsonb, $8, $8, $8, $8, $4)
        """, sid, json.dumps({"reason": "sensitive_personal_matter", "at": began.isoformat()}),
            os.urandom(32), began, json.dumps({"paused_seconds": 120.0}), os.urandom(32),
            json.dumps({"reason": "patient_declined",
                        "at": (began + timedelta(minutes=5)).isoformat()}), os.urandom(32))
        await conn.execute("""
            UPDATE sessions SET closed_at = $2, close_reason = 'doctor_stopped:other',
                   total_duration_seconds = 600, segment_count = 4,
                   manifest = '{"close_detail": "phone call"}'::jsonb,
                   microphones = ARRAY['Microphone Array (Realtek)']
             WHERE session_id = $1
        """, sid, began + timedelta(minutes=6))
        await conn.execute("UPDATE sessions SET microphones = ARRAY['Jabra Speak2 55'] "
                           "WHERE session_id = $1", other)
        await collectors._record(conn, email="lead9x@uni.example", event="recording_without_jabra",
                                 subject="Patient recorded without the Jabra", body="b",
                                 event_key=f"nojabra:{sid}", urgent=True, hospital_id="HOSP9X1",
                                 device_id=device["device_id"], session_id=sid)
        day = datetime.now(collectors.zone()).date()
        name, content = await workbook.build(conn, "HOSP9X1", day, "day")
    assert name == f"aimscribe_HOSP9X1_{day.isoformat()}_day.xlsx"
    book = load_workbook(_io.BytesIO(content))
    assert book.sheetnames == ["Summary", "Audio files", "Missing from CMED",
                               "Alerts per audio file"]

    summary = book["Summary"]
    head = [c.value for c in summary[5]]
    row = {head[i]: c.value for i, c in enumerate(summary[6])}
    assert row["Doctor (DID)"] == "DR9CARD" and row["Audio files"] == 2
    assert row["Files paused"] == 1 and row["Pauses"] == 2 and row["Other"] == 1
    assert row["Not Jabra"] == 1 and row["Jabra"] == 1 and row["Alerts"] == 1
    assert row["Still on doctor's PC"] == 2         # 0 of 4 pieces here; the other runs on
    assert summary.cell(row=7, column=1).value == "Total"

    files = book["Audio files"]
    head = [c.value for c in files[5]]
    rows = [{head[i]: c.value for i, c in enumerate(r)} for r in files.iter_rows(min_row=6)]
    block = [r for r in rows[:3]]
    assert block[0]["File name"] == sid and block[0]["Pauses"] == 2
    assert [r["Event"] for r in block] == ["Pause", "Pause", "Stop"]
    assert block[0]["Reason"] == "Sensitive personal matter" and block[0]["Event min"] == 2.0
    assert block[1]["Reason"] == "Patient asked to pause" and block[1]["Event min"] == 1.0
    assert block[2]["Reason"].endswith("phone call")
    assert block[0]["On doctor's PC"] == "Yes, 4 pieces waiting"
    assert block[0]["Pieces on server"] == "0 of 4"
    merged = {str(m) for m in files.merged_cells.ranges}
    assert "A6:A8" in merged                       # one block per file
    assert rows[3]["File name"] == other and rows[3]["On doctor's PC"] == "Yes, still recording"

    alerts = book["Alerts per audio file"]
    head = [c.value for c in alerts[5]]
    first = {head[i]: c.value for i, c in enumerate(alerts[6])}
    assert first["File name"] == sid and first["Alert"] == "Recorded without the Jabra"
    assert book["Missing from CMED"].cell(row=6, column=1).value.startswith("Nothing missing")


def test_pauses_pair_with_their_resumes_and_skip_the_recorders_own_holds():
    import workbook
    t = datetime(2026, 11, 20, 1, 44, tzinfo=timezone.utc)
    entries = [
        {"entry_type": "pause", "payload": {"reason": "stop_requested", "at": t.isoformat()}},
        {"entry_type": "resume", "payload": {"paused_seconds": 9}},
        {"entry_type": "pause", "payload": {"reason": "other", "reason_detail": "call",
                                            "at": t.isoformat()}},
        {"entry_type": "resume", "payload": {"paused_seconds": 120}},
        {"entry_type": "pause", "payload": {"reason": "patient_declined",
                                            "at": (t + timedelta(minutes=5)).isoformat()}},
    ]
    got = workbook.pair_pauses(entries, closed_at=t + timedelta(minutes=6))
    assert [(p["reason"], p["seconds"]) for p in got] == [("other", 120.0),
                                                         ("patient_declined", 60.0)]
    assert workbook.pause_words(got[0]) == "Other: call"


async def test_messages_are_short_with_their_circle_and_quiet_pcs_send_nothing(dbs, monkeypatch):
    """
    21 Nov, the lab's legend: every message starts with its circle and is one or
    two lines; a PC asleep between patients sends nothing (72 such alerts in a
    day, none with a recording open); the Jabra off while waiting is alerted
    only once it has stayed off two minutes; the legend reaches everyone once.
    """
    import collectors
    import watchers
    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "1:fake")
    monkeypatch.setenv("AIMS_QUIET_HOURS", "off")

    async def in_shift(*_a, **_k):
        return True

    monkeypatch.setattr(watchers, "in_shift_hours", in_shift)     # whatever the hour now
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await _card_setup(dbs, monkeypatch, client, who, "HOSP9M1", "short@gmail.example",
                          "shortlead@uni.example", 9401, 9402)
        notifier = collectors.Notifier()
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE devices SET hospital_id = 'HOSP9M1' WHERE device_id = $1",
                               device["device_id"])
            # A refusal: one orange line for the collector too, nothing about the dashboard.
            sid = await _clinic_session(dbs, device, "HOSP9M1")
            await collectors.notify(
                conn, hospital_id="HOSP9M1", event="stopped_unusually",
                subject="Recording stopped: the patient did not consent (the recording was "
                        "deleted)", body="At 12:19 the doctor stopped ...\n\nNothing to do now."
                + collectors._footer(), event_key=f"refused:{sid}", device_id=device["device_id"],
                session_id=sid)
            text = fake.sent_to(9401)[-1]["text"]
            assert text.startswith("\U0001F7E0 The patient did not consent (the recording was "
                                   "deleted) \u00b7 HOSP9M1")
            assert text.count("\n") == 1 and "dashboard" not in text

            # A PC asleep with no recording open: no alert at all.
            await conn.execute("UPDATE sessions SET closed_at = now() WHERE device_id = $1",
                               device["device_id"])
            await conn.execute("UPDATE devices SET last_seen_at = now() - interval '5 minutes', "
                               "pending_segments = 0 WHERE device_id = $1", device["device_id"])
            await notifier.silent_pcs(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event = 'pc_silent' AND hospital_id = 'HOSP9M1'")
            # ...but one that goes quiet while recording: alerted.
            await _clinic_session(dbs, device, "HOSP9M1", opened_ago=timedelta(minutes=8))
            await notifier.silent_pcs(conn)
            assert await conn.fetchval("SELECT 1 FROM collector_notifications "
                                       "WHERE event = 'pc_silent' AND hospital_id = 'HOSP9M1'")
            await conn.execute("UPDATE sessions SET closed_at = now() WHERE device_id = $1",
                               device["device_id"])

            # The Jabra off while waiting: nothing until it has stayed off two minutes.
            await conn.execute("UPDATE devices SET last_seen_at = now(), microphone_is_clinic = "
                               "TRUE, microphone = 'Jabra' WHERE device_id = $1",
                               device["device_id"])
            await notifier.idle_microphones(conn)                     # first sight
            await conn.execute("UPDATE devices SET microphone_is_clinic = FALSE, "
                               "microphone = 'IntelÂ® Smart Sound' WHERE device_id = $1",
                               device["device_id"])
            await notifier.idle_microphones(conn)
            assert not await conn.fetchval("SELECT 1 FROM collector_notifications "
                                           "WHERE event = 'jabra_not_plugged' "
                                           "AND hospital_id = 'HOSP9M1'")
            notifier.mic_pending[device["device_id"]] -= 121
            await notifier.idle_microphones(conn)
            assert await conn.fetchval("SELECT 1 FROM collector_notifications "
                                       "WHERE event = 'jabra_not_plugged' "
                                       "AND hospital_id = 'HOSP9M1'")
            card = fake.sent_to(9401)[-1]["text"]
            assert card.startswith("\U0001F534 Jabra off") and "Intel\u00ae Smart" in card
            # Back on the Jabra: one green line.
            await conn.execute("UPDATE devices SET microphone_is_clinic = TRUE "
                               "WHERE device_id = $1", device["device_id"])
            await notifier.idle_microphones(conn)
            assert fake.sent_to(9401)[-1]["text"].startswith("\U0001F7E2 Jabra plugged in")

            # The legend: once to everyone on Telegram, pinned.
            await notifier.legend(conn)
            await notifier.legend(conn)
            for chat in (9401, 9402):
                legends = [m for m in fake.sent_to(chat)
                           if m["text"].startswith("How to read AIMScribe messages")]
                assert len(legends) == 1
            assert any(m == "pinChatMessage" and p["chat_id"] == 9402 for m, p in fake.calls)


def test_a_microphone_name_windows_garbled_is_mended():
    import collectors
    assert collectors.unmangle("Microphone Array (2- IntelÂ® Sma") == \
        "Microphone Array (2- Intel\u00ae Sma"
    assert collectors.unmangle("Jabra Speak2 55") == "Jabra Speak2 55"


async def test_the_same_unusual_event_three_times_asks_for_the_hospital_manager(dbs,
                                                                               monkeypatch):
    """
    22 Nov, the lab's rule: an unusual event says "if it happens again, consult
    the hospital manager"; the third time in a day for one doctor - in a row or
    not - the collector gets a red "contact the hospital manager as soon as
    possible". Again at the sixth.
    """
    import collectors
    import watchers
    fake = _FakeTelegram()
    monkeypatch.setattr(collectors, "_telegram", fake)
    monkeypatch.setenv("AIMS_TELEGRAM_BOT_TOKEN", "1:fake")
    monkeypatch.setenv("AIMS_QUIET_HOURS", "off")
    who = {"value": "owner@uiu.example"}
    async with _with_watchers(_portal_app(dbs, monkeypatch, google_email=who)) as client:
        device = await enrolled_device(dbs.repo)
        await _card_setup(dbs, monkeypatch, client, who, "HOSP9R1", "manager@gmail.example",
                          "managerlead@uni.example", 9501, 9502)
        async with dbs.rec.acquire() as conn:
            sids = []
            for n in range(3):
                sid = await _clinic_session(dbs, device, "HOSP9R1",
                                            opened_ago=timedelta(seconds=40 - n * 10))
                sids.append(sid)
                # Seconds ago: "today" holds whatever the hour the test runs at.
                await conn.execute("UPDATE sessions SET closed_at = now() - $2::interval, "
                                   "close_reason = 'doctor_stopped:patient_left' "
                                   "WHERE session_id = $1", sid, timedelta(seconds=30 - n * 10))
                if n == 1:
                    await watchers.repeated_unusual(conn)
                    assert not fake.sent_to(9501)                  # twice: not yet
            # A different unusual event in between does not count towards this one.
            other = await _clinic_session(dbs, device, "HOSP9R1")
            await conn.execute("UPDATE sessions SET closed_at = now(), "
                               "close_reason = 'doctor_stopped:other' WHERE session_id = $1", other)
            await watchers.repeated_unusual(conn)
            await watchers.repeated_unusual(conn)                  # once only
            told = fake.sent_to(9501)
            assert len(told) == 1
            text = told[0]["text"]
            assert text.startswith("\U0001F534 Patient left the room: 3 times today")
            assert text.endswith("Contact the hospital manager as soon as possible.")
            assert "Seen" in str(told[0].get("reply_markup"))   # the collector presses Seen
            assert fake.sent_to(9502)[-1]["text"].startswith("\U0001F534 Patient left")

            # 26 Nov: three more - the same message is EDITED to "6 times today",
            # the collector's Seen button kept; nothing new is sent.
            for n in range(3):
                sid = await _clinic_session(dbs, device, "HOSP9R1",
                                            opened_ago=timedelta(seconds=9 - n * 2))
                await conn.execute("UPDATE sessions SET closed_at = now() - $2::interval, "
                                   "close_reason = 'doctor_stopped:patient_left' "
                                   "WHERE session_id = $1", sid, timedelta(seconds=6 - n * 2))
            await watchers.repeated_unusual(conn)
            await watchers.repeated_unusual(conn)
            assert len(fake.sent_to(9501)) == 1 and len(fake.sent_to(9502)) == 1
            edits = [p for m, p in fake.calls if m == "editMessageText"]
            to_collector = [p for p in edits if p["chat_id"] == 9501]
            to_researcher = [p for p in edits if p["chat_id"] == 9502]
            assert len(to_collector) == 1 and len(to_researcher) == 1
            assert "6 times today" in to_collector[0]["text"]
            assert "Seen" in str(to_collector[0].get("reply_markup"))
            assert "6 times today" in to_researcher[0]["text"]
            assert await conn.fetchval(
                "SELECT count(*) FROM collector_notifications WHERE event = 'repeated_unusual' "
                "AND hospital_id = 'HOSP9R1'") == 2          # one row per person, edited

            # The single unusual message says what to do if it repeats.
            await collectors.notify(
                conn, hospital_id="HOSP9R1", event="stopped_unusually",
                subject="Recording stopped: the patient left the room", body="b",
                event_key=f"alert:left:{sids[0]}", device_id=device["device_id"],
                session_id=sids[0])
            assert fake.sent_to(9501)[-1]["text"].endswith(
                "If it happens again, consult the hospital manager.")
