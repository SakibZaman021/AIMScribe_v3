"""
SRS 3.2 on the existing server: grants, confirmation, Channel B, refusals and
receipts on custody.

The endpoint functions run for real against an in-memory repository and a fake
bucket, so every rule here is exercised in the code that ships - only Postgres
and R2 are stood in. Grants are checked with the recorder's own verifier, so a
passing test also proves the two sides agree on the format.
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND.parent / "recorder"))

import api_v2                                   # noqa: E402
import clinical                                 # noqa: E402
import integrity                                # noqa: E402
import confirmation as conf                       # noqa: E402
from confirmation import Visit                  # noqa: E402
from grants import GrantIssuer                  # noqa: E402
from integrity import ReceiptSigner             # noqa: E402

pytestmark = pytest.mark.asyncio

NOW = lambda: datetime.now(timezone.utc)        # noqa: E731
DEVICE = {"device_id": "dev-1", "hospital_id": "HOSP003", "revoked_at": None}
OTHER_DEVICE = {"device_id": "dev-2", "hospital_id": "HOSP003", "revoked_at": None}
CMED_ID = "CMED-DHK-BANANI-01"
KEY = "cmed_test_key"

FIELDS = {
    "patient_id": "P0012345",
    "doctor_id": "DR0042",
    "hospital_id": CMED_ID,
    "start_time": "2026-09-13T10:14:32+06:00",
    "date": "2026-09-13",
}
ULIDS = iter(f"01JB8XQ4M7YZ2K9V3N5P6R8T{a}{b}"
             for a in "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
             for b in "0123456789ABCDEFGHJKMNPQRSTVWXYZ")


# ============================================================
# Stand-ins for Postgres and R2
# ============================================================

class FakeRepo:
    def __init__(self):
        self.hospitals = {"HOSP001": None, "HOSP003": CMED_ID}   # code -> CMED id
        self.doctors, self.auths, self.notices = set(), {}, []
        self.sessions, self.refusals = {}, {}
        self.receipts, self.segments = [], {}
        self.alerts, self.audits, self.keys = [], [], {}
        self.copies = []
        self.chains = {}
        self.clicks, self.parts = {}, {}

    # clinics
    async def hospital_for_cmed_id(self, cmed_id):
        return next((h for h, c in self.hospitals.items() if c == cmed_id), None)

    async def hospital_exists(self, hospital_id):
        return hospital_id in self.hospitals

    async def set_cmed_hospital_id(self, hospital_id, cmed_id):
        self.hospitals[hospital_id] = cmed_id

    async def upsert_doctor(self, **kw):
        self.doctors.add((kw["doctor_id"], kw["hospital_id"]))

    # grants
    async def create_authorisation(self, *, jti, device_id, hospital_id, visit, expires_at,
                                   visit_id=None, origin=None):
        self.auths[jti] = dict(
            jti=jti, device_id=device_id, hospital_id=hospital_id,
            cmed_hospital_id=visit.cmed_hospital_id, patient_id=visit.patient_id,
            doctor_id=visit.doctor_id, start_time=visit.start_time,
            visit_date=visit.day, notice_id=None, session_id=None, issued_at=NOW(),
            expires_at=expires_at, visit_id=visit_id, origin=origin)

    # 052: this server's trusted EHR pages
    async def trusted_origins(self, *, include_removed=False):
        return [{"origin": o} for o in getattr(self, "origins",
                                               ["https://karail.aaloclinic.org:8443"])]

    # interface 4: the recording's visit_id, and when its API 3 arrived
    async def set_session_visit(self, session_id, visit_id):
        if session_id in self.sessions:
            self.sessions[session_id]["visit_id"] = visit_id

    async def note_session_microphone(self, device_id, session_id, microphone):
        s = self.sessions.get(session_id)
        if s is not None and microphone not in (s.get("microphones") or []):
            s["microphones"] = (s.get("microphones") or []) + [microphone]

    async def note_demographics(self, session_id):
        s = self.sessions.get(session_id)
        if s is not None and s.get("demographics_received_at") is None:
            s["demographics_received_at"] = NOW()

    async def clinic_end_rule(self, hospital_id):
        return getattr(self, "end_rules", {}).get(hospital_id, "api3")

    async def demographics_notice(self, device_id, session_id):
        s = self.sessions.get(session_id)
        return bool(s and not s.get("closed_at") and s.get("demographics_received_at")
                    and str(s.get("device_id")) == str(device_id))

    async def note_prescription(self, session_id):
        s = self.sessions.get(session_id)
        if s is not None and s.get("prescription_received_at") is None:
            s["prescription_received_at"] = NOW()

    async def prescription_notice(self, device_id, session_id):
        s = self.sessions.get(session_id)
        if not s or s.get("closed_at") or s.get("prescription_received_at") is None                 or str(s.get("device_id")) != str(device_id):
            return None
        return max(0.0, (NOW() - s["prescription_received_at"]).total_seconds())

    async def get_authorisation(self, jti):
        return dict(self.auths[jti]) if jti in self.auths else None

    # the chain, for the entries that arrive one at a time
    async def chain_head(self, session_id):
        chain = self.chains.get(session_id) or []
        return chain[-1].entry_hash if chain else None

    async def append_chain_entry(self, session_id, entry):
        self.chains.setdefault(session_id, []).append(entry)

    async def entry_already_stored(self, session_id, entry):
        return any(e.entry_no == entry.entry_no and e.entry_hash == entry.entry_hash
                   for e in self.chains.get(session_id) or [])

    async def reassign_session(self, session_id, *, patient_id, doctor_id):
        self.sessions[session_id].update(patient_id=patient_id, doctor_id=doctor_id)

    async def link_authorisation(self, jti, session_id):
        if self.auths[jti]["session_id"] in (None, session_id):
            self.auths[jti]["session_id"] = session_id

    @staticmethod
    def _match(row, visit, hospital_id):
        return (row["patient_id"], row["doctor_id"], row["cmed_hospital_id"],
                row["start_time"], row["visit_date"], row["hospital_id"]) == (
            visit.patient_id, visit.doctor_id, visit.cmed_hospital_id,
            visit.start_time, visit.day, hospital_id)

    async def find_unclaimed_notice(self, visit, *, hospital_id, since):
        found = [r for r in self.notices
                 if r["claimed_by_jti"] is None
                 and self._match(r, visit, hospital_id) and r["received_at"] >= since]
        return max(found, key=lambda r: (r["received_at"], r["id"]))["id"] if found else None

    async def find_waiting_authorisation(self, visit, *, hospital_id, since):
        found = [a for a in self.auths.values() if a["notice_id"] is None
                 and self._match(a, visit, hospital_id) and a["issued_at"] >= since]
        if not found:
            return None
        best = max(found, key=lambda a: a["issued_at"])
        return {"jti": best["jti"], "session_id": best["session_id"]}

    async def claim_notice(self, notice_id, jti):
        grant = self.auths.get(jti)
        record = next(r for r in self.notices if r["id"] == notice_id)
        if grant is None or grant["notice_id"] is not None or record["claimed_by_jti"]:
            return False
        record["claimed_by_jti"], grant["notice_id"] = jti, notice_id
        return True

    # sessions
    async def get_session(self, session_id):
        s = self.sessions.get(session_id)
        return dict(s) if s else None

    async def set_session_confirmation(self, session_id, state, *, grant_jti=None):
        self.sessions[session_id]["confirmation"] = state
        if grant_jti:
            self.sessions[session_id]["grant_jti"] = grant_jti

    async def session_confirmation(self, session_id):
        return await self.get_session(session_id)

    async def reconcile_pending_confirmations(self, limit=200):
        confirmed = []
        for session_id, session in self.sessions.items():
            grant = self.auths.get(session.get("grant_jti") or "")
            if (session["confirmation"] in ("pending", "unconfirmed")
                    and grant and grant.get("notice_id")):
                session["confirmation"] = "confirmed"
                confirmed.append(session_id)
        return confirmed

    # a clinic set right after the fact (17 Nov 2026): device id -> clinic now
    def clinic_of_device(self, device_id):
        return getattr(self, "device_clinics", {}).get(str(device_id), "HOSP003")

    async def waiting_at_cmed_clinic(self, limit=500):
        rows = []
        for s in self.sessions.values():
            g = self.auths.get(s.get("grant_jti") or "")
            if (not g or s["confirmation"] not in ("pending", "unconfirmed")
                    or g["notice_id"] is not None or g["patient_id"] == "REDACTED"):
                continue
            clinic = self.clinic_of_device(s["device_id"])
            code = self.hospitals.get(clinic)
            if code != g["cmed_hospital_id"] and not (
                    code is None and clinic == g["cmed_hospital_id"]):
                continue
            rows.append(dict(session_id=s["session_id"], device_id=s["device_id"],
                             archived_at=s.get("archived_at"), closed_at=s.get("closed_at"),
                             jti=g["jti"], grant_hospital=g["hospital_id"], clinic=clinic,
                             patient_id=g["patient_id"], doctor_id=g["doctor_id"],
                             cmed_hospital_id=g["cmed_hospital_id"],
                             start_time=g["start_time"], visit_date=g["visit_date"],
                             visit_id=g.get("visit_id"), issued_at=g["issued_at"]))
        return sorted(rows, key=lambda r: r["issued_at"], reverse=True)[:limit]

    async def waiting_same_visit(self, limit=500):
        five = ("patient_id", "doctor_id", "cmed_hospital_id", "start_time", "visit_date")
        rows = []
        for s in self.sessions.values():
            g = self.auths.get(s.get("grant_jti") or "")
            if (not g or s["confirmation"] not in ("pending", "unconfirmed")
                    or g["notice_id"] is not None or g["patient_id"] == "REDACTED"):
                continue
            same = [a for a in self.auths.values()
                    if all(a[k] == g[k] for k in five)]
            this_pc = str(g["device_id"])

            def other_pc(a):
                return str(a["device_id"]) != this_pc
            # a PC of another clinic asked for the visit: a person decides
            if any(other_pc(a) and a["hospital_id"] != g["hospital_id"] for a in same):
                continue
            # 30 Nov 2026: the same PC, or the clinic's other PC
            vouch = {a["jti"]: a for a in same
                     if a["jti"] != g["jti"]
                     and (a["notice_id"] is not None if not other_pc(a)
                          else a["hospital_id"] == g["hospital_id"])}
            done = [c for c in self.sessions.values()
                    if c.get("confirmation") == "confirmed" and c.get("grant_jti") in vouch]
            unused = [a for a in same
                      if a["jti"] != g["jti"] and a["notice_id"] is not None
                      and not other_pc(a)
                      and a["session_id"] is None and a.get("expires_at") is not None
                      and a["expires_at"] < NOW()
                      and not any(x.get("grant_jti") == a["jti"]
                                  for x in self.sessions.values())]
            if done:
                c = max(done, key=lambda c: (not other_pc(vouch[c["grant_jti"]]),
                                             c["opened_at"]))
                proof = dict(confirmed_by=c["session_id"], clinic=c["hospital_id"],
                             notice_grant=c["grant_jti"],
                             other_pc=other_pc(vouch[c["grant_jti"]]))
            elif unused:
                proof = dict(confirmed_by=None, clinic=unused[0]["hospital_id"],
                             notice_grant=unused[0]["jti"], other_pc=False)
            else:
                continue
            rows.append(dict(session_id=s["session_id"], hospital_id=s["hospital_id"],
                             closed_at=s.get("closed_at"), jti=g["jti"],
                             **{k: g[k] for k in five}, **proof))
        return rows[:limit]

    async def refile_session(self, session_id, jti, hospital_id):
        s = self.sessions[session_id]
        if s.get("archived_at"):
            return False
        s["hospital_id"] = hospital_id
        self.auths[jti]["hospital_id"] = hospital_id
        return True

    async def sessions_in_confirmation(self, states, *, opened_before):
        return [dict(s) for s in self.sessions.values()
                if s["confirmation"] in states and s["opened_at"] < opened_before]

    async def segments_for(self, session_id):
        return list(self.segments.get(session_id, []))

    async def mark_object_deleted(self, session_id, seq_no):
        for seg in self.segments.get(session_id, []):
            if seg["seq_no"] == seq_no:
                seg["object_deleted_at"] = NOW()

    async def store_receipt(self, **kw):
        self.receipts.append(kw)

    # refusals
    async def record_refusal(self, *, session_id, **kw):
        if session_id in self.refusals:
            return False
        self.refusals[session_id] = dict(kw, session_id=session_id)
        return True

    async def refusal(self, session_id):
        return self.refusals.get(session_id)

    async def complete_refusal(self, session_id):
        self.refusals[session_id]["completed"] = True

    async def refused_visit(self, digest):
        return any(r.get("visit_sha256") == digest for r in self.refusals.values())

    async def erase_session(self, session_id, *, state):
        s = self.sessions[session_id]
        s.update(patient_id="REDACTED", confirmation=state, status=state)
        self.segments.pop(session_id, None)
        self.receipts = [r for r in self.receipts if r["session_id"] != session_id]
        for grant in self.auths.values():
            if grant["session_id"] == session_id:
                grant["patient_id"] = "REDACTED"

    async def delete_notices_for(self, visit):
        before = len(self.notices)
        self.notices = [n for n in self.notices
                        if (n["patient_id"], n["start_time"]) != (visit.patient_id,
                                                                  visit.start_time)]
        return before - len(self.notices)

    # Channel B
    async def cmed_key_valid(self, digest):
        key = self.keys.get(digest)
        return key["label"] if key and not key["revoked"] else None

    async def cmed_key_lookup(self, digest):
        key = self.keys.get(digest)
        if not key or key["revoked"]:
            return None
        return {"label": key["label"], "cmed_hospital_ids": key.get("hospitals")}

    async def cmed_token_lookup(self, digest):
        return self.tokens.get(digest)

    async def record_notice(self, visit, *, hospital_id, clinical_record_id, latest=True):
        # One notice per visit, whichever of API 2 and API 3 brought it (025).
        same = [n for n in self.notices if self._match(n, visit, hospital_id)]
        if same:
            if latest:
                same[0]["clinical_record_id"] = clinical_record_id
            return same[0]["id"]
        nid = len(self.notices) + 1
        self.notices.append(dict(
            id=nid, cmed_hospital_id=visit.cmed_hospital_id, hospital_id=hospital_id,
            patient_id=visit.patient_id, doctor_id=visit.doctor_id,
            start_time=visit.start_time, visit_date=visit.day,
            clinical_record_id=clinical_record_id, claimed_by_jti=None, received_at=NOW()))
        return nid

    async def cmed_heard_from(self, hospital_id):
        self.__dict__.setdefault("heard", {})[hospital_id] = NOW()

    async def set_file_names(self, session_id, *, file_stem, local_start, local_end):
        self.sessions[session_id]["file_stem"] = file_stem
        return file_stem

    # the archive
    async def pending_archive(self, limit=10):
        return [dict(s) for s in self.sessions.values()
                if s.get("closed_at") and not s.get("archived_at")
                and not s.get("quarantine_reason")
                and s.get("confirmation") in conf.ARCHIVABLE][:limit]

    async def hospital_timezone(self, hospital_id):
        return "Asia/Dhaka"

    async def pauses_for(self, session_id):
        return []

    # the cloud copy
    async def copies_overdue(self, *, hours=24):
        cutoff = NOW() - timedelta(hours=hours)
        return [dict(s) for s in self.sessions.values()
                if s.get("archived_at") and s["archived_at"] < cutoff
                and not s.get("copied_at") and s.get("confirmation") == "confirmed"]

    async def pending_copy(self, limit=5):
        # Only a recording CMED confirmed is copied to the cloud archive (025).
        return [dict(s) for s in self.sessions.values()
                if s.get("archived_at") and not s.get("copied_at")
                and s.get("confirmation") == "confirmed"][:limit]

    async def pending_json(self, limit=5):
        return [dict(s) for s in self.sessions.values()
                if s.get("json_stale") and s.get("confirmation") == "confirmed"][:limit]

    async def mark_json_stale(self, session_id):
        session = self.sessions.get(session_id)
        if not session or not session.get("archived_at"):
            return False
        session["json_stale"] = True
        return True

    async def clear_json_stale(self, session_id):
        self.sessions[session_id]["json_stale"] = False

    async def next_copy_version(self, session_id, kind):
        return 1 + sum(1 for c in self.copies
                       if (c["session_id"], c["kind"]) == (session_id, kind))

    async def record_cloud_copy(self, **kw):
        self.copies = [c for c in self.copies if c["object_key"] != kw["object_key"]]
        self.copies.append(dict(kw, id=len(self.copies) + 1))
        return self.copies[-1]["id"]

    async def copies_for(self, session_id):
        return [dict(c) for c in self.copies if c["session_id"] == session_id]

    # the visit's folder (044)
    async def set_visit_key(self, session_id, visit_key, *, part_no=None):
        if part_no is None:
            self.sessions[session_id]["visit_key"] = visit_key
        else:
            for part in self.parts.get(session_id, []):
                if part["part_no"] == part_no:
                    part["visit_key"] = visit_key

    async def mark_copied(self, session_id):
        self.sessions[session_id].update(copied_at=NOW(), json_stale=False)

    async def mark_segments_deleted(self, session_id):
        self.sessions[session_id]["segments_deleted_at"] = NOW()

    async def mark_archived(self, session_id, *, relpath, sha256, byte_length):
        s = self.sessions[session_id]
        if s.get("confirmation") in ("refused", "expired") or s.get("quarantine_reason"):
            return False
        s.update(archive_relpath=relpath, archive_sha256=sha256, archive_bytes=byte_length,
                 archived_at=NOW(), status="archived")
        return True

    async def mark_segments_archived(self, session_id, seq_nos=None):
        for segment in self.segments.get(session_id, []):
            if seq_nos is None or segment["seq_no"] in seq_nos:
                segment["state"] = "archived"

    async def mark_late_alerted(self, session_id):
        s = self.sessions[session_id]
        if s.get("late_alerted_at"):
            return False
        s["late_alerted_at"] = NOW()
        return True

    async def quarantine_session(self, session_id, reason):
        self.sessions[session_id].update(status="quarantined", quarantine_reason=reason)

    async def chain_tip(self, session_id):
        chain = self.chains.get(session_id) or []
        return (chain[-1].entry_no, chain[-1].entry_hash) if chain else None

    async def genesis_in_use(self, entry_hash, session_id):
        return any(c and c[0].entry_hash == entry_hash
                   for sid, c in self.chains.items() if sid != session_id)

    async def commit_segment(self, *, session_id, seq_no, entry, object_key, byte_length,
                             duration_seconds, sha256, rms_mean, captured_start_at,
                             captured_end_at, is_final, clip_name=None):
        segments = self.segments.setdefault(session_id, [])
        for seg in segments:
            if seg["seq_no"] == seq_no:
                return "duplicate" if bytes(seg["sha256"]) == sha256 else "conflict"
        chain = self.chains.setdefault(session_id, [])
        if any(e.entry_no == entry.entry_no for e in chain):
            return "conflict"
        chain.append(entry)
        segments.append({
            "seq_no": seq_no, "entry_no": entry.entry_no, "object_key": object_key,
            "bytes": byte_length, "duration_seconds": duration_seconds, "sha256": sha256,
            "state": "committed", "clip_name": clip_name, "object_deleted_at": None,
            "captured_start_at": captured_start_at, "captured_end_at": captured_end_at,
            "is_final": is_final})
        return "stored"

    async def close_session(self, session_id, *, closed_at, segment_count, chain_head,
                            **kw):
        s = self.sessions[session_id]
        if s.get("status") in ("quarantined", "archived", "refused", "expired") \
                or s.get("quarantine_reason"):
            return
        s.update(closed_at=closed_at, segment_count=segment_count, status="closed")

    async def refusals_since(self, device_id, since):
        return sum(1 for r in self.refusals.values()
                   if str(r.get("device_id")) == str(device_id))

    async def use_device_nonce(self, device_id, nonce):
        seen = self.__dict__.setdefault("nonces", set())
        if (str(device_id), nonce) in seen:
            return False
        seen.add((str(device_id), nonce))
        return True

    async def mark_device_signs(self, device_id):
        self.__dict__.setdefault("signing", set()).add(str(device_id))

    async def visit_devices(self, visit, *, hospital_id):
        return sorted({str(g["device_id"]) for g in self.auths.values()
                       if self._match(g, visit, hospital_id)})

    async def session_for_visit(self, visit, hospital_id=None):
        for grant in self.auths.values():
            sid = grant["session_id"]
            if hospital_id is not None and sid and \
                    (self.sessions.get(sid) or {}).get("hospital_id") != hospital_id:
                continue
            current = (self.sessions.get(sid) or {}).get("grant_jti")
            clicked = any(c["grant_jti"] == grant["jti"] for c in self.clicks.get(sid, []))
            if sid and (current in (None, grant["jti"]) or clicked) and self._match(
                    grant, visit, grant["hospital_id"]):
                return dict(self.sessions[sid], session_id=sid)
        for sid, clicks in self.clicks.items():
            if any((c["patient_id"], c["start_time"]) == (visit.patient_id, visit.start_time)
                   for c in clicks):
                return dict(self.sessions[sid], session_id=sid)
        return None

    # consultation parts
    async def load_chain(self, session_id):
        return list(self.chains.get(session_id) or [])

    async def grants_for_session(self, session_id):
        return sorted((dict(g) for g in self.auths.values() if g["session_id"] == session_id),
                      key=lambda g: g["issued_at"])

    async def record_click(self, session_id, *, entry_no, event, audio_seconds, occurred_at,
                           visit, grant_jti):
        rows = self.clicks.setdefault(session_id, [])
        if any(r["entry_no"] == entry_no for r in rows):
            return
        rows.append(dict(entry_no=entry_no, event=event, audio_seconds=audio_seconds,
                         occurred_at=occurred_at, patient_id=visit.patient_id,
                         doctor_id=visit.doctor_id, cmed_hospital_id=visit.cmed_hospital_id,
                         start_time=visit.start_time, visit_date=visit.day,
                         grant_jti=grant_jti))

    async def clicks_for(self, session_id):
        return sorted((dict(r) for r in self.clicks.get(session_id, [])),
                      key=lambda r: (r["audio_seconds"], r["entry_no"]))

    async def parts_for(self, session_id):
        return [dict(p) for p in self.parts.get(session_id, [])]

    async def store_parts(self, session_id, parts, *, keep_archive):
        old = {p["part_no"]: p for p in self.parts.get(session_id, [])} if keep_archive else {}
        keep = ("archive_relpath", "archive_sha256", "archive_bytes", "copied_at")
        self.parts[session_id] = [
            dict(p, **{k: (old.get(p["part_no"]) or {}).get(k) for k in keep})
            for p in parts]
        self.sessions[session_id]["parts_count"] = len(parts)

    async def set_parts_stale(self, session_id, stale):
        self.sessions[session_id]["parts_stale"] = stale

    async def label_session(self, session_id, *, patient_id, doctor_id, grant_jti):
        s = self.sessions[session_id]
        s.update(patient_id=patient_id, doctor_id=doctor_id)
        if grant_jti:
            s["grant_jti"] = grant_jti

    async def mark_part_archived(self, session_id, part_no, *, relpath, sha256, byte_length):
        for p in self.parts.get(session_id, []):
            if p["part_no"] == part_no:
                p.update(archive_relpath=relpath, archive_sha256=sha256,
                         archive_bytes=byte_length)

    async def mark_part_copied(self, session_id, part_no):
        for p in self.parts.get(session_id, []):
            if p["part_no"] == part_no:
                p["copied_at"] = NOW()
        return all(p.get("copied_at") for p in self.parts.get(session_id, []))

    async def archived_parts_for(self, session_id):
        return [{"part_no": p["part_no"], "archive_relpath": p["archive_relpath"]}
                for p in self.parts.get(session_id, []) if p.get("archive_relpath")]

    async def pending_recut(self, limit=5):
        return [dict(s) for s in self.sessions.values()
                if s.get("parts_stale") and s.get("archived_at")][:limit]

    # devices
    async def touch_device(self, device_id, **kw):
        self.devices = getattr(self, "devices", {})
        state = self.devices.setdefault(str(device_id), {})
        state.update({k: v for k, v in kw.items() if v is not None})

    # a resumed recording continues the one before it (S4)
    async def set_continuation(self, session_id, continues_session_id):
        self.sessions[session_id].setdefault("continues_session_id", continues_session_id)
        if self.sessions[session_id]["continues_session_id"] is None:
            self.sessions[session_id]["continues_session_id"] = continues_session_id

    async def continuation_links(self, session_id):
        me = self.sessions.get(session_id) or {}
        before = self.sessions.get(me.get("continues_session_id") or "")
        after = next((s for s in self.sessions.values()
                      if s.get("continues_session_id") == session_id), None)
        pick = lambda s: {"session_id": s["session_id"], "file_stem": s.get("file_stem")}  # noqa
        return {"continues": pick(before) if before else None,
                "continued_by": pick(after) if after else None}

    async def continuations_of(self, session_id):
        return [k for k, s in self.sessions.items()
                if s.get("continues_session_id") == session_id]

    async def alert_raised_since(self, alert_type, device_id, since):
        return any(a["alert_type"] == alert_type and a.get("device_id") == device_id
                   for a in self.alerts)

    async def group_alert(self, *, alert_type, group, session_id, window, severity="warning",
                          device_id=None, detail=None):
        for a in self.alerts:
            if a["alert_type"] == alert_type and a["detail"].get("group") == group:
                a["detail"]["count"] += 1
                a["detail"]["session_ids"].append(session_id)
                return False
        self.alerts.append({"alert_type": alert_type, "severity": severity,
                            "session_id": session_id, "device_id": device_id,
                            "detail": {**(detail or {}), "group": group, "count": 1,
                                       "session_ids": [session_id]}})
        return True

    # audit and alerts
    async def raise_alert(self, **kw):
        self.alerts.append(kw)

    async def alert_once(self, *, alert_type, group, window, severity="warning", detail=None):
        self.alerts.append({"alert_type": alert_type, "group": group, "detail": detail})
        return True

    async def audit(self, **kw):
        self.audits.append(kw)


class FakeClinical:
    """aims_clinical, as the Channel B code sees it."""

    def __init__(self):
        self.records, self.quarantined, self.loaded, self.linked = [], [], [], []

    async def receive(self, *, kind, visit, hospital_id, body, body_sha256):
        for r in self.records:
            if (r["kind"], r["body_sha256"]) == (kind, body_sha256):
                return r["id"], True, r["version"]
        version = 1
        if kind == "prescription":
            version += sum(1 for r in self.records if r["kind"] == "prescription"
                           and (r["patient_id"], r["start_time"]) == (visit.patient_id,
                                                                      visit.start_time))
        rid = len(self.records) + 5000
        self.records.append(dict(
            id=rid, kind=kind, cmed_hospital_id=visit.cmed_hospital_id,
            hospital_id=hospital_id, patient_id=visit.patient_id, doctor_id=visit.doctor_id,
            start_time=visit.start_time, visit_date=visit.day, version=version, body=body,
            body_sha256=body_sha256))
        return rid, False, version

    async def quarantine(self, *, kind, raw, problems):
        self.quarantined.append({"kind": kind, "raw": raw, "problems": problems})
        return len(self.quarantined)

    async def load(self, record_id):
        self.loaded.append(record_id)
        return True

    async def load_pending(self, limit=50):
        return 0

    async def erase_visit(self, visit):
        before = len(self.records)
        self.records = [r for r in self.records
                        if (r["patient_id"], r["start_time"]) != (visit.patient_id,
                                                                  visit.start_time)]
        return before - len(self.records)

    async def link_session(self, visit, **kw):
        self.linked.append(kw)
        return True

    async def intake_for_visit(self, visit):
        found = [r for r in self.records
                 if (r["patient_id"], r["doctor_id"], r["cmed_hospital_id"], r["start_time"],
                     r["visit_date"]) == (visit.patient_id, visit.doctor_id,
                                          visit.cmed_hospital_id, visit.start_time, visit.day)]
        if not found:
            return None
        best = max(found, key=lambda r: (r["kind"] == "patient_information", r["id"]))
        return {"id": best["id"], "kind": best["kind"]}

    async def link_visit_recording(self, **kw):
        self.__dict__.setdefault("visit_links", []).append(kw)
        return bool(kw.get("visit_id"))

    async def record_visit_object(self, **kw):
        objects = self.__dict__.setdefault("visit_objects", [])
        if any(o["object_key"] == kw["object_key"] for o in objects):
            return False
        objects.append(kw)
        return True

    async def forget_session_objects(self, session_id):
        objects = self.__dict__.setdefault("visit_objects", [])
        self.visit_objects = [o for o in objects if o["session_id"] != session_id]
        return len(objects) - len(self.visit_objects)

    async def prescribed(self, visits):
        return {v.patient_id for v in visits
                if any(r["kind"] == "prescription"
                       and (r["patient_id"], r["start_time"]) == (v.patient_id, v.start_time)
                       for r in self.records)}

    async def json_document(self, visit, *, actor):
        body = next((r["body"] for r in self.records
                     if r["kind"] == "patient_information"
                     and r["patient_id"] == visit.patient_id), {})
        scripts = [r for r in self.records if r["kind"] == "prescription"
                   and r["patient_id"] == visit.patient_id]
        self.read_by = actor
        demographics = body.get("demographics") or {}
        return {
            "patient": {"patient_id": visit.patient_id,
                        "full_name": demographics.get("name"),
                        "sex": demographics.get("sex", "unknown")},
            "visit": {"doctor_id": visit.doctor_id,
                      "cmed_hospital_id": visit.cmed_hospital_id,
                      "start_time": visit.start_time},
            "paramedic": body.get("paramedic") or {},
            "previous_visit": body.get("previous_visit"),
            "prescription": ({"version": scripts[-1]["version"], **scripts[-1]["body"]}
                             if scripts else None),
        }


class FakeBucket:
    def __init__(self):
        self.bucket, self.removed = "aimscribe-audio", []
        self.client = SimpleNamespace(remove_object=lambda b, key: self.removed.append(key))

    def get_presigned_download_url(self, key, expires):
        return f"https://segments.example/get/{key}"

    def get_presigned_upload_url(self, key, expires):
        return f"https://segments.example/put/{key}"


class FakeCopyBucket:
    """
    A copy store. It hands out addresses and answers what it holds; it never
    deletes, and it never hands an object back - the audio one is cold storage.
    """

    def __init__(self, bucket="aimscribe-copies"):
        self.bucket = bucket
        self.objects = {}                        # key -> (size, md5)
        self.client = SimpleNamespace(stat_object=self._stat)

    def _stat(self, bucket, key):
        if key not in self.objects:
            raise RuntimeError(f"NoSuchKey: {key}")
        size, etag = self.objects[key]
        return SimpleNamespace(size=size, etag=etag)

    def accept(self, key, size, md5):
        """Stand in for the worker's upload having landed."""
        self.objects[key] = (size, md5)

    def get_presigned_upload_url(self, key, expires):
        return f"https://{self.bucket}.example/put/{key}"


