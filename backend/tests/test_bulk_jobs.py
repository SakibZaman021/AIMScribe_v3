"""
Resumable downloads into a folder (2 Jan 2027, bulk_jobs.py).

The owner: a researcher got at most 200 files a batch and 600 a day, and a
ZIP that broke off had to be downloaded again whole. The point of each test:
a download is every file of the selection the person does not have - no batch
size, no daily limit; any byte range of any file is exactly those bytes of
the archived file, so a cut or a pause continues from the byte it stopped at;
a file counts as downloaded only when its fingerprint is the archived one;
every failed try is kept, five set the file aside, and they can be tried
again; and only the person's own hospitals, in the download hours, are served.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))

try:
    from test_db_integration import (_RX, _bulk_app, _bulk_recording,  # noqa: E402
                                     _researcher, _unserve, _wav_for,
                                     _with_prescription_and_lab, dbs, pg)  # noqa: F401
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False

pytestmark = [pytest.mark.asyncio,
              pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")]

H = {"X-AIMS-Portal": "1"}
SAME = {"Sec-Fetch-Site": "same-origin"}
WINDOW = 300                      # the stand-in worker answers at most this many bytes
PIECE = 700                       # and the server at most this many per answer


def _worker(calls):
    """The archive worker standing in: /range slices the WAV a window at a time,
    /decrypt answers the prescription whole."""
    import httpx

    def worker(request):
        ask = json.loads(request.content)
        calls.append((request.url.path, ask))
        assert request.headers["X-Worker-Key"] == "the-worker-key"
        if request.url.path == "/decrypt":
            assert ask["expect"]["kind"] == "json"
            return httpx.Response(200, content=_RX, headers={"Content-Length": str(len(_RX))})
        assert request.url.path == "/range"
        wav = _wav_for(ask["expect"]["session_id"])
        size, start, end = len(wav), ask["start"], ask.get("end")
        if start >= size:
            return httpx.Response(416, json={"detail": "past the end"},
                                  headers={"X-Plain-Size": str(size)})
        stop = min(size - 1, start + WINDOW - 1, size - 1 if end is None else end)
        return httpx.Response(200, content=wav[start:stop + 1], headers={
            "X-Plain-Size": str(size), "X-Start": str(start), "X-End": str(stop)})
    return worker


def _app(dbs, monkeypatch, who, calls):
    import bulk_jobs
    monkeypatch.setattr(bulk_jobs, "PIECE_MAX", PIECE)
    monkeypatch.setattr(bulk_jobs, "BUSY_WAIT", 0.0)
    bulk_jobs._jobs.clear()
    bulk_jobs._allowed.clear()
    client = _bulk_app(dbs, monkeypatch, who, _worker(calls))
    client._transport.app.include_router(bulk_jobs.router)
    return client


async def _fetch(client, url, start=0):
    """A file from `start` to its end, piece by piece, as the page asks for it."""
    got, have, total = b"", start, None
    while total is None or have < total:
        r = await client.get(url, headers={**SAME, "Range": f"bytes={have}-{have + 8_000_000}"})
        assert r.status_code == 206, r.text
        first, rest = r.headers["content-range"].split(" ")[1].split("-")
        last, total = (int(x) for x in rest.split("/"))
        assert int(first) == have and len(r.content) == last - have + 1
        got += r.content
        have = last + 1
    return got


async def test_a_folder_download_takes_everything_left_and_counts_only_checked_files(
        dbs, monkeypatch):
    import bulk_jobs
    day = date(2026, 8, 21)
    sids = [await _bulk_recording(dbs, f"PJOB{n}", "DRJOBA", day, n) for n in range(3)]
    await _with_prescription_and_lab(dbs, sids[0], lab=True)
    # The old limits do not apply: batch size 2 and 1 file a day, and three files go.
    monkeypatch.setenv("AIMS_BULK_BATCH_SIZE", "2")
    monkeypatch.setenv("AIMS_BULK_DAILY_FILES", "1")
    calls: list = []
    who = {"value": ""}
    sel = {"hospital_id": "HOSP003", "from": day.isoformat(), "to": day.isoformat()}
    async with _app(dbs, monkeypatch, who, calls) as client:
        await _researcher(client, who, "folder@uni.example")
        job = (await client.post("/api/v2/dashboard/bulk/jobs", json=sel, headers=H)).json()
        assert job["added"] == 3 and job["recordings"] == 3 and job["outcome"] == "started"
        assert job["files"] == {"total": 6, "sent": 0, "waiting": 6, "failed": 0}
        base = f"/api/v2/dashboard/bulk/jobs/{job['id']}"
        man = (await client.get(base)).json()
        kinds = [(i["p"], i["k"]) for i in man["items"]]
        assert kinds == [(1, "audio"), (1, "prescription"), (1, "transcript"), (1, "ner"),
                         (2, "audio"), (3, "audio")]
        audio1 = man["items"][0]
        assert audio1["path"].startswith("HOSP003/DRJOBA/2026-08-21/")
        assert audio1["path"].endswith(".v1.wav")
        assert audio1["sha256"] == hashlib.sha256(_wav_for(sids[0])).hexdigest()
        # A ZIP batch is still a ZIP batch: the folder download is not in that list.
        assert (await client.get("/api/v2/dashboard/bulk/batches")).json()["batches"] == []

        # Any byte range is those bytes: a cut at any byte continues from that byte.
        wav = _wav_for(sids[0])
        url = f"{base}/files/1/audio"
        assert await _fetch(client, url) == wav
        for cut in (1, WINDOW - 1, WINDOW, PIECE + 17, len(wav) - 1):
            assert await _fetch(client, url, cut) == wav[cut:], cut
        past = await client.get(url, headers={**SAME, "Range": f"bytes={len(wav)}-"})
        assert past.status_code == 416 and past.headers["content-range"] == f"bytes */{len(wav)}"
        assert all(a["end"] - a["start"] < PIECE for p, a in calls if p == "/range")

        # A file whose fingerprint is not the archived one does not count.
        bad = await client.post(f"{url}/done", json={"sha256": "0" * 64, "bytes": len(wav)},
                                headers=H)
        assert bad.json()["ok"] is False and bad.json()["attempts"] == 1
        assert bad.json()["outcome"] == "waiting"
        ok = await client.post(f"{url}/done", headers=H, json={
            "sha256": hashlib.sha256(wav).hexdigest(), "bytes": len(wav)})
        assert ok.json()["ok"] is True and ok.json()["outcome"] == "sent"
        # Recording 1 has three more files: not downloaded until they arrive too.
        prev = (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()
        assert prev["downloaded"] == 0 and prev["limits"]["daily_files"] is None

        rx = await client.get(f"{base}/files/1/prescription", headers=SAME)
        assert rx.status_code == 206 and rx.content == _RX
        await client.post(f"{base}/files/1/prescription/done", headers=H, json={
            "sha256": hashlib.sha256(_RX).hexdigest(), "bytes": len(_RX)})
        for kind in ("transcript", "ner"):
            lab = await client.get(f"{base}/files/1/{kind}", headers=SAME)
            assert lab.status_code == 206 and json.loads(lab.content)
            assert lab.headers["x-content-sha256"] == hashlib.sha256(lab.content).hexdigest()
            done = await client.post(f"{base}/files/1/{kind}/done", headers=H, json={
                "sha256": hashlib.sha256(lab.content).hexdigest(), "bytes": len(lab.content)})
            assert done.json()["ok"] is True
        prev = (await client.get("/api/v2/dashboard/bulk/preview", params=sel)).json()
        assert prev["downloaded"] == 1 and prev["remaining"] == 2

        # Every failed try is kept; the fifth sets the file aside; retry puts it back.
        for n in range(1, 6):
            f = (await client.post(f"{base}/files/2/audio/failed", headers=H,
                                   json={"error": f"the connection broke ({n})"})).json()
            assert f["attempts"] == n
        assert f["outcome"] == "failed"
        man = (await client.get(base)).json()
        two = next(i for i in man["items"] if i["p"] == 2)
        assert (two["o"], two["a"], two["e"]) == ("failed", 5, "the connection broke (5)")
        assert man["files"]["failed"] == 1
        back = (await client.post(f"{base}/retry", headers=H)).json()
        assert back["back"] == 1
        two = next(i for i in (await client.get(base)).json()["items"] if i["p"] == 2)
        assert (two["o"], two["a"]) == ("waiting", 0)

        for p in (2, 3):
            body = await _fetch(client, f"{base}/files/{p}/audio")
            assert body == _wav_for(sids[p - 1])
            last = (await client.post(f"{base}/files/{p}/audio/done", headers=H, json={
                "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)})).json()
        assert last["job"]["outcome"] == "completed" and last["job"]["recordings_done"] == 3
        again = await client.post("/api/v2/dashboard/bulk/jobs", json=sel, headers=H)
        assert again.status_code == 409                       # nothing left: all three are his
        listed = (await client.get("/api/v2/dashboard/bulk/jobs")).json()["jobs"]
        assert [j["outcome"] for j in listed] == ["completed"]
    try:
        async with dbs.rec.acquire() as conn:
            events = [r["event_type"] for r in await conn.fetch(
                "SELECT event_type FROM audit_log WHERE actor_id = 'folder@uni.example' "
                "AND event_type LIKE 'recordings.job_%' ORDER BY id")]
        assert events[0] == "recordings.job_prepared"
        assert "recordings.job_downloading" in events
        assert events.count("recordings.job_downloaded") == 1
    finally:
        _unserve()


async def test_an_open_download_takes_what_arrives_later_and_stays_open(dbs, monkeypatch):
    import bulk
    day = date(2026, 8, 22)
    await _bulk_recording(dbs, "PJOBL0", "DRJOBB", day, 1)
    calls: list = []
    who = {"value": ""}
    sel = {"hospital_id": "HOSP003", "from": day.isoformat(), "to": day.isoformat(),
           "contents": ["audio"]}
    async with _app(dbs, monkeypatch, who, calls) as client:
        await _researcher(client, who, "later@uni.example")
        first = (await client.post("/api/v2/dashboard/bulk/jobs", json=sel, headers=H)).json()
        await _bulk_recording(dbs, "PJOBL1", "DRJOBB", day, 2)
        second = (await client.post("/api/v2/dashboard/bulk/jobs", json=sel, headers=H)).json()
        assert second["id"] == first["id"] and second["added"] == 1
        assert second["recordings"] == 2
        assert [i["p"] for i in (await client.get(
            f"/api/v2/dashboard/bulk/jobs/{first['id']}")).json()["items"]] == [1, 2]
        # Left for an hour, it is not ended as a ZIP batch that stopped moving is.
        async with dbs.rec.acquire() as conn:
            await conn.execute("UPDATE portal_batches SET progress_at = now() - interval "
                               "'1 hour' WHERE id = $1", first["id"])
            await bulk._tidy(conn)
            assert await conn.fetchval("SELECT outcome FROM portal_batches WHERE id = $1",
                                       first["id"]) == "started"
        stop = await client.post(f"/api/v2/dashboard/bulk/jobs/{first['id']}/stop", headers=H)
        assert stop.status_code == 200
        gone = await client.get(f"/api/v2/dashboard/bulk/jobs/{first['id']}/files/1/audio",
                                headers=SAME)
        assert gone.status_code == 410
    _unserve()


async def test_only_the_persons_own_hospitals_in_the_download_hours(dbs, monkeypatch):
    import bulk
    day = date(2026, 8, 23)
    await _bulk_recording(dbs, "PJOBR0", "DRJOBC", day, 1)
    calls: list = []
    who = {"value": ""}
    sel = {"hospital_id": "HOSP003", "from": day.isoformat(), "to": day.isoformat(),
           "contents": ["audio"]}
    async with _app(dbs, monkeypatch, who, calls) as client:
        await _researcher(client, who, "other@uni.example", hospitals=("HOSP009",))
        refused = await client.post("/api/v2/dashboard/bulk/jobs", json=sel, headers=H)
        assert refused.status_code == 403
        await _researcher(client, who, "mine@uni.example")
        job = (await client.post("/api/v2/dashboard/bulk/jobs", json=sel, headers=H)).json()
        url = f"/api/v2/dashboard/bulk/jobs/{job['id']}/files/1/audio"
        assert (await client.get(url, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403

        # Outside the download hours: a pause with when they open, nothing decrypted.
        monkeypatch.setenv("AIMS_BULK_HOURS", "22:00-07:00")
        monkeypatch.setattr(bulk, "_now_local", lambda: datetime(2027, 1, 2, 12, 0))
        before = len(calls)
        closed = await client.get(url, headers={**SAME, "Range": "bytes=0-"})
        assert closed.status_code == 423
        assert closed.json()["window"]["opens_in_minutes"] == 600
        assert len(calls) == before
        monkeypatch.setattr(bulk, "_now_local", lambda: datetime(2027, 1, 2, 23, 0))
        assert (await client.get(url, headers={**SAME, "Range": "bytes=0-"})).status_code == 206

        # Someone else's download is not there for them.
        await _researcher(client, who, "third@uni.example")
        assert (await client.get(f"/api/v2/dashboard/bulk/jobs/{job['id']}")).status_code == 404
        assert (await client.get(url, headers=SAME)).status_code == 404
    _unserve()
