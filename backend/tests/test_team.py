"""
Who runs the data collectors (30 Nov 2026; every hospital since 20 Dec 2026).

    owner (admin)   every power, every hospital, as before
    researcher      adds (with the DC ID), moves, takes off and corrects the
                    data collectors of every hospital - never an admin, CMED
                    staff or another researcher; the owner is told of each change
    collector, CMED none of it
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))

try:
    from test_db_integration import _portal_app, _sign_in, dbs, pg  # noqa: E402,F401
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False

pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")]

H = {"X-AIMS-Portal": "1"}
TEAM = "/api/v2/dashboard/team"


def _app(dbs, monkeypatch, who):
    import team
    client = _portal_app(dbs, monkeypatch, google_email=who)
    client._transport.app.include_router(team.router)
    return client


async def _hospitals(dbs, *ids):
    async with dbs.rec.acquire() as conn:
        for hid in ids:
            await conn.execute("INSERT INTO hospitals (hospital_id, name, timezone) VALUES "
                               "($1, $2, 'Asia/Dhaka') ON CONFLICT DO NOTHING", hid, hid)


async def _as(client, who, email):
    client.cookies.clear()
    who["value"] = email
    assert (await _sign_in(client)).status_code == 302


async def _researcher(client, who, email, hospitals):
    await _as(client, who, "owner@uiu.example")
    assert (await client.post("/api/v2/admin/people", headers=H,
                              json={"email": email, "role": "researcher"})).status_code == 200
    import portal
    async with portal._pool().acquire() as conn:
        for hid in hospitals:
            await conn.execute("INSERT INTO researcher_hospitals (email, hospital_id, added_by) "
                               "VALUES ($1, $2, 'test') ON CONFLICT DO NOTHING", email, hid)


async def test_a_researcher_runs_the_collectors_of_every_hospital(dbs, monkeypatch):
    """
    20 Dec 2026 (the owner): researchers add, move and take off data collectors
    at EVERY hospital, with their DC ID - but never an admin or a researcher.
    """
    import team
    told = []

    async def tell(text):
        told.append(text)
    monkeypatch.setattr(team, "tell_owner", tell)
    await _hospitals(dbs, "HOSP_T1", "HOSP_T2")
    who = {"value": "owner@uiu.example"}
    async with _app(dbs, monkeypatch, who) as client:
        await _researcher(client, who, "lead1@uni.example", ["HOSP_T1"])
        # the owner puts someone at the other hospital, with an ID
        assert (await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "far@gmail.example", "hospital_id": "HOSP_T2",
            "collector_code": "dc-01"})).status_code == 200
        assert (await client.post("/api/v2/admin/people", headers=H, json={
            "email": "peer@uni.example", "role": "researcher"})).status_code == 200

        await _as(client, who, "lead1@uni.example")
        added = await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "Near@Gmail.example", "hospital_id": "HOSP_T1",
            "collector_code": "DC-07", "official_name": "Near Person", "phone": "+880 1700"})
        assert added.status_code == 200, added.text
        assert added.json()["email"] == "near@gmail.example"
        assert added.json()["collector_code"] == "DC-07"
        assert told == ["\U0001F465 lead1@uni.example added data collector "
                        "near@gmail.example at HOSP_T1"]

        # every hospital, not only the one they look after
        seen = (await client.get(TEAM)).json()
        assert seen["role"] == "researcher" and "unplaced" in seen
        assert {"HOSP_T1", "HOSP_T2"} <= {h["hospital_id"] for h in seen["hospitals"]}
        t2 = next(h for h in seen["hospitals"] if h["hospital_id"] == "HOSP_T2")
        assert [c["email"] for c in t2["collectors"]] == ["far@gmail.example"]

        # a new collector at a hospital they do not look after
        other = await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "x@gmail.example", "hospital_id": "HOSP_T2", "collector_code": "DC-08"})
        assert other.status_code == 200, other.text
        # an ID already held by someone else is refused before anything is written
        taken = await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "y@gmail.example", "hospital_id": "HOSP_T2", "collector_code": "DC-01"})
        assert taken.status_code == 409 and "far@gmail.example" in taken.json()["detail"]

        # move another hospital's collector: account and ID stay
        moved = await client.post(f"{TEAM}/collectors/move", headers=H, json={
            "email": "far@gmail.example", "hospital_id": "HOSP_T1"})
        assert moved.status_code == 200, moved.text
        assert moved.json()["from"] == ["HOSP_T2"]
        assert "moved data collector far@gmail.example from HOSP_T2 to HOSP_T1" in told[-1]
        again = await client.post(f"{TEAM}/collectors/move", headers=H, json={
            "email": "far@gmail.example", "hospital_id": "HOSP_T1"})
        assert again.status_code == 409
        assert (await client.post(f"{TEAM}/collectors/move", headers=H, json={
            "email": "far@gmail.example", "hospital_id": "NOWHERE"})).status_code == 404

        # never a researcher, an admin or the owner
        for email, status in (("peer@uni.example", 409), ("owner@uiu.example", 409)):
            r = await client.post(f"{TEAM}/collectors", headers=H,
                                  json={"email": email, "hospital_id": "HOSP_T1"})
            assert r.status_code == status, (email, r.text)
        assert (await client.post(f"{TEAM}/collectors/remove", headers=H, json={
            "email": "peer@uni.example"})).status_code == 403
        assert (await client.post(f"{TEAM}/collectors/move", headers=H, json={
            "email": "peer@uni.example", "hospital_id": "HOSP_T2"})).status_code == 403
        # nor the admin pages
        assert (await client.post("/api/v2/admin/people", headers=H, json={
            "email": "sneak@gmail.example", "role": "collector"})).status_code == 403
        # a signed-in browser must say so (no cross-site use)
        assert (await client.post(f"{TEAM}/collectors", json={
            "email": "csrf@gmail.example", "hospital_id": "HOSP_T1"})).status_code == 403
        assert (await client.post(f"{TEAM}/collectors/move", json={
            "email": "far@gmail.example", "hospital_id": "HOSP_T2"})).status_code == 403

        # any collector corrected, then taken off
        fixed = await client.post(f"{TEAM}/collectors/details", headers=H, json={
            "email": "far@gmail.example", "phone": "+880 1800"})
        assert fixed.status_code == 200 and fixed.json()["collector_code"] == "DC-01"
        gone = await client.post(f"{TEAM}/collectors/remove", headers=H,
                                 json={"email": "near@gmail.example"})
        assert gone.status_code == 200
        assert "took data collector near@gmail.example off HOSP_T1" in told[-1]

    async with dbs.rec.acquire() as conn:
        rows = {r["email"]: r for r in await conn.fetch(
            "SELECT email, role, added_by, removed_at, removed_by, collector_code, place_id "
            "FROM portal_people WHERE email IN ('near@gmail.example', 'x@gmail.example', "
            "'y@gmail.example', 'sneak@gmail.example', 'peer@uni.example', "
            "'far@gmail.example')")}
        audits = await conn.fetch("SELECT event_type, actor_id FROM audit_log "
                                  "WHERE detail->>'via' = 'team' AND actor_id = "
                                  "'lead1@uni.example'")
        t1 = await team.collector_hospitals(conn, rows["far@gmail.example"]["place_id"])
    assert rows["near@gmail.example"]["added_by"] == "lead1@uni.example"
    assert rows["near@gmail.example"]["removed_by"] == "lead1@uni.example"
    assert rows["x@gmail.example"]["collector_code"] == "DC-08"
    assert rows["far@gmail.example"]["collector_code"] == "DC-01" and t1 == ["HOSP_T1"]
    assert rows["peer@uni.example"]["role"] == "researcher"          # untouched
    assert "y@gmail.example" not in rows and "sneak@gmail.example" not in rows
    assert {"portal.person_added", "portal.person_moved", "portal.person_removed",
            "person.details"} <= {a["event_type"] for a in audits}


async def test_a_collector_gets_the_hospitals_own_place(dbs, monkeypatch):
    await _hospitals(dbs, "HOSP_T3")
    who = {"value": "owner@uiu.example"}
    async with _app(dbs, monkeypatch, who) as client:
        await _as(client, who, "owner@uiu.example")
        one = (await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "c1@gmail.example", "hospital_id": "HOSP_T3"})).json()
        two = (await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "c2@gmail.example", "hospital_id": "HOSP_T3"})).json()
        assert one["place_id"] == two["place_id"]                   # one place per hospital
        seen = (await client.get(TEAM)).json()
        mine = [h for h in seen["hospitals"] if h["hospital_id"] == "HOSP_T3"][0]
        assert sorted(c["email"] for c in mine["collectors"]) == ["c1@gmail.example",
                                                                  "c2@gmail.example"]
        # the collector sees that hospital: /auth/me gives their place
        await _as(client, who, "c1@gmail.example")
        assert (await client.get("/auth/me")).json()["place_id"] == one["place_id"]
        # and may not use the team page
        assert (await client.get(TEAM)).status_code == 403
        assert (await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "c3@gmail.example", "hospital_id": "HOSP_T3"})).status_code == 403
    async with dbs.rec.acquire() as conn:
        covers = await conn.fetch("SELECT hospital_id FROM place_hospitals WHERE place_id = $1 "
                                  "AND removed_at IS NULL", one["place_id"])
    assert [r["hospital_id"] for r in covers] == ["HOSP_T3"]


async def test_cmed_staff_have_no_team_page(dbs, monkeypatch):
    who = {"value": "owner@uiu.example"}
    async with _app(dbs, monkeypatch, who) as client:
        await _as(client, who, "owner@uiu.example")
        assert (await client.post("/api/v2/admin/people", headers=H, json={
            "email": "team@cmed.example", "role": "cmed"})).status_code == 200
        await _as(client, who, "team@cmed.example")
        assert (await client.get(TEAM)).status_code == 403
        assert (await client.post(f"{TEAM}/collectors", headers=H, json={
            "email": "c9@gmail.example", "hospital_id": "HOSP003"})).status_code == 403


async def test_the_owner_is_told_by_telegram_when_connected(dbs, monkeypatch):
    import collectors
    import portal
    import team
    sent = []

    async def fake(chat_id, text, **kw):
        sent.append((chat_id, text, kw.get("silent")))
        return 1, None
    monkeypatch.setattr(collectors, "send_telegram_message", fake)
    monkeypatch.setenv("AIMS_PORTAL_OWNER_EMAIL", "owner@uiu.example")
    monkeypatch.setattr(portal, "_pool", lambda: dbs.rec)
    async with dbs.rec.acquire() as conn:
        await conn.execute("INSERT INTO collector_telegram (email, chat_id, username) "
                           "VALUES ('owner@uiu.example', 4242, 'owner') ON CONFLICT DO NOTHING")
    await team.tell_owner("hello")
    assert sent == [(4242, "hello", True)]


async def test_migration_055_puts_narayanganj_in_its_place_and_hides_empty_places(dbs):
    sql = (BACKEND / "scripts" / "055_v3_team_by_hospital.sql").read_text(encoding="utf-8")
    async with dbs.rec.acquire() as conn:
        await conn.execute("INSERT INTO hospitals (hospital_id, name, timezone) VALUES "
                           "('AALO_NARAYANGANJ', 'Narayanganj', 'Asia/Dhaka') "
                           "ON CONFLICT DO NOTHING")
        await conn.execute("UPDATE place_hospitals SET removed_at = now() "
                           "WHERE hospital_id = 'AALO_NARAYANGANJ'")
        typo = await conn.fetchval("INSERT INTO places (name) VALUES ('AALO_NARYANGANJ') "
                                   "ON CONFLICT (name) DO UPDATE SET hidden_at = NULL "
                                   "RETURNING place_id")
        empty = await conn.fetchval("INSERT INTO places (name) VALUES ('empty leftover') "
                                    "ON CONFLICT (name) DO UPDATE SET hidden_at = NULL "
                                    "RETURNING place_id")
        await conn.execute("INSERT INTO portal_people (email, role, added_by, place_id) "
                           "VALUES ('nar@gmail.example', 'collector', 'test', $1) "
                           "ON CONFLICT (email) DO UPDATE SET place_id = $1, removed_at = NULL",
                           typo)
        await conn.execute(sql)
        await conn.execute(sql)                                 # twice: changes nothing more
        linked = await conn.fetch("SELECT hospital_id FROM place_hospitals WHERE place_id = $1 "
                                  "AND removed_at IS NULL", typo)
        hidden = {r["place_id"]: r["hidden_at"] for r in await conn.fetch(
            "SELECT place_id, hidden_at FROM places WHERE place_id = ANY($1)", [typo, empty])}
    assert [r["hospital_id"] for r in linked] == ["AALO_NARAYANGANJ"]
    assert hidden[typo] is None and hidden[empty] is not None