@pytest.fixture
def server():
    repo = FakeRepo()
    repo.keys[clinical.key_digest(KEY)] = {"label": "cmed-prod", "revoked": False,
                                           "hospitals": [CMED_ID, "CMED-NEW-SITE",
                                                         "CMED-MIRPUR-01"]}
    repo.tokens = {}
    grant_key = Ed25519PrivateKey.generate()
    receipt_key = Ed25519PrivateKey.generate()
    # What one server remembers must not leak into the next test: the clinic
    # mapping and the doctors already written are held in this process.
    api_v2.forget_directory()
    api_v2.ctx.repo = repo
    api_v2.ctx.minio = FakeBucket()
    api_v2.ctx.grants = GrantIssuer(grant_key)
    api_v2.ctx.signer = ReceiptSigner(receipt_key)
    api_v2.ctx.clinical = FakeClinical()
    api_v2.ctx.copy = FakeCopyBucket()
    api_v2.ctx.copy_json = FakeCopyBucket("aimscribe-clinical-json")
    yield SimpleNamespace(repo=repo, bucket=api_v2.ctx.minio, clinical=api_v2.ctx.clinical,
                          copy=api_v2.ctx.copy, copy_json=api_v2.ctx.copy_json,
                          grant_public=grant_key.public_key(),
                          receipt_public=receipt_key.public_key())
    api_v2.ctx.repo = api_v2.ctx.minio = api_v2.ctx.grants = api_v2.ctx.signer = None
    api_v2.ctx.clinical = api_v2.ctx.copy = api_v2.ctx.copy_json = None


