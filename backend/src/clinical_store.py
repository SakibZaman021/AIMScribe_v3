"""
The clinical database, aims_clinical (SRS 3.2 §8.7.2).

Everything CMED sends lands in intake_records first, exactly as sent, and is
then loaded field by field into the tables (SRS-CRI-06). The two steps are
separate on purpose: a body is safe the moment it is received, and a load that
fails - a constraint, a value out of range - is recorded against the body and
tried again later rather than losing it (SRS-CRI-04).

This module is the only code that reads or writes patient names.
"""
from __future__ import annotations

import datetime
import decimal
import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

import clinical_model as cm

logger = logging.getLogger(__name__)

_VISIT = """patient_id = $1 AND doctor_id = $2 AND cmed_hospital_id = $3
            AND start_time = $4 AND visit_date = $5"""


def _visit_args(visit) -> tuple:
    return (visit.patient_id, visit.doctor_id, visit.cmed_hospital_id,
            visit.start_time, visit.day)


def _json(value) -> Dict[str, Any]:
    """A JSONB column, however the driver hands it back."""
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def _plain(value):
    """Database values as JSON can carry them: no Decimal, no date objects."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        # JSONB columns come back as text from asyncpg unless a codec is set.
        return value
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _row(row, *, drop: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """One database row as a plain dictionary, empty fields left out."""
    if row is None:
        return {}
    skip = set(drop) | {"created_at", "updated_at"}
    out = {}
    for key, value in dict(row).items():
        if key in skip or value is None or value == {} or value == "":
            continue
        if key == "other" and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
            if not value:
                continue
        out[key] = _plain(value)
    return out


def _same_moment(stored, sent: Optional[str]) -> bool:
    """A stored start time (timestamptz) and CMED's text one name the same second."""
    if stored is None or not sent:
        return False
    try:
        moment = datetime.datetime.fromisoformat(str(sent).replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        return False
    return abs((stored - moment).total_seconds()) < 1


class ClinicalStore:
    def __init__(self, pool, *, separate: bool = True):
        self._pool = pool
        # False only while aims_clinical has not been set up and the recordings
        # database stands in; the server logs that loudly at startup.
        self.separate = separate

    # ------------------------------------------------------------ intake

    async def receive(self, *, kind: str, visit, hospital_id: Optional[str],
                      body: Dict[str, Any], body_sha256: bytes) -> Tuple[int, bool, int]:
        """
        Keep one request, exactly as sent. Returns (id, already there, version).

        The same body twice is one row (SRS-CHB-07). A changed prescription for
        the same visit is the next version (SRS-CHB-08); a lock on the visit
        stops two arriving together from taking the same number.
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchrow(
                    "SELECT id, version FROM intake_records WHERE kind = $1 AND body_sha256 = $2",
                    kind, body_sha256)
                if existing:
                    return int(existing["id"]), True, int(existing["version"])
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                                   f"{kind}|{visit.patient_id}|{visit.start_time}")
                version = 1
                if kind == "prescription":
                    # A prescription that says what the newest version already
                    # says is that version, whatever its bytes: a new issued_at,
                    # keys in another order. Only a real change is a new version.
                    latest = await self._latest_for_visit(conn, visit)
                    if latest is not None:
                        # The findings count too: a corrected examination is a new version.
                        if latest["fingerprint"] == cm.content_fingerprint(cm.prescription(body)):
                            return latest["record_id"], True, latest["version"]
                        version = latest["version"] + 1
                new_id = await conn.fetchval("""
                    INSERT INTO intake_records
                        (kind, cmed_hospital_id, hospital_id, patient_id, doctor_id,
                         start_time, visit_date, version, body, body_sha256)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                    ON CONFLICT ON CONSTRAINT intake_once DO NOTHING
                    RETURNING id
                """, kind, visit.cmed_hospital_id, hospital_id, visit.patient_id,
                     visit.doctor_id, visit.start_time, visit.day, version,
                     json.dumps(body, ensure_ascii=False), body_sha256)
                if new_id is None:                  # arrived in between
                    row = await conn.fetchrow(
                        "SELECT id, version FROM intake_records "
                        "WHERE kind = $1 AND body_sha256 = $2", kind, body_sha256)
                    return int(row["id"]), True, int(row["version"])
                return int(new_id), False, version

    async def _latest_for_visit(self, conn, visit) -> Optional[Dict[str, Any]]:
        """
        The newest prescription held for one visit, received or loaded: its
        version, its fingerprint and the record that carried it. Both places
        are read because a version can be in either - received and not yet
        loaded, or loaded from an API 2 that brought it as a previous visit.
        """
        best: Optional[Dict[str, Any]] = None
        row = await conn.fetchrow(
            f"SELECT id, version, body FROM intake_records "
            f"WHERE kind = 'prescription' AND {_VISIT} ORDER BY version DESC LIMIT 1",
            *_visit_args(visit))
        if row is not None:
            body = row["body"]
            if isinstance(body, str):
                body = json.loads(body)
            best = {"version": int(row["version"]), "record_id": int(row["id"]),
                    "fingerprint": cm.content_fingerprint(cm.prescription(body))}
        loaded = await conn.fetchrow("""
            SELECT p.prescription_id, p.version, p.intake_id
              FROM prescriptions p JOIN encounters e USING (encounter_id)
             WHERE e.patient_id = $1 AND e.doctor_id = $2 AND e.cmed_hospital_id = $3
               AND e.start_time = $4 AND e.visit_date = $5
             ORDER BY p.version DESC LIMIT 1
        """, *_visit_args(visit))
        if loaded is not None and (best is None or loaded["version"] > best["version"]):
            best = {"version": int(loaded["version"]), "record_id": loaded["intake_id"],
                    "fingerprint": await self._fingerprint_of(conn, loaded["prescription_id"],
                                                              content=True)}
        return best

    @staticmethod
    async def _fingerprint_of(conn, prescription_id, *, content: bool = False) -> str:
        """
        The fingerprint of a prescription as the tables hold it - the one CMED
        computes - or, with `content`, with its findings too (what decides a
        new version).
        """
        row = await conn.fetchrow(
            "SELECT advice, follow_up_date, notes FROM prescriptions "
            "WHERE prescription_id = $1", prescription_id)
        items = await conn.fetch(
            "SELECT drug, dose, frequency, duration, instructions FROM prescription_items "
            "WHERE prescription_id = $1 ORDER BY line_no", prescription_id)
        diagnoses = await conn.fetch(
            "SELECT text FROM diagnoses WHERE prescription_id = $1 ORDER BY line_no",
            prescription_id)
        investigations = await conn.fetch(
            "SELECT name FROM investigations WHERE prescription_id = $1 ORDER BY line_no",
            prescription_id)
        held = cm.Prescription(
            issued_at=None, advice=row["advice"], follow_up_date=row["follow_up_date"],
            notes=row["notes"], raw={},
            items=[cm.Item(line_no=n, **dict(i)) for n, i in enumerate(items, start=1)],
            diagnoses=[d["text"] for d in diagnoses],
            investigations=[i["name"] for i in investigations])
        if content:
            held.findings = [
                cm.Finding(f["section"], f["item"], f["value"], _json(f["detail"]))
                for f in await conn.fetch(
                    "SELECT section, item, value, detail FROM consultation_findings "
                    "WHERE prescription_id = $1 ORDER BY line_no", prescription_id)]
            return cm.content_fingerprint(held)
        return cm.fingerprint(held)

    async def _latest_of_encounter(self, conn, encounter_id) -> Optional[Dict[str, Any]]:
        row = await conn.fetchrow(
            "SELECT prescription_id, version, intake_id FROM prescriptions "
            "WHERE encounter_id = $1 ORDER BY version DESC LIMIT 1", encounter_id)
        if row is None:
            return None
        return {"version": int(row["version"]), "record_id": row["intake_id"],
                "fingerprint": await self._fingerprint_of(conn, row["prescription_id"],
                                                          content=True)}

    async def quarantine(self, *, kind: str, raw: str, problems: List[Dict[str, str]]) -> int:
        async with self._pool.acquire() as conn:
            return int(await conn.fetchval(
                "INSERT INTO intake_quarantine (kind, raw, problems) VALUES ($1,$2,$3) "
                "RETURNING id", kind, raw, json.dumps(problems, ensure_ascii=False)))

    # ------------------------------------------------------------ loading

    async def load(self, intake_id: int) -> bool:
        """Load one received body into the tables. False, and recorded, if it fails."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM intake_records WHERE id = $1", intake_id)
            if row is None:
                return False
            body = row["body"]
            if isinstance(body, str):
                body = json.loads(body)
            try:
                async with conn.transaction():
                    if row["kind"] == "patient_information":
                        await self._load_patient_information(conn, row, body)
                    else:
                        await self._load_prescription(conn, row, body)
                    await conn.execute(
                        "UPDATE intake_records SET loaded_at = now(), load_error = NULL "
                        "WHERE id = $1", intake_id)
                return True
            except Exception as exc:
                logger.warning("Could not load clinical record %s: %s", intake_id, exc)
                await conn.execute("UPDATE intake_records SET load_error = $2 WHERE id = $1",
                                   intake_id, str(exc)[:500])
                return False

    async def load_pending(self, limit: int = 50) -> int:
        """Retry bodies that have not loaded yet. Called by the sweep."""
        async with self._pool.acquire() as conn:
            ids = [r["id"] for r in await conn.fetch(
                "SELECT id FROM intake_records WHERE loaded_at IS NULL ORDER BY id LIMIT $1",
                limit)]
        loaded = 0
        for intake_id in ids:
            loaded += await self.load(intake_id)
        return loaded

    @staticmethod
    async def _ensure_patient(conn, patient_id: str, d: Optional[cm.Demographics]) -> None:
        if d is None:
            await conn.execute(
                "INSERT INTO patients (patient_id) VALUES ($1) ON CONFLICT DO NOTHING",
                patient_id)
            return
        # A known sex is kept, whatever a later visit says: 2 Jan 2027, CMED
        # sent the other sex for 3 of 19,066 patients on a second visit, and
        # those visits were never filed. The visit keeps the sex CMED sent
        # (encounter_demographics), the patient keeps the first, and the
        # Patients page marks the two for review. Only CMED can say which is right.
        await conn.execute("""
            INSERT INTO patients (patient_id, sex, full_name, date_of_birth, phone, address)
            VALUES ($1,$2,$3,$4,$5,$6)
            ON CONFLICT (patient_id) DO UPDATE SET
                sex = CASE WHEN patients.sex = 'unknown' THEN EXCLUDED.sex
                           ELSE patients.sex END,
                full_name = COALESCE(EXCLUDED.full_name, patients.full_name),
                date_of_birth = COALESCE(EXCLUDED.date_of_birth, patients.date_of_birth),
                phone = COALESCE(EXCLUDED.phone, patients.phone),
                address = COALESCE(EXCLUDED.address, patients.address)
        """, patient_id, d.sex, d.full_name, d.date_of_birth, d.phone, d.address)

    @staticmethod
    async def _encounter(conn, row, *, source: str, start_time: str, visit_date,
                         patient_information_id: Optional[int] = None) -> Any:
        if source == "live":
            # This visit may already be here, brought earlier as another
            # visit's previous_visit with these same five fields. It becomes
            # the live visit rather than a second row for one consultation.
            await conn.execute("""
                UPDATE encounters e SET source = 'live'
                 WHERE e.patient_id = $1 AND e.doctor_id = $2 AND e.cmed_hospital_id = $3
               AND e.start_time = $4 AND e.visit_date = $5 AND e.source = 'previous_visit'
                   AND NOT EXISTS (
                       SELECT 1 FROM encounters l
                        WHERE l.patient_id = $1 AND l.doctor_id = $2
                          AND l.cmed_hospital_id = $3 AND l.start_time = $4
                          AND l.visit_date = $5 AND l.source = 'live')
            """, row["patient_id"], row["doctor_id"], row["cmed_hospital_id"],
                 start_time, visit_date)
        return await conn.fetchval("""
            INSERT INTO encounters
                (patient_id, doctor_id, hospital_id, cmed_hospital_id, start_time,
                 visit_date, source, patient_information_id)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT ON CONSTRAINT encounter_once DO UPDATE SET
                hospital_id = COALESCE(EXCLUDED.hospital_id, encounters.hospital_id),
                patient_information_id = COALESCE(EXCLUDED.patient_information_id,
                                                  encounters.patient_information_id)
            RETURNING encounter_id
        """, row["patient_id"], row["doctor_id"], row["hospital_id"],
             row["cmed_hospital_id"], start_time, visit_date, source,
             patient_information_id)

    async def _load_patient_information(self, conn, row, body: Dict[str, Any]) -> None:
        info = cm.patient_information(body)
        d = info.demographics
        await self._ensure_patient(conn, row["patient_id"], d)
        encounter = await self._encounter(conn, row, source="live",
                                          start_time=row["start_time"],
                                          visit_date=row["visit_date"],
                                          patient_information_id=row["id"])
        await conn.execute("""
            INSERT INTO encounter_demographics
                (encounter_id, full_name, sex, age_years, date_of_birth, phone, address)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT (encounter_id) DO UPDATE SET
                full_name = EXCLUDED.full_name, sex = EXCLUDED.sex,
                age_years = EXCLUDED.age_years, date_of_birth = EXCLUDED.date_of_birth,
                phone = EXCLUDED.phone, address = EXCLUDED.address
        """, encounter, d.full_name, d.sex, d.age_years, d.date_of_birth, d.phone, d.address)

        p = info.paramedic
        if p is not None:
            await conn.execute("""
                INSERT INTO paramedic_observations
                    (encounter_id, recorded_at, weight_kg, height_cm, blood_pressure,
                     systolic, diastolic, pulse_bpm, temperature_c, spo2_percent, notes, other)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                ON CONFLICT (encounter_id) DO UPDATE SET
                    recorded_at = EXCLUDED.recorded_at, weight_kg = EXCLUDED.weight_kg,
                    height_cm = EXCLUDED.height_cm, blood_pressure = EXCLUDED.blood_pressure,
                    systolic = EXCLUDED.systolic, diastolic = EXCLUDED.diastolic,
                    pulse_bpm = EXCLUDED.pulse_bpm, temperature_c = EXCLUDED.temperature_c,
                    spo2_percent = EXCLUDED.spo2_percent, notes = EXCLUDED.notes,
                    other = EXCLUDED.other
            """, encounter, p.recorded_at, p.weight_kg, p.height_cm, p.blood_pressure,
                 p.systolic, p.diastolic, p.pulse_bpm, p.temperature_c, p.spo2_percent,
                 p.notes, json.dumps(p.other, ensure_ascii=False))

        # One row in the table for the patient's sex; the database refuses the
        # other (SRS-DBA-06), so a visit sent with the other sex gets no row
        # here: what CMED sent stays whole in intake_records. The fields
        # themselves are OD-15.
        saved = await conn.fetchval("SELECT sex FROM patients WHERE patient_id = $1",
                                    row["patient_id"])
        if d.sex in ("female", "male") and d.sex != saved:
            logger.warning("Clinical record %s: CMED sent another sex than the one saved for "
                           "this patient; filed as sent, for review", row["id"])
        elif d.sex in ("female", "male"):
            table = f"{d.sex}_details"
            details = info.female_details if d.sex == "female" else info.male_details
            await conn.execute(f"""
                INSERT INTO {table} (encounter_id, patient_id, details)
                VALUES ($1, $2, $3)
                ON CONFLICT (encounter_id) DO UPDATE SET details = EXCLUDED.details
            """, encounter, row["patient_id"], json.dumps(details, ensure_ascii=False))

        if info.previous is not None:
            await self._load_previous(conn, row, info.previous)

    @staticmethod
    def _previous_identity(row, pv: cm.PreviousVisit) -> Tuple[str, str, str, Optional[str]]:
        """The doctor, CMED clinic, start time and AIMS LAB clinic an older visit is filed under."""
        if pv.identified:
            hospital_id = row["hospital_id"] if pv.cmed_hospital_id == row["cmed_hospital_id"] \
                else None
            return pv.doctor_id, pv.cmed_hospital_id, pv.start_time, hospital_id
        # The date-only shape names no doctor. Filed under UNKNOWN, never under
        # today's doctor, who may not have seen the patient then.
        return (cm.UNKNOWN, cm.UNKNOWN,
                cm.previous_start_time(pv.visit_date, row["start_time"]), None)

    @staticmethod
    def foreign(row, pv: cm.PreviousVisit) -> bool:
        """The earlier visit named in this API 2 was at another CMED hospital."""
        return bool(pv.identified and pv.cmed_hospital_id != row["cmed_hospital_id"])

    @staticmethod
    async def _find_encounter(conn, patient_id: str, doctor: str, clinic: str, start: str,
                              visit_date) -> Any:
        """A visit by its five fields: live if recorded, else one an earlier API 2 brought."""
        return await conn.fetchval("""
            SELECT encounter_id FROM encounters e
             WHERE e.patient_id = $1 AND e.doctor_id = $2 AND e.cmed_hospital_id = $3
               AND e.start_time = $4 AND e.visit_date = $5
             ORDER BY (e.source = 'live') DESC LIMIT 1
        """, patient_id, doctor, clinic, start, visit_date)

    async def _load_previous(self, conn, row, pv: cm.PreviousVisit) -> None:
        """
        An older prescription CMED sent inside API 2. The same one again is
        never stored twice; a changed one becomes that visit's next version,
        and the newest is the one read (SRS-CRI-02).
        """
        fp = cm.content_fingerprint(pv.prescription)
        doctor, clinic, start, hospital_id = self._previous_identity(row, pv)
        if not pv.identified:
            # Without a doctor or a time, a prescription already held for any
            # visit that day is the same prescription.
            for e in await conn.fetch(
                    "SELECT encounter_id FROM encounters WHERE patient_id = $1 "
                    "AND visit_date = $2", row["patient_id"], pv.visit_date):
                latest = await self._latest_of_encounter(conn, e["encounter_id"])
                if latest is not None and latest["fingerprint"] == fp:
                    return
        # The same lock an API 3 for that visit takes, so the two never number
        # a version alike.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                           f"prescription|{row['patient_id']}|{start}")
        encounter = await self._find_encounter(conn, row["patient_id"], doctor, clinic,
                                               start, pv.visit_date)
        if encounter is None:
            encounter = await conn.fetchval("""
                INSERT INTO encounters
                    (patient_id, doctor_id, hospital_id, cmed_hospital_id, start_time,
                     visit_date, source, patient_information_id)
                VALUES ($1,$2,$3,$4,$5,$6,'previous_visit',$7)
                RETURNING encounter_id
            """, row["patient_id"], doctor, hospital_id, clinic, start, pv.visit_date,
                row["id"])
        latest = await self._latest_of_encounter(conn, encounter)
        if latest is not None and latest["fingerprint"] == fp:
            return
        if latest is not None and self.foreign(row, pv):
            # Another hospital's visit, already held: history sent by this
            # hospital may fill a gap but never rewrite that hospital's own
            # prescription. A stolen credential for one clinic cannot alter
            # another clinic's records this way.
            logger.warning("previous_visit from %s would change a prescription held for %s;"
                           " not stored", row["cmed_hospital_id"], pv.cmed_hospital_id)
            return
        received = await conn.fetchval("""
            SELECT COALESCE(MAX(version), 0) FROM intake_records
             WHERE kind = 'prescription' AND patient_id = $1 AND doctor_id = $2
               AND cmed_hospital_id = $3 AND start_time = $4 AND visit_date = $5
        """, row["patient_id"], doctor, clinic, start, pv.visit_date)
        version = max(latest["version"] if latest else 0, int(received)) + 1
        await self._store_prescription(conn, encounter, pv.prescription,
                                       version=version, intake_id=row["id"])

    async def previous_visit_outcome(self, intake_id: int) -> Dict[str, Any]:
        """
        What became of the previous_visit an API 2 carried, for the reply.
        Read back from the tables rather than remembered, so it is the same
        answer however often it is asked, and it never claims more than was
        stored: a body that has not loaded yet is PENDING.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM intake_records WHERE id = $1", intake_id)
            if row is None or row["kind"] != "patient_information":
                return {"status": "NOT_SENT"}
            body = row["body"]
            if isinstance(body, str):
                body = json.loads(body)
            pv = cm.previous_visit(body)
            if pv is None:
                return {"status": "NOT_SENT"}
            if row["loaded_at"] is None:
                return {"status": "PENDING"}
            stored = await conn.fetchval(
                "SELECT MAX(version) FROM prescriptions WHERE intake_id = $1", intake_id)
            if not pv.identified:
                return {"status": "UNIDENTIFIED", "stored": stored is not None,
                        "version": stored, "record_id": str(intake_id) if stored else None}
            if stored is not None:
                return {"status": "STORED" if stored == 1 else "UPDATED",
                        "version": stored, "record_id": str(intake_id)}
            doctor, clinic, start, _ = self._previous_identity(row, pv)
            encounter = await self._find_encounter(conn, row["patient_id"], doctor, clinic,
                                                   start, pv.visit_date)
            latest = await self._latest_of_encounter(conn, encounter) if encounter else None
            if latest is not None and self.foreign(row, pv) \
                    and latest["fingerprint"] != cm.content_fingerprint(pv.prescription):
                return {"status": "NOT_PERMITTED", "version": latest["version"],
                        "reason": "that visit belongs to another hospital and is held "
                                  "already; only that hospital may change it"}
            return {"status": "ALREADY_STORED",
                    "version": latest["version"] if latest else None,
                    "record_id": str(latest["record_id"])
                    if latest and latest["record_id"] else None}

    async def _load_prescription(self, conn, row, body: Dict[str, Any]) -> None:
        # A prescription may arrive before API 2 (SRS-CHB-09): the patient and
        # the visit are created now and filled in when API 2 lands.
        await self._ensure_patient(conn, row["patient_id"], None)
        encounter = await self._encounter(conn, row, source="live",
                                          start_time=row["start_time"],
                                          visit_date=row["visit_date"])
        await self._store_prescription(conn, encounter, cm.prescription(body),
                                       version=row["version"], intake_id=row["id"])

    @staticmethod
    async def _store_prescription(conn, encounter, p: cm.Prescription, *, version: int,
                                  intake_id: int) -> None:
        prescription_id = await conn.fetchval("""
            INSERT INTO prescriptions
                (encounter_id, version, issued_at, advice, follow_up_date, notes,
                 raw_json, intake_id)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT ON CONSTRAINT prescription_version_once DO NOTHING
            RETURNING prescription_id
        """, encounter, version, p.issued_at, p.advice, p.follow_up_date, p.notes,
             json.dumps(p.raw, ensure_ascii=False), intake_id)
        if prescription_id is None:
            return                                  # already loaded
        await conn.executemany("""
            INSERT INTO prescription_items
                (prescription_id, line_no, drug, dose, frequency, duration, instructions)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
        """, [(prescription_id, i.line_no, i.drug, i.dose, i.frequency, i.duration,
               i.instructions) for i in p.items])
        await conn.executemany(
            "INSERT INTO diagnoses (prescription_id, line_no, text) VALUES ($1,$2,$3)",
            [(prescription_id, n, t) for n, t in enumerate(p.diagnoses, start=1)])
        await conn.executemany(
            "INSERT INTO investigations (prescription_id, line_no, name) VALUES ($1,$2,$3)",
            [(prescription_id, n, t) for n, t in enumerate(p.investigations, start=1)])
        await conn.executemany("""
            INSERT INTO consultation_findings
                (prescription_id, line_no, section, item, value, detail)
            VALUES ($1,$2,$3,$4,$5,$6)
        """, [(prescription_id, n, f.section, f.item, f.value,
               json.dumps(f.detail, ensure_ascii=False, default=str))
              for n, f in enumerate(p.findings, start=1)])

    # ------------------------------------------------------------ linking

    async def prescribed(self, visits) -> set:
        """
        Which of these visits have a prescription (API 3b) here: the strongest
        evidence of who was consulted, when the recorder missed the 3a signal.
        Returns their patient ids.
        """
        found = set()
        async with self._pool.acquire() as conn:
            for visit in visits:
                if await conn.fetchval(
                        f"SELECT 1 FROM intake_records WHERE kind = 'prescription' "
                        f"AND {_VISIT} LIMIT 1", *_visit_args(visit)):
                    found.add(visit.patient_id)
        return found

    async def intake_for_visit(self, visit) -> Optional[Dict[str, Any]]:
        """
        The newest API 2 (else API 3) CMED's server sent for these five fields,
        whatever clinic it was filed under - a message that arrived before its
        CMED code was linked to a clinic is filed under none.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT id, kind FROM intake_records
                 WHERE patient_id = $1 AND doctor_id = $2 AND cmed_hospital_id = $3
                   AND start_time = $4 AND visit_date = $5
                 ORDER BY (kind = 'patient_information') DESC, id DESC
                 LIMIT 1
            """, visit.patient_id, visit.doctor_id, visit.cmed_hospital_id,
                visit.start_time, visit.day)
        return dict(row) if row else None

    async def link_visit_recording(self, *, cmed_hospital_id: str, visit_id: Optional[str],
                                   patient_id: str, session_id: str) -> bool:
        """Interface 4's visit row names its recording (patient_visit.aims_id)."""
        if not visit_id:
            return False
        async with self._pool.acquire() as conn:
            done = await conn.fetchval("""
                UPDATE patient_visit SET aims_id = $4, updated_at = now()
                 WHERE hospital_id = $1 AND visit_id = $2 AND hospital_patient_id = $3
                   AND aims_id IS DISTINCT FROM $4
                RETURNING id
            """, cmed_hospital_id, visit_id, patient_id, session_id)
        return done is not None

    async def link_session(self, visit, *, session_id: str, file_stem: Optional[str],
                           hospital_id: Optional[str]) -> bool:
        """Tie the visit to its recording by the shared file name (SRS-DBA-21)."""
        async with self._pool.acquire() as conn:
            linked = await conn.fetchval(f"""
                UPDATE encounters
                   SET session_id = $6, file_stem = $7,
                       hospital_id = COALESCE($8, hospital_id)
                 WHERE {_VISIT} AND source = 'live'
                RETURNING encounter_id
            """, *_visit_args(visit), session_id, file_stem, hospital_id)
        return linked is not None

    # ------------------------------------------------------------ refusal

    async def record_visit_object(self, *, visit_key: str, patient_id: str, doctor_id: str,
                                  visit_id: Optional[str], hospital_id: Optional[str],
                                  session_id: str, part_no: Optional[int], kind: str,
                                  object_key: str, version: int,
                                  byte_length: Optional[int]) -> bool:
        """One file of a visit in the cloud archive (clinical/006). Once per object."""
        async with self._pool.acquire() as conn:
            added = await conn.fetchval("""
                INSERT INTO visit_objects (visit_key, patient_id, doctor_id, visit_id,
                                           hospital_id, session_id, part_no, kind,
                                           object_key, version, bytes)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                ON CONFLICT (object_key) DO NOTHING
                RETURNING id
            """, visit_key, patient_id, doctor_id, visit_id, hospital_id, session_id,
                part_no, kind, object_key, version, byte_length)
        return added is not None

    async def message_times(self, visits: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """
        When CMED's API 2 and API 3 first reached us, for each visit given as
        {key, cmed_hospital_id, visit_id, patient_id, start_time}: by CMED's
        visit_id (interface 4), else by patient and start time (the older
        copy). Two queries, whatever the number of visits. Times only:
        nothing clinical leaves this database.
        """
        out: Dict[str, Dict[str, Any]] = {}
        if not visits:
            return out
        by_id = [v for v in visits if v.get("visit_id") and v.get("cmed_hospital_id")]
        by_fields = [v for v in visits if v.get("patient_id") and v.get("start_time")
                     and v.get("cmed_hospital_id")]

        def keep(key, api2, api3):
            have = out.setdefault(key, {"api2_at": None, "api3_at": None})
            for name, value in (("api2_at", api2), ("api3_at", api3)):
                if value is not None and (have[name] is None or value < have[name]):
                    have[name] = value

        async with self._pool.acquire() as conn:
            if by_id:
                rows = await conn.fetch("""
                    SELECT pv.hospital_id, pv.visit_id, pv.hospital_patient_id,
                           pv.start_time, pv.patient_information_at, pv.prescription_at
                      FROM patient_visit pv
                      JOIN unnest($1::text[], $2::text[]) AS w(code, visit)
                        ON pv.hospital_id = w.code AND pv.visit_id = w.visit
                """, [v["cmed_hospital_id"] for v in by_id], [v["visit_id"] for v in by_id])
                found = {(r["hospital_id"], r["visit_id"]): r for r in rows}
                for v in by_id:
                    r = found.get((v["cmed_hospital_id"], v["visit_id"]))
                    # 18 Nov: a visit_id alone is not enough. CMED's Karail system
                    # sends one visit_id for a patient's every consultation, so
                    # the message counts only when it is this consultation's:
                    # the same patient and the same start time, to the second.
                    if r is not None and r["hospital_patient_id"] == v.get("patient_id")                             and _same_moment(r["start_time"], v.get("start_time")):
                        keep(v["key"], r["patient_information_at"], r["prescription_at"])
            if by_fields:
                rows = await conn.fetch("""
                    SELECT i.cmed_hospital_id, i.patient_id, i.start_time,
                           min(i.received_at) FILTER (WHERE i.kind = 'patient_information')
                               AS api2,
                           min(i.received_at) FILTER (WHERE i.kind = 'prescription') AS api3
                      FROM intake_records i
                      JOIN unnest($1::text[], $2::text[], $3::text[]) AS w(code, patient, start)
                        ON i.cmed_hospital_id = w.code AND i.patient_id = w.patient
                       AND i.start_time = w.start
                     GROUP BY 1, 2, 3
                """, [v["cmed_hospital_id"] for v in by_fields],
                    [v["patient_id"] for v in by_fields], [v["start_time"] for v in by_fields])
                found = {(r["cmed_hospital_id"], r["patient_id"], r["start_time"]): r
                         for r in rows}
                for v in by_fields:
                    r = found.get((v["cmed_hospital_id"], v["patient_id"], v["start_time"]))
                    if r is not None:
                        keep(v["key"], r["api2"], r["api3"])
        for key in [v["key"] for v in visits]:
            out.setdefault(key, {"api2_at": None, "api3_at": None})
        return out

    async def visit_id_for(self, cmed_hospital_id: str, patient_id: str,
                           start_time: str) -> Optional[str]:
        """CMED's visit_id for a visit, from its interface-4 messages."""
        try:
            moment = datetime.datetime.fromisoformat(str(start_time).replace("Z", "+00:00"))
        except ValueError:
            return None
        async with self._pool.acquire() as conn:
            return await conn.fetchval("""
                SELECT visit_id FROM patient_visit
                 WHERE hospital_id = $1 AND hospital_patient_id = $2
                   AND start_time = $3::timestamptz
                 ORDER BY id DESC LIMIT 1
            """, cmed_hospital_id, patient_id, moment)

    async def forget_object(self, object_key: str) -> int:
        """A file removed from the archive (moved on): its register row goes."""
        async with self._pool.acquire() as conn:
            done = await conn.execute("DELETE FROM visit_objects WHERE object_key = $1",
                                      object_key)
        return int(done.split()[-1]) if done else 0

    async def forget_session_objects(self, session_id: str) -> int:
        """A refused or expired recording: its files are erased, so is their register."""
        async with self._pool.acquire() as conn:
            done = await conn.execute("DELETE FROM visit_objects WHERE session_id = $1",
                                      session_id)
        return int(done.split()[-1]) if done else 0

    async def visit_folder(self, patient_id: str) -> List[Dict[str, Any]]:
        """Every visit of one patient, newest first (clinical/006 patient_folder)."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM patient_folder($1)", patient_id)
        return [dict(r) for r in rows]

    async def erase_visit(self, visit) -> int:
        """
        The patient refused (SRS-CNS-04): remove everything CMED sent for this
        visit, the visit, the older visits it brought with it, and the patient
        themselves if nothing else is held about them.
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                intake_ids = [r["id"] for r in await conn.fetch(
                    f"SELECT id FROM intake_records WHERE {_VISIT}", *_visit_args(visit))]
                if intake_ids:
                    await conn.execute(
                        "DELETE FROM encounters WHERE source = 'previous_visit' "
                        "AND patient_information_id = ANY($1::bigint[])", intake_ids)
                await conn.execute(f"DELETE FROM encounters WHERE {_VISIT} AND source = 'live'",
                                   *_visit_args(visit))
                removed = await conn.execute(
                    f"DELETE FROM intake_records WHERE {_VISIT}", *_visit_args(visit))
                await conn.execute("""
                    DELETE FROM patients p WHERE p.patient_id = $1
                       AND NOT EXISTS (SELECT 1 FROM encounters e WHERE e.patient_id = p.patient_id)
                """, visit.patient_id)
        return int(removed.split()[-1]) if removed else 0

    # ------------------------------------------------------------ reading

    async def visits_for(self, patient_id: str, *, actor: str, limit: int = 50,
                         before=None, after_key=None,
                         hospitals: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        The visits held for one patient, newest first, each with the
        fingerprint of its newest prescription - identifiers only, never
        clinical content. CMED compares fingerprints to decide whether a
        previous_visit is worth sending. The read is logged (SRS-DBA-18).

        Paged on the full sort key (date, start time, row), not the date: a
        page that ended part-way through a day used to skip the rest of that
        day, because the next page asked only for earlier dates.
        """
        key = after_key or (None, None, None)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT encounter_id, patient_id, doctor_id, cmed_hospital_id, start_time,
                       visit_date, source, created_at
                  FROM encounters
                 WHERE patient_id = $1 AND ($2::date IS NULL OR visit_date < $2::date)
                   AND ($4::date IS NULL
                        OR (visit_date, start_time, encounter_id)
                           < ($4::date, $5::text, $6::uuid))
                   AND ($7::text[] IS NULL OR cmed_hospital_id = ANY($7::text[]))
                 ORDER BY visit_date DESC, start_time DESC, encounter_id DESC
                 LIMIT $3
            """, patient_id, before, limit, *key, hospitals)
            visits = [await self._visit_summary(conn, r) for r in rows]
        await self.log_access(actor=actor, action="list_visits", patient_id=patient_id,
                              detail={"returned": len(visits), "limit": limit,
                                      "before": _plain(before)})
        return visits

    async def _visit_summary(self, conn, r) -> Dict[str, Any]:
        """One held visit, identifiers and its newest prescription's fingerprint only."""
        latest = await conn.fetchrow(
            "SELECT prescription_id, version, created_at FROM prescriptions "
            "WHERE encounter_id = $1 ORDER BY version DESC LIMIT 1", r["encounter_id"])
        return {
            "_key": (r["visit_date"], r["start_time"], r["encounter_id"]),
            "patient_id": r["patient_id"], "doctor_id": r["doctor_id"],
            "hospital_id": r["cmed_hospital_id"], "start_time": r["start_time"],
            "date": r["visit_date"].isoformat(), "source": r["source"],
            "prescription_version": int(latest["version"]) if latest else None,
            "prescription_fingerprint": (
                await self._fingerprint_of(conn, latest["prescription_id"])
                if latest else None),
            "received_at": _plain(latest["created_at"] if latest else r["created_at"]),
        }

    async def encounter_by_id(self, encounter_id: str, *, actor: str,
                              hospitals: Optional[List[str]] = None
                              ) -> Optional[Dict[str, Any]]:
        """One visit by its id, only if it was at one of `hospitals`. The read is logged."""
        async with self._pool.acquire() as conn:
            r = await conn.fetchrow("""
                SELECT encounter_id, patient_id, doctor_id, cmed_hospital_id, start_time,
                       visit_date, source, created_at
                  FROM encounters
                 WHERE encounter_id = $1::uuid
                   AND ($2::text[] IS NULL OR cmed_hospital_id = ANY($2::text[]))
            """, encounter_id, hospitals)
            found = await self._visit_summary(conn, r) if r else None
        if found:
            await self.log_access(actor=actor, action="read_encounter",
                                  patient_id=found["patient_id"],
                                  detail={"encounter_id": encounter_id})
        return found

    async def log_access(self, *, actor: str, action: str, patient_id: Optional[str],
                         detail: Optional[Dict[str, Any]] = None) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO clinical_access_log (actor, action, patient_id, detail) "
                "VALUES ($1,$2,$3,$4)", actor, action, patient_id,
                json.dumps(detail or {}, ensure_ascii=False))

    async def json_document(self, visit, *, actor: str) -> Dict[str, Any]:
        """
        Everything CMED holds about one visit, as the JSON that is written
        beside the recording and travels with it into the cloud copy
        (SRS 3.2 §8.8, SRS-CRI-05).

        Built from the loaded tables rather than the stored body, so it shows
        what the database actually holds - if a field was refused on load, it is
        missing here too, and the mismatch is visible instead of hidden.
        """
        await self.log_access(actor=actor, action="read_visit_json",
                              patient_id=visit.patient_id)
        async with self._pool.acquire() as conn:
            encounter = await conn.fetchrow(
                f"SELECT * FROM encounters WHERE {_VISIT} AND source = 'live'",
                *_visit_args(visit))
            if encounter is None:
                return {}
            eid = encounter["encounter_id"]
            patient = await conn.fetchrow(
                "SELECT patient_id, sex FROM patients WHERE patient_id = $1",
                visit.patient_id)
            demographics = await conn.fetchrow(
                "SELECT * FROM encounter_demographics WHERE encounter_id = $1", eid)
            paramedic = await conn.fetchrow(
                "SELECT * FROM paramedic_observations WHERE encounter_id = $1", eid)
            sex = (patient or {}).get("sex") or "unknown"
            details = None
            if sex in ("female", "male"):
                details = await conn.fetchval(
                    f"SELECT details FROM {sex}_details WHERE encounter_id = $1", eid)
            prescription = await self._prescription_json(conn, eid)
            earlier = await conn.fetchrow("""
                SELECT encounter_id, visit_date FROM encounters
                 WHERE patient_id = $1
                   AND (visit_date, start_time) < ($2::date, $3)
                 ORDER BY visit_date DESC, start_time DESC LIMIT 1
            """, visit.patient_id, visit.day, visit.start_time)
            previous = None
            if earlier is not None:
                previous = {
                    "date": _plain(earlier["visit_date"]),
                    "prescription": await self._prescription_json(
                        conn, earlier["encounter_id"]),
                }

        document: Dict[str, Any] = {
            "patient": {"patient_id": visit.patient_id, "sex": sex,
                        **_row(demographics, drop=("encounter_id", "sex"))},
            "visit": {"doctor_id": visit.doctor_id,
                      "hospital_id": encounter["hospital_id"],
                      "cmed_hospital_id": visit.cmed_hospital_id,
                      "start_time": visit.start_time,
                      "visit_date": _plain(visit.day)},
            "paramedic": _row(paramedic, drop=("encounter_id",)),
            "previous_visit": previous,
            "prescription": prescription,
        }
        if isinstance(details, str):
            try:
                details = json.loads(details)
            except ValueError:
                details = None
        if details:
            document[f"{sex}_details"] = _plain(details)
        return document

    @staticmethod
    async def _prescription_json(conn, encounter_id) -> Optional[Dict[str, Any]]:
        """The latest version for one encounter, with its medicines."""
        row = await conn.fetchrow(
            "SELECT * FROM prescriptions WHERE encounter_id = $1 "
            "ORDER BY version DESC LIMIT 1", encounter_id)
        if row is None:
            return None
        pid = row["prescription_id"]
        items = await conn.fetch(
            "SELECT line_no, drug, dose, frequency, duration, instructions "
            "FROM prescription_items WHERE prescription_id = $1 ORDER BY line_no", pid)
        diagnoses = await conn.fetch(
            "SELECT text FROM diagnoses WHERE prescription_id = $1 ORDER BY line_no", pid)
        investigations = await conn.fetch(
            "SELECT name FROM investigations WHERE prescription_id = $1 ORDER BY line_no",
            pid)
        findings = await conn.fetch(
            "SELECT section, item, value, detail FROM consultation_findings "
            "WHERE prescription_id = $1 ORDER BY line_no", pid)
        return {
            "version": row["version"],
            "issued_at": _plain(row["issued_at"]),
            "advice": row["advice"],
            "follow_up_date": _plain(row["follow_up_date"]),
            "notes": row["notes"],
            "diagnoses": [d["text"] for d in diagnoses],
            "investigations": [i["name"] for i in investigations],
            "items": [_row(i) for i in items],
            "findings": [{"section": f["section"], "item": f["item"], "value": f["value"],
                          "detail": _json(f["detail"])} for f in findings],
        }

    async def prescription_for(self, patient_id: str, *, which: str,
                               actor: str) -> Optional[Dict[str, Any]]:
        """current or previous prescription (SRS-DBA-08). Every read is logged."""
        view = {"current": "current_prescription",
                "previous": "previous_prescription"}[which]
        await self.log_access(actor=actor, action=f"read_{which}_prescription",
                              patient_id=patient_id)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(f"SELECT * FROM {view} WHERE patient_id = $1",
                                      patient_id)
        return dict(row) if row else None


__all__ = ["ClinicalStore"]