# ============================================================
# Helpers
# ============================================================

def unwrap(result):
    """An endpoint returns a dict on success or a JSONResponse with a code."""
    if isinstance(result, dict):
        return 200, result
    return result.status_code, json.loads(result.body)


class FakeRequest:
    def __init__(self, body, *, key=KEY, raw=None, length=None):
        self._raw = raw if raw is not None else json.dumps(body).encode("utf-8")
        self.headers = {}
        if key is not None:
            self.headers["x-cmed-key"] = key
        if length is not None:
            self.headers["content-length"] = str(length)

    async def body(self):
        return self._raw


def api2(**changes):
    body = {**FIELDS, "demographics": {"sex": "female", "age_years": 34},
            "paramedic": {"blood_pressure": "120/80"}, "previous_visit": None}
    body.update(changes)
    return body


def prescription(**changes):
    body = {**FIELDS, "issued_at": "2026-09-13T10:26:11+06:00", "diagnoses": ["x"],
            "items": [{"drug": "Paracetamol", "dose": "500 mg"}], "investigations": [],
            "advice": "rest", "follow_up": "2026-10-13"}
    body.update(changes)
    return body


async def send(kind, body, **kw):
    return unwrap(await clinical.receive(FakeRequest(body, **kw), kind))


async def mint(fields=None, device=DEVICE):
    return unwrap(await api_v2.mint_grant(dict(fields or FIELDS), device=device))


def open_session(server, jti=None, *, opened_ago=timedelta(seconds=5), device=DEVICE,
                 segments=0):
    """What /session/open leaves behind, without building a signed chain."""
    sid = next(ULIDS)
    server.repo.sessions[sid] = dict(
        session_id=sid, device_id=device["device_id"], doctor_id="DR0042",
        hospital_id="HOSP003", patient_id="P0012345", confirmation="legacy",
        grant_jti=None, opened_at=NOW() - opened_ago, session_date=date(2026, 9, 13),
        status="active")
    server.repo.segments[sid] = [
        {"seq_no": n, "object_key": f"audio/{sid}/seg_{n:05d}.wav",
         "sha256": integrity.sha256_bytes(f"{sid}/{n}".encode()), "state": "committed",
         "bytes": 1_000_000, "duration_seconds": 30.0, "clip_name": None,
         "object_deleted_at": None} for n in range(1, segments + 1)]
    return sid


def visit_of(fields=FIELDS) -> Visit:
    return Visit(patient_id=fields["patient_id"], doctor_id=fields["doctor_id"],
                 cmed_hospital_id=fields["hospital_id"], start_time=fields["start_time"],
                 visit_date=fields["date"])


# ============================================================
# Grants
# ============================================================

async def test_a_page_the_server_does_not_trust_gets_no_grant(server):
    """26 Nov 2026: the real server takes recordings only from the clinics' pages."""
    status, reply = await mint({**FIELDS, "origin": "https://dev.aaloclinic.org"})
    assert (status, reply["code"]) == (403, "ORIGIN_NOT_TRUSTED")
    assert not server.repo.auths
    refused = [a for a in server.repo.alerts if a["alert_type"] == "origin_not_trusted"]
    assert refused and refused[0]["detail"]["origin"] == "https://dev.aaloclinic.org"


async def test_a_clinic_page_gets_its_grant_and_the_page_is_kept(server):
    status, reply = await mint({**FIELDS, "origin": "https://KARAIL.aaloclinic.org:8443/"})
    assert (status, reply["code"]) == (200, "GRANTED")
    assert server.repo.auths[reply["jti"]]["origin"] == "https://KARAIL.aaloclinic.org:8443"


async def test_an_older_recorder_naming_no_page_is_taken_unless_required(server, monkeypatch):
    status, reply = await mint()
    assert status == 200 and server.repo.auths[reply["jti"]]["origin"] is None
    monkeypatch.setenv("AIMS_REQUIRE_ORIGIN", "on")
    status, reply = await mint()
    assert (status, reply["code"]) == (403, "ORIGIN_MISSING")


async def test_a_page_added_on_the_dashboard_is_trusted_at_once(server):
    server.repo.origins = ["https://karail.aaloclinic.org:8443"]
    assert (await mint({**FIELDS, "origin": "https://10.0.40.211"}))[0] == 403
    server.repo.origins.append("https://10.0.40.211")
    api_v2._ORIGINS_CACHE["at"] = -1e9                 # what an add through the API does
    assert (await mint({**FIELDS, "origin": "https://10.0.40.211"}))[0] == 200


async def test_grant_verifies_on_the_recorder_and_names_the_pcs_clinic(server):
    from core import crypto
    status, reply = await mint()
    assert (status, reply["code"], reply["confirmation"]) == (200, "GRANTED", "pending")
    grant = crypto.verify_grant(reply["grant"], server.grant_public,
                                issuer="aimslab", audience="aimscribe-recorder")
    assert (grant.patient_ref, grant.doctor_id, grant.hospital_id) == (
        "P0012345", "DR0042", "HOSP003")
    assert grant.jti == reply["jti"]

    # The directory is written behind the reply, not before it: twenty-eight
    # rooms opening together would otherwise queue on one another's row locks
    # for a grant that is promised in 0.3 s. It still has to arrive.
    await api_v2.directory_writes_done()
    assert ("DR0042", "HOSP003") in server.repo.doctors          # D4: directory, not gate


async def test_api2_first_then_grant_is_confirmed(server):
    """AT-57."""
    status, stored = await send("patient_information", api2())
    assert (status, stored["code"]) == (202, "ACCEPTED")
    status, reply = await mint()
    assert reply["confirmation"] == "confirmed"
    assert server.repo.notices[0]["claimed_by_jti"] == reply["jti"]
    # The recordings side keeps the five fields only - never the body.
    assert "body" not in server.repo.notices[0]


@pytest.mark.parametrize("late", [timedelta(minutes=6), timedelta(hours=5), timedelta(days=3)])
async def test_api2_long_before_the_recording_still_confirms_it(server, late):
    """SRS-CNF-03 widened: the laptop was offline while CMED's server was not."""
    await send("patient_information", api2())
    server.repo.notices[0]["received_at"] -= late
    assert (await mint())[1]["confirmation"] == "confirmed"


async def test_one_api2_confirms_one_grant(server):
    """SRS-CNF-04."""
    await send("patient_information", api2())
    assert (await mint())[1]["confirmation"] == "confirmed"
    assert (await mint())[1]["confirmation"] == "pending"


async def test_the_most_recent_api2_is_used(server):
    """SRS-CNF-05."""
    await send("patient_information", api2(paramedic={"notes": "first"}))
    await send("patient_information", api2(paramedic={"notes": "second"}))
    _, reply = await mint()
    notice = next(n for n in server.repo.notices if n["claimed_by_jti"] == reply["jti"])
    body = next(r["body"] for r in server.clinical.records
                if r["id"] == notice["clinical_record_id"])
    assert body["paramedic"]["notes"] == "second"


async def test_start_time_must_match_character_for_character(server):
    """AT-62."""
    await send("patient_information", api2(start_time="2026-09-13T10:14:33+06:00"))
    assert (await mint())[1]["confirmation"] == "pending"


async def test_a_clinic_mismatch_still_takes_the_audio_off_the_laptop(server):
    """
    On the bench a mistyped hospital code left fifteen minutes of audio on the
    PC with no way off it. Now the recording is taken, filed under the PC's own
    clinic (decision D1), alerted, and can never be confirmed by itself.
    """
    server.repo.hospitals["HOSP001"] = "CMED-MIRPUR-01"
    status, reply = await mint({**FIELDS, "hospital_id": "CMED-MIRPUR-01"})
    assert (status, reply["code"]) == (200, "GRANTED")
    assert reply["hospital_id"] == "HOSP003" and reply["clinic_mismatch"] is True
    assert reply["confirmation"] == "pending"
    assert server.repo.alerts[-1]["alert_type"] == "clinic_mismatch"


async def test_api2_for_another_clinic_is_never_claimed(server):
    """AT-63: the audio is taken, but another clinic's API 2 confirms nothing."""
    server.repo.hospitals["HOSP001"] = "CMED-MIRPUR-01"
    other = {**FIELDS, "hospital_id": "CMED-MIRPUR-01"}
    await send("patient_information", api2(**other))
    _, reply = await mint(other)
    assert reply["confirmation"] == "pending"
    assert server.repo.notices[0]["claimed_by_jti"] is None


async def test_an_unknown_clinic_code_is_taken_but_never_confirmed(server):
    server.repo.hospitals["HOSP003"] = None
    assert "clinic_mismatch" not in (await mint({**FIELDS, "hospital_id": "HOSP003"}))[1]
    _, reply = await mint({**FIELDS, "hospital_id": "CMED-UNKNOWN"})
    assert reply["clinic_mismatch"] is True and reply["confirmation"] == "pending"


@pytest.mark.parametrize("changes,code,field", [
    ({"doctor_id": None}, "MISSING_FIELD", "doctor_id"),
    ({"patient_id": "../x"}, "INVALID_IDENTIFIER", "patient_id"),
    ({"start_time": "2026-09-13T10:14:32"}, "MISSING_FIELD", "start_time"),
    ({"date": "13-09-2026"}, "MISSING_FIELD", "date"),
])
async def test_bad_fields_are_refused(server, changes, code, field):
    fields = {k: v for k, v in {**FIELDS, **changes}.items() if v is not None}
    status, reply = await mint(fields)
    assert (status, reply["code"], reply["field"]) == (400, code, field)


async def test_no_signing_key_means_not_ready(server):
    api_v2.ctx.grants = None
    status, reply = await mint()
    assert (status, reply["code"]) == (503, "AGENT_NOT_READY")


# ============================================================
# Confirmation after the session opens
# ============================================================

async def test_late_api2_confirms_an_open_session(server):
    """AT-59 / AT-60: the recording started first; API 2 arrives afterwards."""
    _, reply = await mint()
    sid = open_session(server)
    assert await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE) == "pending"

    await send("patient_information", api2())
    assert server.repo.sessions[sid]["confirmation"] == "confirmed"
    assert any(a["event_type"] == "session.confirmed" for a in server.repo.audits)


async def test_api2_between_grant_and_open(server):
    _, reply = await mint()
    await send("patient_information", api2())
    sid = open_session(server)
    assert await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE) == "confirmed"


async def test_a_grant_cannot_be_used_by_another_device(server):
    _, reply = await mint()
    sid = open_session(server, device=OTHER_DEVICE)
    assert await api_v2._link_grant(sid, reply["jti"], "P0012345", OTHER_DEVICE) == \
        "unconfirmed"
    assert server.repo.alerts[-1]["alert_type"] == "grant_link_failed"


async def test_a_retried_open_never_steps_back(server):
    await send("patient_information", api2())
    _, reply = await mint()
    sid = open_session(server)
    await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE)
    assert await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE) == "confirmed"


async def test_protocol_2_recorders_stay_legacy(server):
    sid = open_session(server)
    assert await api_v2._link_grant(sid, None, "P0012345", DEVICE) == "legacy"


async def test_pending_becomes_unconfirmed_after_two_minutes(server):
    """AT-58."""
    _, reply = await mint()
    recent = open_session(server, opened_ago=timedelta(seconds=30))
    late = open_session(server, opened_ago=timedelta(minutes=3))
    for sid in (recent, late):
        server.repo.sessions[sid].update(confirmation="pending", grant_jti=reply["jti"])

    assert await api_v2._current_confirmation(recent) == "pending"
    assert await api_v2._current_confirmation(late) == "unconfirmed"
    assert server.repo.sessions[late]["confirmation"] == "unconfirmed"
    assert server.repo.alerts[-1]["alert_type"] == "unconfirmed_recording"


async def test_every_recording_is_stored_and_marked(server):
    """
    A clinic's power or internet can be down for hours and API 2 arrives late,
    so audio never waits on a laptop for it: every recording reaches the
    server. Only a confirmed one is joined into a WAV on the server's disk; the
    rest wait as pieces in the cloud. The marking says whether it is in the
    dataset, and why not.
    """
    states = ("confirmed", "unconfirmed", "pending", "legacy", "refused")
    sids = {}
    for state in states:
        sids[state] = open_session(server, segments=1)
        server.repo.sessions[sids[state]].update(confirmation=state, closed_at=NOW())
    ready = {s["session_id"] for s in await server.repo.pending_archive()}
    assert ready == {sids["confirmed"]}
    for state, expected in (("confirmed", True), ("unconfirmed", False), ("legacy", False)):
        marking = await api_v2._marking(server.repo.sessions[sids[state]])
        assert marking["cmed_confirmed"] is expected
        assert (marking["reason"] is None) is expected


async def test_an_administrator_can_confirm_a_held_recording_by_name(server):
    sid = open_session(server, segments=1)
    server.repo.sessions[sid].update(confirmation="unconfirmed", closed_at=NOW())
    reply = await api_v2.admin_confirm_session(sid, api_v2.ConfirmRequest(
        confirmed_by="Dr Rahman, AIMS LAB", reason="CMED outage on 2026-10-20; checked"))
    assert reply["status"] == "confirmed"
    assert sid in {s["session_id"] for s in await server.repo.pending_archive()}
    entry = next(a for a in server.repo.audits if a["event_type"] == "session.confirmed")
    assert entry["actor_type"] == "admin" and entry["detail"]["by_hand"]


async def test_two_pcs_claiming_one_consultation_confirms_neither(server):
    """A copied key, or a PC that saw another's screen: an administrator decides."""
    other = dict(DEVICE, device_id="dev-2")
    assert (await mint())[1]["confirmation"] == "pending"
    assert (await mint(device=other))[1]["confirmation"] == "pending"
    await send("patient_information", api2())
    assert all(g["notice_id"] is None for g in server.repo.auths.values())
    assert any(a["alert_type"] == "consultation_claimed_by_two_pcs"
               for a in server.repo.alerts)


async def test_the_same_pc_asking_twice_is_not_a_contest(server):
    await mint()
    await mint()
    await send("patient_information", api2())
    assert sum(1 for g in server.repo.auths.values() if g["notice_id"]) == 1
    assert not any(a["alert_type"] == "consultation_claimed_by_two_pcs"
                   for a in server.repo.alerts)


async def test_a_grant_does_not_open_a_recording_for_another_doctor(server):
    await send("patient_information", api2())
    _, reply = await mint()
    sid = open_session(server, segments=1)
    state = await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE,
                                     doctor_id="DR9999")
    assert state == "unconfirmed"
    assert any(a["alert_type"] == "grant_link_failed" for a in server.repo.alerts)


async def test_sweep_never_erases_a_recording_without_api2(server):
    """A day, or a month, without CMED's API 2: kept and archivable, never erased."""
    old = open_session(server, opened_ago=timedelta(hours=25), segments=3)
    slow = open_session(server, opened_ago=timedelta(minutes=3))
    kept = open_session(server, opened_ago=timedelta(hours=30), segments=2)
    server.repo.sessions[old]["confirmation"] = "unconfirmed"
    server.repo.sessions[slow]["confirmation"] = "pending"
    server.repo.sessions[kept]["confirmation"] = "confirmed"

    result = await api_v2.maintenance_sweep()
    assert (result["erased"], result["marked_unconfirmed"]) == (0, 1)
    assert server.repo.sessions[old]["confirmation"] == "unconfirmed"
    assert server.repo.sessions[old]["patient_id"] != "REDACTED"
    assert server.bucket.removed == []
    assert server.repo.sessions[slow]["confirmation"] == "unconfirmed"
    assert server.repo.sessions[kept]["confirmation"] == "confirmed"
    assert not any("expired" in a["event_type"] for a in server.repo.audits)


# ============================================================
# Refusal (SRS §7.8a)
# ============================================================

async def test_api3_confirms_a_recording_whose_api2_never_came(server):
    """025: API 3 is CMED's server naming the same visit; it confirms when API 2 is lost."""
    _, reply = await mint()
    assert reply["confirmation"] == "pending"
    sid = open_session(server)
    await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE)
    await send("prescription", prescription())
    assert server.repo.sessions[sid]["confirmation"] == "confirmed"
    # API 2 arriving after it changes nothing, and leaves no second notice.
    await send("patient_information", api2())
    assert len(server.repo.notices) == 1
    assert server.repo.heard[server.repo.auths[reply["jti"]]["hospital_id"]]


async def test_refusal_erases_the_consultation(server):
    """AT-03, server side."""
    await send("patient_information", api2())
    _, reply = await mint()
    sid = open_session(server, segments=4)
    await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE)
    await send("prescription", prescription())

    result = await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid), device=DEVICE)
    assert (result["status"], result["objects_deleted"]) == ("refused", 4)
    assert server.repo.sessions[sid]["patient_id"] == "REDACTED"
    assert server.clinical.records == []                      # API 2 and prescription gone
    assert server.repo.notices == []
    audit = [a for a in server.repo.audits if a["event_type"] == "session.refused"][0]
    assert "P0012345" not in json.dumps(audit, default=str)   # SRS-CNS-06

    again = await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid), device=DEVICE)
    assert again["status"] == "refused"
    assert len([a for a in server.repo.audits if a["event_type"] == "session.refused"]) == 1


async def test_clinical_data_after_a_refusal_is_dropped(server):
    """AT-78: answered 202 as usual, and nothing kept."""
    _, reply = await mint()
    sid = open_session(server)
    await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE)
    await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid), device=DEVICE)

    for kind, body in (("patient_information", api2()), ("prescription", prescription())):
        status, stored = await send(kind, body)
        assert (status, stored["code"], stored["record_id"]) == (202, "ACCEPTED", None)
    assert server.clinical.records == []


async def test_offline_refusal_of_an_unknown_session_is_remembered(server):
    sid = next(ULIDS)
    result = await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid), device=DEVICE)
    assert result["status"] == "refused"
    assert await server.repo.refusal(sid) is not None      # a later open gets 409


async def test_refusal_of_another_devices_session_is_forbidden(server):
    sid = open_session(server, device=OTHER_DEVICE)
    with pytest.raises(api_v2.HTTPException) as err:
        await api_v2.refuse_session(api_v2.RefuseRequest(session_id=sid), device=DEVICE)
    assert err.value.status_code == 403


# ============================================================
# Channel B
# ============================================================

@pytest.mark.parametrize("key", [None, "", "wrong"])
async def test_missing_or_wrong_key_stores_nothing(server, key):
    """AT-68."""
    status, reply = await send("patient_information", api2(), key=key)
    # No credential at all is answered as a missing token, the method CMED moves to.
    assert (status, reply["code"]) == (401, "INVALID_KEY" if key else "INVALID_TOKEN")
    assert server.clinical.records == []


async def test_revoked_key_is_refused(server):
    server.repo.keys[clinical.key_digest(KEY)]["revoked"] = True
    assert (await send("patient_information", api2()))[1]["code"] == "INVALID_KEY"


async def test_malformed_and_oversized_bodies(server):
    assert (await send("patient_information", None, raw=b"{nope"))[1]["code"] == \
        "MALFORMED_JSON"
    assert (await send("patient_information", None, raw=b"[1]"))[1]["code"] == \
        "MALFORMED_JSON"
    status, reply = await send("patient_information", api2(), length=2_000_000)
    assert (status, reply["code"]) == (413, "TOO_LARGE")
    status, reply = await send("patient_information", None,
                               raw=b'{"x":"' + b"a" * 1_000_001 + b'"}')
    assert (status, reply["code"]) == (413, "TOO_LARGE")


async def test_five_field_problems_are_400(server):
    body = api2()
    del body["start_time"]
    status, reply = await send("patient_information", body)
    assert (status, reply["code"], reply["fields"]) == (400, "MISSING_FIELD", ["start_time"])
    status, reply = await send("prescription", prescription(doctor_id="DR 42"))
    assert (status, reply["code"]) == (400, "INVALID_IDENTIFIER")


async def test_odd_values_are_accepted_with_warnings_never_quarantined(server):
    """
    AT-49, as changed: a message is refused only for its five fields. Odd
    values are accepted - the body stored unchanged - and answered with
    warnings, so the recording is still confirmed and nothing is lost.
    """
    body = api2(demographics="not an object")
    del body["previous_visit"]
    status, reply = await send("patient_information", body)
    assert (status, reply["code"]) == (202, "ACCEPTED")
    assert {w["field"] for w in reply["warnings"]} == {"demographics", "previous_visit"}
    assert server.clinical.quarantined == []
    assert len(server.clinical.records) == 1

    status, reply = await send("prescription", prescription(items="Paracetamol 500mg"))
    assert (status, reply["code"]) == (202, "ACCEPTED")
    assert any(w["field"] == "items" for w in reply["warnings"])

    # A clean message carries no warnings at all.
    status, reply = await send("patient_information", api2(patient_id="P0099999"))
    assert status == 202 and "warnings" not in reply


async def test_the_same_request_twice_is_one_record(server):
    """AT-50."""
    first = await send("patient_information", api2())
    second = await send("patient_information", api2())
    assert (second[0], second[1]["code"]) == (200, "ALREADY_RECEIVED")
    assert second[1]["record_id"] == first[1]["record_id"]
    assert len(server.clinical.records) == 1


async def test_a_changed_prescription_is_a_new_version(server):
    """AT-69."""
    assert (await send("prescription", prescription()))[1]["version"] == 1
    assert (await send("prescription", prescription(advice="rest, fluids")))[1]["version"] == 2
    assert (await send("prescription", prescription()))[1]["code"] == "ALREADY_RECEIVED"


async def test_prescription_before_patient_information(server):
    """AT-70."""
    assert (await send("prescription", prescription()))[0] == 202
    assert (await send("patient_information", api2()))[0] == 202
    assert (await mint())[1]["confirmation"] == "confirmed"


async def test_unknown_fields_are_stored_not_rejected(server):
    """SRS-CHB-11."""
    status, _ = await send("patient_information", api2(blood_group="O+", ward="OPD-2"))
    assert status == 202
    assert server.clinical.records[0]["body"]["blood_group"] == "O+"


async def test_unmapped_clinic_is_stored_but_confirms_nothing(server):
    other = {**FIELDS, "hospital_id": "CMED-NEW-SITE"}
    status, _ = await send("patient_information", api2(**other))
    assert status == 202
    assert server.clinical.records[0]["hospital_id"] is None
    assert server.repo.alerts[-1]["alert_type"] == "unmapped_clinic"


# ============================================================
# Receipts on custody, and the webhook
# ============================================================

async def test_a_receipt_is_issued_the_moment_a_piece_is_verified(server):
    """SRS-REC-15: signed, and verifiable with the receipt public key."""
    sha = integrity.sha256_bytes(b"audio")
    assert await api_v2._issue_custody_receipt("01JB8XQ4M7YZ2K9V3N5P6R8T0W", 3, sha)
    stored = server.repo.receipts[-1]
    assert (stored["scope"], stored["seq_no"]) == ("segment", 3)
    server.receipt_public.verify(
        stored["signature"],
        integrity.digest(integrity.RECEIPT_DOMAIN, integrity.canonical_json(stored["payload"])))

    api_v2.ctx.signer = None
    assert not await api_v2._issue_custody_receipt("01JB8XQ4M7YZ2K9V3N5P6R8T0W", 4, sha)


async def test_the_cmed_webhook_is_off_unless_switched_on(monkeypatch):
    """Decision D2."""
    from webhooks.cmed_webhook import cmed_webhook_enabled
    monkeypatch.delenv("AIMS_CMED_WEBHOOK_ENABLED", raising=False)
    assert cmed_webhook_enabled() is False
    monkeypatch.setenv("AIMS_CMED_WEBHOOK_ENABLED", "true")
    assert cmed_webhook_enabled() is True


# ============================================================
# The cloud copy (SRS-ARC-08..13)
# ============================================================

STEM = "P0012345_DR0042_HOSP003_101432_102847_20260913"


async def archived(server, *, segments=3, stem=STEM):
    """A consultation confirmed, closed and archived at UIU."""
    await send("patient_information", api2())
    _, reply = await mint()
    sid = open_session(server, segments=segments)
    await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE)
    server.repo.sessions[sid].update(
        file_stem=stem, closed_at=NOW(), total_duration_seconds=855.0)
    await api_v2.archive_complete(api_v2.ArchiveCompleteRequest(
        session_id=sid, archive_relpath=f"HOSP003/DR0042/2026-09-13/{stem}/{stem}.wav",
        sha256="ab" * 32, bytes=1_500_044, segments=joined(server, sid)))
    return sid


def joined(server, sid):
    """The pieces the archive worker joined: every one the server holds."""
    return [api_v2.JoinedSegment(seq_no=s["seq_no"], sha256=bytes(s["sha256"]).hex())
            for s in server.repo.segments.get(sid, [])]


def copy_of(server, kind, key, *, version=1, bytes_=900_000, md5="ab" * 16,
            uploaded=True):
    """One object as the worker reports it, and as the store then holds it."""
    if uploaded:
        store = server.copy_json if kind == "json" and server.copy_json else server.copy
        store.accept(key, bytes_, md5)
    return {"kind": kind, "object_key": key, "version": version, "bytes": bytes_,
            "sha256": "cd" * 32, "plain_sha256": "ef" * 32, "md5": md5}


async def test_the_pieces_are_kept_until_the_copy_is_made(server):
    """AT-64, SRS-ARC-08: archiving no longer empties the bucket."""
    sid = await archived(server)
    assert server.bucket.removed == []
    assert server.repo.sessions[sid].get("copied_at") is None

    pending = await api_v2.archive_copy_pending()
    assert [p["session_id"] for p in pending["sessions"]] == [sid]
    assert pending["sessions"][0]["archive_sha256"] == "ab" * 32


async def test_the_copy_goes_to_its_own_bucket_under_the_recording_name(server):
    sid = await archived(server)
    for kind, suffix in (("audio", "wav.enc"), ("json", "json.enc")):
        place = await api_v2.archive_copy_authorize(
            api_v2.CopyAuthorizeRequest(session_id=sid, kind=kind))
        # Hospital, doctor, day, then the visit's folder (18 Nov): no visit_id came, so
        # CMED's start_time names the visit.
        assert place["object_key"] == (f"HOSP003/DR0042/2026-09-13/"
                                       f"P0012345_DR0042_20260913T101432/{STEM}.v1.{suffix}")
        assert place["version"] == 1
        # The audio goes to cold storage; the JSON to the warm bucket beside it.
        assert place["bucket"] == ("aimscribe-copies" if kind == "audio"
                                   else "aimscribe-clinical-json")
        assert place["upload_url"].startswith(f"https://{place['bucket']}.example/put/")
        # Nothing is ever read back from cold storage, so no address for it.
        assert "download_url" not in place


async def test_the_pieces_go_only_after_the_copy_is_recorded(server):
    """AT-64, SRS-ARC-09 steps 6 and 7."""
    sid = await archived(server, segments=4)
    result = await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
        session_id=sid, copies=[copy_of(server, "audio", "copies/a.v1.wav.enc"),
                                copy_of(server, "json", "copies/a.v1.json.enc", bytes_=2048)]))
    assert (result["status"], result["objects_deleted"]) == ("copied", 4)
    assert len(server.bucket.removed) == 4
    assert server.repo.sessions[sid]["copied_at"] is not None
    assert server.repo.sessions[sid]["segments_deleted_at"] is not None
    assert {c["kind"] for c in server.repo.copies} == {"audio", "json"}
    assert any(a["event_type"] == "session.copied" for a in server.repo.audits)
    # Copied once: it leaves the worker's list.
    assert await api_v2.archive_copy_pending() == {"sessions": []}


async def test_a_json_alone_never_deletes_the_pieces(server):
    """The audio copy is what makes deletion safe, not the JSON beside it."""
    sid = await archived(server, segments=2)
    with pytest.raises(HTTPException) as refused:
        await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
            session_id=sid, copies=[copy_of(server, "json", "copies/b.v1.json.enc", bytes_=2048)]))
    assert refused.value.status_code == 409
    assert server.bucket.removed == []


async def test_a_copy_recorded_twice_finishes_instead_of_failing(server):
    """AT-65: stopped between the upload and the database, the retry completes."""
    sid = await archived(server, segments=2)
    body = api_v2.CopyCompleteRequest(
        session_id=sid, copies=[copy_of(server, "audio", "copies/c.v1.wav.enc")])
    first = await api_v2.archive_copy_complete(body)
    second = await api_v2.archive_copy_complete(body)
    assert (first["objects_deleted"], second["objects_deleted"]) == (2, 0)
    assert len([c for c in server.repo.copies if c["session_id"] == sid]) == 1


async def test_a_late_prescription_asks_for_the_json_again(server):
    """SRS-ARC-13."""
    sid = await archived(server)
    await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
        session_id=sid, copies=[copy_of(server, "audio", "copies/d.v1.wav.enc"),
                                copy_of(server, "json", "copies/d.v1.json.enc", bytes_=2048)]))

    status, _ = await send("prescription", prescription())
    assert status == 202
    waiting = await api_v2.archive_json_pending()
    assert [w["session_id"] for w in waiting["sessions"]] == [sid]

    # The new JSON is a new object; the first one stays.
    place = await api_v2.archive_copy_authorize(
        api_v2.CopyAuthorizeRequest(session_id=sid, kind="json"))
    assert place["version"] == 2 and ".v2.json.enc" in place["object_key"]
    result = await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
        session_id=sid, final=False,
        copies=[copy_of(server, "json", place["object_key"], version=2, bytes_=2500)]))
    assert result["objects_deleted"] == 0
    assert await api_v2.archive_json_pending() == {"sessions": []}
    assert len([c for c in server.repo.copies if c["kind"] == "json"]) == 2
    assert any(a["event_type"] == "session.json_rewritten" for a in server.repo.audits)


async def test_a_prescription_before_archiving_asks_for_nothing(server):
    """The JSON is written with the audio anyway."""
    await send("patient_information", api2())
    _, reply = await mint()
    sid = open_session(server, segments=1)
    await api_v2._link_grant(sid, reply["jti"], "P0012345", DEVICE)
    await send("prescription", prescription())
    assert await api_v2.archive_json_pending() == {"sessions": []}


async def test_the_json_beside_the_audio_carries_both_halves(server):
    """§8.8: what CMED holds, and what the recording is."""
    sid = await archived(server)
    document = await api_v2.archive_clinical_document(sid)

    assert document["file_stem"] == STEM
    assert document["patient"]["full_name"] is None        # names are not kept
    assert document["visit"]["doctor_id"] == "DR0042"
    assert document["recording"]["session_id"] == sid
    assert document["recording"]["audio_sha256"] == "ab" * 32
    assert document["recording"]["confirmation"] == "confirmed"
    assert server.clinical.read_by == "archive-worker"


async def test_a_refused_consultation_leaves_nothing_for_the_json(server):
    """SRS-CNS-06: no patient, no name, nothing to write."""
    sid = await archived(server)
    # Archived, so past what an unsigned refusal may erase: a person does it.
    await api_v2.admin_erase_session(sid, actor="tests")
    document = await api_v2.archive_clinical_document(sid)
    assert "patient" not in document
    assert document["recording"]["session_id"] == sid


async def test_a_failed_copy_is_visible(server):
    """SRS-ARC-10: it is retried, and it is not silent."""
    sid = await archived(server)
    await api_v2.archive_copy_failed(api_v2.CopyFailedRequest(
        session_id=sid, step="decode",
        message="the FLAC does not decode to the archived audio"))
    alert = server.repo.alerts[-1]
    assert alert["alert_type"] == "cloud_copy_failed"
    assert alert["detail"]["step"] == "decode"
    assert server.bucket.removed == []      # the pieces stay


async def test_without_a_copy_bucket_the_old_behaviour_stands(server):
    """An existing deployment keeps working until the bucket is configured."""
    api_v2.ctx.copy = None
    sid = await archived(server, segments=2,
                         stem="P9_DR0042_HOSP003_101432_102847_20260913")
    assert len(server.bucket.removed) == 2
    assert server.repo.sessions[sid]["segments_deleted_at"] is not None


async def test_the_clean_up_never_reaches_a_copy(server):
    """AT-67, SRS-ARC-12: the credential that deletes pieces must not touch copies."""
    sid = await archived(server, segments=1)
    server.repo.segments[sid][0]["object_key"] = "copies/HOSP003/one.v1.wav.enc"

    result = await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
        session_id=sid, copies=[copy_of(server, "audio", "copies/HOSP003/one.v1.wav.enc")]))
    assert result["objects_deleted"] == 0
    assert server.bucket.removed == []


# ============================================================
# The copy is verified by asking the store (SRS-ARC-09 step 5)
# ============================================================

async def test_a_copy_the_store_does_not_have_is_refused(server):
    """An upload that reported success and stored nothing must not free the pieces."""
    sid = await archived(server, segments=3)
    with pytest.raises(HTTPException) as refused:
        await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
            session_id=sid,
            copies=[copy_of(server, "audio", "copies/missing.v1.wav.enc",
                            uploaded=False)]))
    assert refused.value.status_code == 409
    assert server.bucket.removed == []                      # the pieces stay
    assert server.repo.copies == []                         # nothing recorded
    assert server.repo.alerts[-1]["alert_type"] == "cloud_copy_unverified"


async def test_a_copy_stored_short_is_refused(server):
    """The size the store holds must be the size that was sent."""
    sid = await archived(server, segments=3)
    server.copy.accept("copies/short.v1.wav.enc", 500_000, "ab" * 16)
    with pytest.raises(HTTPException) as refused:
        await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
            session_id=sid,
            copies=[copy_of(server, "audio", "copies/short.v1.wav.enc",
                            bytes_=900_000, uploaded=False)]))
    assert "900000 were sent" in refused.value.detail
    assert server.bucket.removed == []


async def test_a_copy_whose_fingerprint_differs_is_refused(server):
    """Right size, wrong bytes - the store's own fingerprint catches it."""
    sid = await archived(server, segments=3)
    server.copy.accept("copies/wrong.v1.wav.enc", 900_000, "99" * 16)
    with pytest.raises(HTTPException) as refused:
        await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
            session_id=sid,
            copies=[copy_of(server, "audio", "copies/wrong.v1.wav.enc",
                            md5="ab" * 16, uploaded=False)]))
    assert refused.value.status_code == 409
    assert server.repo.alerts[-1]["detail"]["problem"].startswith("the store's fingerprint")
    assert server.bucket.removed == []


async def test_a_multipart_upload_is_checked_by_size(server):
    """A large object's ETag is not its MD5; the size check stands alone."""
    sid = await archived(server, segments=2)
    server.copy.accept("copies/big.v1.wav.enc", 900_000, "d41d8cd98f00b204e9800998ecf8427e-3")
    result = await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
        session_id=sid,
        copies=[copy_of(server, "audio", "copies/big.v1.wav.enc", uploaded=False)]))
    assert result["status"] == "copied"


async def test_the_json_is_verified_in_its_own_store(server):
    """The warm bucket is a different store with its own credentials."""
    sid = await archived(server, segments=1)
    # Reported as in the audio store, but only the JSON store was written to.
    server.copy_json.accept("copies/only-json.v1.json.enc", 2048, "ab" * 16)
    result = await api_v2.archive_copy_complete(api_v2.CopyCompleteRequest(
        session_id=sid, final=False,
        copies=[copy_of(server, "json", "copies/only-json.v1.json.enc",
                        bytes_=2048, uploaded=False)]))
    assert result["status"] == "recorded"
    assert "copies/only-json.v1.json.enc" not in server.copy.objects


async def test_one_store_for_both_when_no_warm_bucket_is_configured(server):
    """AIMS_JSON_BUCKET unset: the JSON simply goes with the audio."""
    api_v2.ctx.copy_json = None
    sid = await archived(server, segments=1)
    place = await api_v2.archive_copy_authorize(
        api_v2.CopyAuthorizeRequest(session_id=sid, kind="json"))
    assert place["bucket"] == "aimscribe-copies"


async def test_a_recording_is_confirmed_when_cmed_and_the_open_cross(server):
    """
    SRS-CNF-07: API 2 and the recording opening at the same moment.

    Channel B looks for the grant, sees no session yet, and leaves the
    confirming to the open; the open looks at the grant, sees no notice yet,
    and leaves it to Channel B. Each defers to the other, and the recording
    used to stay pending for ever - never archived, and erased at 24 hours.
    Found by the 14-room simulation.
    """
    _, reply = await mint()
    jti = reply["jti"]
    sid = open_session(server, segments=1)

    # Channel B gets as far as claiming the notice while the session is still
    # opening: the grant it read has no session_id.
    notice = await server.repo.record_notice(visit_of(), hospital_id="HOSP003",
                                             clinical_record_id=1)
    assert await server.repo.claim_notice(notice, jti)

    # Now the open completes. It sees the claimed notice and opens confirmed.
    assert await api_v2._link_grant(sid, jti, "P0012345", DEVICE) == "confirmed"


async def test_the_sweep_confirms_what_the_crossing_left_behind(server):
    """The backstop: whatever the interleaving, it resolves on the next sweep."""
    _, reply = await mint()
    jti = reply["jti"]
    sid = open_session(server, segments=1)
    await api_v2._link_grant(sid, jti, "P0012345", DEVICE)
    assert server.repo.sessions[sid]["confirmation"] == "pending"

    # CMED's notice arrives and is claimed, but the moment passes without
    # either side confirming the session.
    notice = await server.repo.record_notice(visit_of(), hospital_id="HOSP003",
                                             clinical_record_id=1)
    await server.repo.claim_notice(notice, jti)
    assert server.repo.sessions[sid]["confirmation"] == "pending"

    result = await api_v2.maintenance_sweep()
    assert result["reconciled"] == 1
    assert server.repo.sessions[sid]["confirmation"] == "confirmed"
    assert any(a["event_type"] == "session.confirmed" and a["detail"].get("reconciled")
               for a in server.repo.audits)


def _wav_piece() -> bytes:
    import io as _io
    import wave as _wave
    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x10\x00" * 1600)
    return buf.getvalue()


async def _commit(session_id, audio_sha: str):
    return await api_v2.commit_segment(api_v2.CommitRequest(
        session_id=session_id, seq_no=1, object_key=f"audio/{session_id}/1.wav",
        sha256=audio_sha, bytes=len(_wav_piece()), duration_seconds=1.0,
        captured_start_at=NOW().isoformat(), captured_end_at=NOW().isoformat(),
        is_final=False, chain_entry={"entry_no": 1, "entry_type": "segment"}),
        device=DEVICE)


async def test_a_piece_that_reads_back_on_the_second_try_is_not_refused(server, monkeypatch):
    """
    Storage fails transiently. Refusing on the first failure makes the
    recorder upload the whole piece again, so a busy minute costs the network
    several times what it should (seen in the 28-room load test).
    """
    audio = _wav_piece()
    attempts = {"n": 0}

    def flaky(object_key):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ConnectionError("connection reset by the bucket")
        return audio

    monkeypatch.setattr(api_v2, "_read_object", flaky)
    sid = open_session(server)
    with pytest.raises(HTTPException) as stopped:
        await _commit(sid, integrity.sha256_bytes(audio).hex())

    # It read the piece on the second try and went on to the chain, which is
    # where this malformed entry is refused - not at the storage read.
    assert attempts["n"] == 2
    assert stopped.value.status_code == 400


async def test_a_piece_that_never_reads_back_is_refused(server, monkeypatch):
    """The server must never record a piece it has not verified (SRS-REC-13)."""
    attempts = {"n": 0}

    def always_fails(object_key):
        attempts["n"] += 1
        raise ConnectionError("gone")

    monkeypatch.setattr(api_v2, "_read_object", always_fails)
    sid = open_session(server)
    with pytest.raises(HTTPException) as refused:
        await _commit(sid, "ab" * 32)
    assert refused.value.status_code == 502
    assert attempts["n"] == 3          # tried, waited, tried, waited, tried


async def test_the_worker_is_told_the_name_the_recording_was_given(server):
    """
    SRS-SES-05: the file on disk, the database, the clinical record and the
    cloud copy must all call a recording the same thing.

    The name is decided when the recording closes, and the worker is what
    writes the file - so it has to be told. It was not, and the archive got
    the older form while everything else used the new one. Found on the bench.
    """
    sid = open_session(server, segments=2)
    server.repo.sessions[sid].update(
        file_stem="P0012345_DR0042_HOSP003_101432_102847_20260913", confirmation="confirmed",
        closed_at=NOW(), sample_rate=44100, channels=1, sample_width=2,
        manifest={}, total_duration_seconds=855.0)

    pending = await api_v2.archive_pending()
    mine = next(s for s in pending["sessions"] if s["session_id"] == sid)
    assert mine["file_stem"] == "P0012345_DR0042_HOSP003_101432_102847_20260913"

    # And the worker uses it as given, rather than building its own.
    sys.path.insert(0, str(BACKEND / "archive_worker"))
    import archive
    assert archive.name_for(mine, NOW(), NOW()) ==         "P0012345_DR0042_HOSP003_101432_102847_20260913.wav"


async def test_a_cloud_copy_is_erased_only_when_the_store_no_longer_has_it():
    """
    Under a bucket lock a delete may be answered and the object kept. It counts
    as erased only once the store says it is gone; until then it is retried.
    """
    class Store:
        bucket = "aimscribe-archive"

        def __init__(self, keeps=False, refuses=False):
            self.held = {"a.wav.enc"}
            self.keeps, self.refuses = keeps, refuses
            self.client = SimpleNamespace(remove_object=self._remove, stat_object=self._stat)

        def _remove(self, bucket, key):
            if self.refuses:
                raise RuntimeError("AccessDenied: object is locked")
            if not self.keeps:
                self.held.discard(key)

        def _stat(self, bucket, key):
            if key not in self.held:
                raise RuntimeError("NoSuchKey")
            return SimpleNamespace(size=1)

    key = {"kind": "audio", "object_key": "a.wav.enc"}
    try:
        for store, left in ((Store(), []), (Store(keeps=True), [key]),
                            (Store(refuses=True), [key])):
            api_v2.ctx.copy = store
            assert await api_v2._delete_cloud_objects([key]) == left
    finally:
        api_v2.ctx.copy = None
