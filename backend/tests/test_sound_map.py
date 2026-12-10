"""
1 Dec 2026: the sound map - where a recording lost its sound, second by second.

The rules (src/sound_map.py), the worker's measurement on made-up audio
(archive_worker/sound_measure.py), and, on Postgres: the worker's endpoints, the
dashboard's row and pop-up, the "Sound cut" state, the no-sound card turning
green when the sound comes back, the shift summary line and the workbook.
No message is sent by any of it.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import os
import sys
import uuid
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))
sys.path.insert(0, str(BACKEND / "tests"))

import sound_map                                        # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "sound_measure", BACKEND / "archive_worker" / "sound_measure.py")
measure = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(measure)

N = sound_map.NO_SIGNAL


def track(*spans) -> bytes:
    """track(("s", 10), ("z", 5), ...): s = a second of sound at -40 dBFS, z = no signal."""
    out = bytearray()
    for kind, seconds in spans:
        out.extend(bytes([60 if kind == "s" else N]) * seconds)
    return bytes(out)


# ============================================================ the rules

def test_a_recording_that_kept_its_sound_has_nothing_to_show():
    s = sound_map.summarise(track(("s", 300)))
    assert s["worst"] == "none" and s["lost_seconds"] == 0 and s["runs"] == []
    assert sound_map.short_words(s) is None


def test_one_and_two_second_drops_are_normal_and_not_lost():
    s = sound_map.summarise(track(("s", 50), ("z", 1), ("s", 50), ("z", 2), ("s", 50)))
    assert s["worst"] == "drop" and s["drops"] == 2 and s["lost_seconds"] == 0
    assert sound_map.short_words(s) is None


def test_three_to_nine_seconds_is_a_short_drop():
    s = sound_map.summarise(track(("s", 50), ("z", 3), ("s", 50), ("z", 9), ("s", 50)))
    assert s["worst"] == "short" and s["short_drops"] == 2 and s["lost_seconds"] == 12
    assert s["first_lost_at"] == 50
    assert sound_map.short_words(s) == "0:12 short drops"


def test_ten_seconds_with_sound_after_is_a_cut():
    s = sound_map.summarise(track(("s", 86), ("z", 40), ("s", 100)))
    assert s["worst"] == "cut" and s["cuts"] == 1 and s["lost_seconds"] == 40
    assert s["first_lost_at"] == 86 and s["to_end_seconds"] == 0
    assert sound_map.short_words(s) == "0:40 cut"


def test_sound_that_never_came_back_is_lost_to_the_end():
    s = sound_map.summarise(track(("s", 86), ("z", 674)))
    assert s["worst"] == "to_end" and s["to_end_seconds"] == 674
    assert s["lost_seconds"] == 674 and s["cuts"] == 0
    assert sound_map.short_words(s) == "11:14 lost to the end"


def test_silence_before_the_sound_began_is_the_start_rule_not_a_cut():
    s = sound_map.summarise(track(("z", 30), ("s", 200)))
    assert s["worst"] == "none" and s["lost_seconds"] == 0


def test_a_recording_with_no_sound_at_all_is_the_existing_rule():
    s = sound_map.summarise(track(("z", 200), ("s", 3)))
    assert s["worst"] == "no_sound"
    assert sound_map.summarise(b"")["worst"] == "unavailable"


def test_the_worst_run_names_the_recording():
    s = sound_map.summarise(track(("s", 20), ("z", 4), ("s", 20), ("z", 15), ("s", 20),
                                  ("z", 2), ("s", 5), ("z", 30)))
    assert s["worst"] == "to_end"
    assert [r["kind"] for r in s["runs"]] == ["short", "cut", "drop", "to_end"]
    assert s["lost_seconds"] == 4 + 15 + 30


def test_pieces_alone_show_only_whole_silent_pieces():
    pieces = [{"duration_seconds": 60, "rms_mean": 300.0},
              {"duration_seconds": 60, "rms_mean": 0.0},
              {"duration_seconds": 30.4, "rms_mean": 3.9},
              {"duration_seconds": 45, "rms_mean": 120.0}]
    t = sound_map.piece_track(pieces)
    assert len(t) == 60 + 60 + 30 + 45
    s = sound_map.summarise(t)
    # 11 Dec 2026: the piece of zeros is lost; the piece of hiss (3.9) is quiet.
    assert s["worst"] == "cut" and s["lost_seconds"] == 60
    assert sound_map.level_byte(32767) == 100 and sound_map.level_byte(4.0) < 100
    assert sound_map.level_byte(None) == N
    assert sound_map.level_byte(0.0) == N and sound_map.level_byte(0.04) == N
    assert sound_map.level_byte(0.6) != N and sound_map.faint(sound_map.level_byte(3.9))


def hiss_track(*spans) -> bytes:
    """As track(), with h = a second of hiss at -94 dBFS (byte 6)."""
    out = bytearray()
    for kind, seconds in spans:
        out.extend(bytes([{"s": 60, "z": N, "h": 6}[kind]]) * seconds)
    return bytes(out)


def test_hiss_after_the_sound_began_is_a_quiet_room_not_a_cut():
    # The Karail GP-Female pattern of 10 Dec: talk, a long quiet pause, talk, quiet to the end.
    s = sound_map.summarise(hiss_track(("s", 60), ("h", 40), ("s", 60), ("h", 90)))
    assert s["worst"] == "none" and s["lost_seconds"] == 0 and s["runs"] == []
    # Zeros inside are still a cut, and zeros to the end are still lost to the end.
    s = sound_map.summarise(hiss_track(("s", 60), ("h", 40), ("z", 15), ("s", 60), ("z", 30)))
    assert [r["kind"] for r in s["runs"]] == ["cut", "to_end"] and s["lost_seconds"] == 45


def test_a_whole_recording_of_hiss_or_zeros_still_has_no_sound():
    assert sound_map.summarise(hiss_track(("h", 300)))["worst"] == "no_sound"
    assert sound_map.summarise(hiss_track(("h", 150), ("z", 140), ("s", 5)))["worst"] == "no_sound"
    assert sound_map.no_sound(hiss_track(("h", 290), ("s", 10)))
    assert not sound_map.no_sound(hiss_track(("h", 250), ("s", 50)))
    assert not sound_map.no_sound(b"")


def test_the_summary_line_is_one_line_naming_the_worst_pc():
    assert sound_map.summary_line([]) is None
    line = sound_map.summary_line([
        {"pc": "GP-Female", "doctor_id": "D1", "recordings": 3, "lost_seconds": 300},
        {"pc": "GP-Males", "doctor_id": "D2", "recordings": 2, "lost_seconds": 120}])
    assert line == "Sound cuts: 5 recordings, 7 min lost · most on GP-Female (3)"
    one = sound_map.summary_line([{"pc": None, "doctor_id": "D9", "recordings": 1,
                                   "lost_seconds": 20}])
    assert one == "Sound cuts: 1 recording, 1 min lost · D9"


def test_the_timeline_places_pieces_gaps_and_clock_times_on_the_audio():
    t0 = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)
    pieces = [{"seq_no": 1, "duration_seconds": 60, "rms_mean": 300.0,
               "captured_start_at": t0, "captured_end_at": t0 + timedelta(seconds=60)},
              {"seq_no": 3, "duration_seconds": 30, "rms_mean": 0.0,
               "captured_start_at": t0 + timedelta(seconds=200),
               "captured_end_at": t0 + timedelta(seconds=230)}]
    laid, audio_at = sound_map.timeline(pieces, waiting=[4])
    assert [(q["seq_no"], q["start"], q.get("missing", False)) for q in laid] == [
        (1, 0.0, False), (2, 60.0, True), (3, 60.0, False), (4, 90.0, True)]
    assert audio_at(t0 + timedelta(seconds=10)) == 10
    assert audio_at((t0 + timedelta(seconds=100)).isoformat()) == 60   # between pieces
    assert audio_at(t0 + timedelta(seconds=215)) == 75
    assert audio_at(t0 + timedelta(hours=1)) == 90                     # after the end
    assert audio_at("not a time") is None
    # When the audio began and ended: a log entry outside is "before" / "after".
    assert audio_at.began == t0 and audio_at.ended == t0 + timedelta(seconds=230)


@pytest.mark.asyncio
async def test_log_entries_before_and_after_the_audio_are_not_put_at_its_ends():
    t0 = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)
    pieces = [{"seq_no": 1, "duration_seconds": 60, "rms_mean": 300.0,
               "captured_start_at": t0, "captured_end_at": t0 + timedelta(seconds=60)}]
    _, audio_at = sound_map.timeline(pieces)

    class NoRows:
        async def fetch(self, *a, **k):
            return []

    def at(sec):
        return (t0 + timedelta(seconds=sec)).isoformat()

    manifest = {"events": [
        {"event": "microphone", "detail": "Jabra", "at": at(-20)},
        {"event": "microphone_switch", "detail": "now Intel", "at": at(30)},
        {"event": "doctor_mark", "detail": "Patient left", "at": at(-99), "audio_seconds": 12},
        {"event": "session_unconfirmed", "detail": "", "at": at(300)}]}
    events, _ = await sound_map._log(NoRows(), {"session_id": "S", "manifest": manifest,
                                                "cmed_code": None}, audio_at)
    assert [(e["what"], e["phase"]) for e in events] == [
        ("microphone", "before"), ("Stop pressed", "during"),
        ("microphone switch", "during"), ("not confirmed", "after")]


# ============================================================ the measurement

def _wav(path: Path, spans, rate=16000, channels=1, seed=1):
    rng = np.random.default_rng(seed)
    parts = []
    for kind, seconds in spans:
        n = int(rate * seconds)
        if kind == "z":
            parts.append(np.zeros(n))
        elif kind == "q":
            parts.append(rng.normal(0, 30, n))          # a quiet room, about -60 dBFS
        elif kind == "h":
            parts.append(rng.integers(-1, 2, n).astype(float))   # hiss, +/-1 step
        else:
            parts.append(rng.normal(0, 3000, n))        # speech-loud, about -21 dBFS
    x = np.clip(np.concatenate(parts), -32768, 32767).astype("<i2")
    if channels > 1:
        x = np.repeat(x[:, None], channels, axis=1).reshape(-1)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(x.tobytes())
    return path


def test_the_worker_measures_a_muted_stretch_and_a_quiet_room_apart(tmp_path):
    p = _wav(tmp_path / "a.wav", [("s", 20), ("q", 10), ("z", 12), ("s", 8)])
    t = measure.track_of([p])
    assert len(t) == 50
    assert all(b != N for b in t[:30])            # the quiet room is never "no signal"
    assert all(b == N for b in t[30:42])
    assert all(b != N for b in t[42:])
    assert 70 <= t[0] <= 85 and 30 <= t[25] <= 45  # -21 dBFS, about -60 dBFS
    s = sound_map.summarise(t)
    assert s["worst"] == "cut" and s["lost_seconds"] == 12 and s["first_lost_at"] == 30


def test_hiss_is_measured_as_a_level_and_only_zeros_as_no_signal(tmp_path):
    # 11 Dec 2026: what the Jabra's noise suppression makes of a silent room.
    p = _wav(tmp_path / "h.wav", [("s", 20), ("h", 15), ("z", 12), ("s", 8)], rate=44100)
    t = measure.track_of([p])
    assert len(t) == 55
    assert all(b != N and sound_map.faint(b) for b in t[21:35])
    assert all(b == N for b in t[35:47])
    s = sound_map.summarise(t)
    assert s["worst"] == "cut" and s["lost_seconds"] == 12 and s["first_lost_at"] == 35
    assert measure.METHOD == sound_map.METHOD == 2


def test_pieces_are_measured_as_one_recording(tmp_path):
    a = _wav(tmp_path / "1.wav", [("s", 30), ("z", 5)], rate=44100, channels=2)
    b = _wav(tmp_path / "2.wav", [("z", 25), ("s", 30)], rate=44100, channels=2, seed=2)
    t = measure.track_of([a, b])
    assert len(t) == 90
    s = sound_map.summarise(t)
    assert s["worst"] == "cut" and s["lost_seconds"] == 30 and s["first_lost_at"] == 30


def test_a_last_part_second_counts_only_from_half_a_second(tmp_path):
    assert len(measure.track_of([_wav(tmp_path / "x.wav", [("s", 3.6)])])) == 4
    assert len(measure.track_of([_wav(tmp_path / "y.wav", [("s", 3.3)])])) == 3
    assert measure.track_of([]) == b""


# ============================================================ the worker's pass

def test_the_worker_prefers_the_archive_file_and_posts_only_the_track(tmp_path, monkeypatch):
    # The archive worker, under its own name: src/ has a worker.py too.
    sys.path.insert(0, str(BACKEND / "archive_worker"))
    spec = importlib.util.spec_from_file_location("archive_worker_main",
                                                  BACKEND / "archive_worker" / "worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    root = tmp_path / "archive"
    (root / "H" / "D").mkdir(parents=True)
    _wav(root / "H" / "D" / "rec.wav", [("s", 10), ("z", 15), ("s", 5)])
    monkeypatch.setenv("AIMS_ARCHIVE_ROOT", str(root))
    monkeypatch.setenv("AIMS_BACKEND_URL", "http://api:8000")
    monkeypatch.setenv("AIMS_WORKER_KEY", "k")
    w = worker.ArchiveWorker.__new__(worker.ArchiveWorker)
    w.settings = worker.Settings()
    body = w.map_one({"session_id": "S1", "archive_relpath": "H/D/rec.wav", "parts_count": 1,
                      "segments": [{"seq_no": 1, "download_url": None}]})
    assert body["source"] == "archive" and set(body) == {"session_id", "source", "track_b64"}
    t = base64.b64decode(body["track_b64"])
    assert sound_map.summarise(t)["lost_seconds"] == 15
    # Neither the file nor the pieces: it says so, once, instead of retrying for ever.
    gone = w.map_one({"session_id": "S2", "archive_relpath": "H/D/none.wav",
                      "segments": [{"seq_no": 1, "download_url": None}]})
    assert gone["track_b64"] is None and "no longer in the bucket" in gone["unavailable"]
    # A path outside the archive is refused, and the pieces are tried instead.
    out = w.map_one({"session_id": "S3", "archive_relpath": "../../etc/passwd",
                     "segments": []})
    assert out["track_b64"] is None


def _archive_worker(tmp_path, monkeypatch, key=None):
    sys.path.insert(0, str(BACKEND / "archive_worker"))
    spec = importlib.util.spec_from_file_location("archive_worker_main",
                                                  BACKEND / "archive_worker" / "worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    monkeypatch.setenv("AIMS_ARCHIVE_ROOT", str(tmp_path / "archive"))
    monkeypatch.setenv("AIMS_BACKEND_URL", "http://api:8000")
    monkeypatch.setenv("AIMS_WORKER_KEY", "k")
    if key:
        monkeypatch.setenv("AIMS_COPY_KEY", base64.b64encode(key).decode())
    w = worker.ArchiveWorker.__new__(worker.ArchiveWorker)
    w.settings = worker.Settings()
    return worker, w


def test_with_the_pieces_purged_the_worker_reads_the_cloud_copy(tmp_path, monkeypatch):
    """1 Dec: the pieces go once the copy is proven, and the WAV leaves the disk a
    week later - the map is made from the encrypted copy, checked as a download is."""
    key = os.urandom(32)
    worker, w = _archive_worker(tmp_path, monkeypatch, key)
    cloudcopy = worker.cloudcopy
    wav = _wav(tmp_path / "visit.wav", [("s", 10), ("z", 12), ("s", 8)])
    bound = cloudcopy.binding("S9", "audio", stem="visit")
    sealed = cloudcopy.encrypt_file(wav, tmp_path / "visit.wav.enc", key, bound)
    blob = sealed.path.read_bytes()

    class Answer:
        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield blob

    monkeypatch.setattr(w, "session", SimpleNamespace(get=lambda *a, **k: Answer()),
                        raising=False)
    session = {"session_id": "S9", "archive_relpath": None,
               "segments": [{"seq_no": 1, "download_url": None}],
               "copies": [{"url": "https://copies/x", "expect": bound,
                           "plain_sha256": sealed.plain_sha256}]}
    body = w.map_one(session)
    assert body["source"] == "archive"
    s = sound_map.summarise(base64.b64decode(body["track_b64"]))
    assert s["worst"] == "cut" and s["lost_seconds"] == 12
    assert not list((tmp_path / "archive" / ".copywork").glob("*"))   # nothing left behind
    # A copy bound to another recording is refused, and the map says so.
    other = dict(session, copies=[{"url": "https://copies/x",
                                   "expect": cloudcopy.binding("S8", "audio", stem="visit"),
                                   "plain_sha256": sealed.plain_sha256}])
    refused = w.map_one(other)
    assert refused["track_b64"] is None
    assert sound_map.COPY_TRIED in refused["unavailable"]
    # Without the copy key there is nothing to read with.
    _, keyless = _archive_worker(tmp_path, monkeypatch)
    monkeypatch.delenv("AIMS_COPY_KEY", raising=False)
    keyless.settings = worker.Settings()
    assert keyless.map_from_copies("S9", session["copies"]) is None


# ============================================================ on Postgres

try:
    from test_db_integration import _server, _unserve, a_session, dbs, enrolled_device, pg  # noqa: E402,F401
    HAVE_POSTGRES = True
except pytest.skip.Exception:
    HAVE_POSTGRES = False

needs_pg = pytest.mark.skipif(not HAVE_POSTGRES, reason="pgserver is not installed")


async def _pieces(conn, sid, rms_list, seconds=30.0, start=None):
    digest = hashlib.sha256(sid.encode()).digest()
    start = start or datetime.now(timezone.utc) - timedelta(minutes=30)
    for n, rms in enumerate(rms_list, start=1):
        await conn.execute("""
            INSERT INTO chain_entries (session_id, entry_no, entry_type, payload,
                                       payload_sha256, prev_hash, entry_hash,
                                       device_signature, occurred_at)
            VALUES ($1, $2, 'segment', '{}', $3, $3, $3, $3, now())
        """, sid, n, digest)
        at = start + timedelta(seconds=seconds * (n - 1))
        await conn.execute("""
            INSERT INTO segments (session_id, seq_no, entry_no, object_key, sha256, bytes,
                                  duration_seconds, state, rms_mean, captured_start_at,
                                  captured_end_at)
            VALUES ($1, $2, $2, $3, $4, 100, $5, 'committed', $6, $7, $8)
        """, sid, n, f"audio/{sid}/seg_{n:05d}.wav", digest, seconds, rms, at,
            at + timedelta(seconds=seconds))


@needs_pg
@pytest.mark.asyncio
async def test_the_worker_endpoints_list_closed_recordings_once_and_store_the_track(dbs):
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=20))
    still = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=5))
    links = []
    _server(dbs)
    api = sound_map.api_v2
    api.ctx.minio = SimpleNamespace(
        get_presigned_download_url=lambda key, exp: links.append(key) or f"https://r2/{key}")
    try:
        async with dbs.rec.acquire() as conn:
            await _pieces(conn, sid, [300.0, 0.0, 200.0])
            await _pieces(conn, still, [300.0])
            await conn.execute("UPDATE sessions SET closed_at = now() - interval '5 minutes', "
                               "status = 'closed' WHERE session_id = $1", sid)
        listed = (await sound_map.pending(limit=50))["sessions"]
        mine = [s for s in listed if s["session_id"] == sid]
        assert mine and not [s for s in listed if s["session_id"] == still]   # still open
        assert [p["seq_no"] for p in mine[0]["segments"]] == [1, 2, 3]
        assert all(p["download_url"].startswith("https://r2/") for p in mine[0]["segments"])

        t = track(("s", 30), ("z", 30), ("s", 30))
        out = await sound_map.store(sound_map.TrackIn(
            session_id=sid, source="pieces", method=sound_map.METHOD,
            track_b64=base64.b64encode(t).decode()))
        assert out == {"status": "stored", "worst": "cut", "lost_seconds": 30}
        assert not [s for s in (await sound_map.pending(limit=50))["sessions"]
                    if s["session_id"] == sid]
        # Unreadable audio is stored as such. Made before the cloud copy could be
        # read, it is asked for once more; once the copy was tried too, not again.
        other = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=20))
        async with dbs.rec.acquire() as conn:
            await _pieces(conn, other, [300.0])
            await conn.execute("UPDATE sessions SET closed_at = now() - interval '5 minutes' "
                               "WHERE session_id = $1", other)
        out = await sound_map.store(sound_map.TrackIn(session_id=other, unavailable="gone"))
        assert out["worst"] == "unavailable"

        async def asked():
            return {x["session_id"] for x in (await sound_map.pending(limit=50))["sessions"]}

        assert other in await asked()
        await sound_map.store(sound_map.TrackIn(
            session_id=other, unavailable="... and " + sound_map.COPY_TRIED))
        assert other not in await asked()
        with pytest.raises(Exception):
            await sound_map.store(sound_map.TrackIn(session_id="NOPE"))
    finally:
        _unserve()


@needs_pg
@pytest.mark.asyncio
async def test_maps_made_under_the_old_line_are_measured_again_after_new_ones(dbs):
    """11 Dec 2026 (059): a method-1 map with a no-signal second is asked for again,
    after recordings with no map; one whose audio is gone keeps its track."""
    device = await enrolled_device(dbs.repo)
    old_ff, old_clean, new_ff, fresh = [
        await a_session(dbs.repo, device, opened_ago=timedelta(minutes=40 - i))
        for i in range(4)]
    _server(dbs)
    sound_map.api_v2.ctx.minio = SimpleNamespace(
        get_presigned_download_url=lambda key, exp: f"https://r2/{key}")
    try:
        async with dbs.rec.acquire() as conn:
            for sid in (old_ff, old_clean, new_ff, fresh):
                await _pieces(conn, sid, [300.0, 0.6])
                await conn.execute("UPDATE sessions SET closed_at = now() - interval '5 minutes' "
                                   "WHERE session_id = $1", sid)
            await sound_map.save(conn, old_ff, track(("s", 30), ("z", 30)), "pieces", method=1)
            await sound_map.save(conn, old_clean, track(("s", 60)), "pieces", method=1)
            await sound_map.save(conn, new_ff, track(("s", 30), ("z", 30)), "pieces")

        async def asked():
            return [x["session_id"] for x in (await sound_map.pending(limit=50))["sessions"]
                    if x["session_id"] in (old_ff, old_clean, new_ff, fresh)]

        assert await asked() == [fresh, old_ff]            # no map first, then the old line
        # Measured again: the hiss is a quiet room now, and it is not asked for again.
        out = await sound_map.store(sound_map.TrackIn(
            session_id=old_ff, source="pieces", method=2,
            track_b64=base64.b64encode(hiss_track(("s", 30), ("h", 30))).decode()))
        assert out == {"status": "stored", "worst": "none", "lost_seconds": 0}
        assert old_ff not in await asked()
        # An old map whose audio cannot be read again keeps its track, once.
        async with dbs.rec.acquire() as conn:
            await sound_map.save(conn, old_clean, track(("s", 30), ("z", 30)), "pieces", method=1)
        out = await sound_map.store(sound_map.TrackIn(
            session_id=old_clean, unavailable="... and " + sound_map.COPY_TRIED))
        assert out == {"status": "kept", "worst": "to_end", "lost_seconds": 30}
        async with dbs.rec.acquire() as conn:
            kept = await conn.fetchrow("SELECT track, method, unavailable FROM sound_maps "
                                       "WHERE session_id = $1", old_clean)
        assert bytes(kept["track"]) == track(("s", 30), ("z", 30)) and kept["method"] == 1
        assert kept["unavailable"].startswith(sound_map.NOT_REMEASURED)
        assert old_clean not in await asked()
        # A worker from before 11 Dec says no method: its map is measured again later.
        await sound_map.store(sound_map.TrackIn(
            session_id=fresh, source="pieces",
            track_b64=base64.b64encode(track(("s", 30), ("z", 30))).decode()))
        assert await asked() == [fresh]
    finally:
        _unserve()


@needs_pg
@pytest.mark.asyncio
async def test_a_no_sound_alert_for_a_quiet_pause_is_not_sent(dbs):
    """11 Dec 2026: hiss after the sound began is a pause; zeros, or hiss from the
    start, are still told."""
    import collectors
    device = await enrolled_device(dbs.repo)
    start = datetime.now(timezone.utc) - timedelta(minutes=30)
    pause, mute, dead, early = [
        await a_session(dbs.repo, device, opened_ago=timedelta(minutes=31)) for _ in range(4)]
    text = "2 consecutive segments of digital silence (mean RMS {:.1f}): the microphone gives no signal"
    async with dbs.rec.acquire() as conn:
        await _pieces(conn, pause, [300.0, 0.7, 0.6], start=start)
        await _pieces(conn, mute, [300.0, 0.0, 0.0], start=start)
        await _pieces(conn, dead, [0.6, 0.5], start=start)
        await _pieces(conn, early, [300.0], start=start)   # the silent pieces not here yet
        at = start + timedelta(seconds=90)
        assert await collectors.quiet_pause(conn, pause, {"detail": text.format(0.6)}, at)
        assert not await collectors.quiet_pause(conn, mute, {"detail": text.format(0.0)}, at)
        assert not await collectors.quiet_pause(conn, dead, {"detail": text.format(0.5)},
                                                start + timedelta(seconds=60))
        # From the alert's words alone: 0.6 is hiss; "0.0" may be zeros and is sent.
        assert await collectors.quiet_pause(conn, early, {"detail": text.format(0.6)}, at)
        assert not await collectors.quiet_pause(conn, early, {"detail": text.format(0.0)}, at)
        assert not await collectors.quiet_pause(conn, None, {}, at)
        # A recording whose hiss pieces came after sound is no "Sound cut" either.
        import dashboard
        for sid in (pause, mute):
            await conn.execute("UPDATE sessions SET patient_id = 'PZQ1' WHERE session_id = $1", sid)
    _server(dbs)
    try:
        only = await dashboard.recordings(patient_id="PZQ1", state="sound_cut", scope=None)
        assert {r["session_id"] for r in only["recordings"]} == {mute}
    finally:
        _unserve()


@needs_pg
@pytest.mark.asyncio
async def test_the_dashboard_shows_a_link_only_on_a_recording_that_lost_its_sound(dbs):
    import dashboard
    device = await enrolled_device(dbs.repo)
    cut = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=20))
    fine = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=19))
    rough = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=18))
    patient = f"P{uuid.uuid4().hex[:7]}"
    _server(dbs)
    try:
        async with dbs.rec.acquire() as conn:
            for sid in (cut, fine, rough):
                await conn.execute("UPDATE sessions SET patient_id = $2 WHERE session_id = $1",
                                   sid, patient)
            await _pieces(conn, cut, [300.0, 0.0, 200.0])
            await _pieces(conn, fine, [300.0, 250.0])
            await _pieces(conn, rough, [300.0, 0.0])          # not measured yet
            await conn.execute("""
                INSERT INTO chain_entries (session_id, entry_no, entry_type, payload,
                                           payload_sha256, prev_hash, entry_hash,
                                           device_signature, occurred_at)
                VALUES ($1::varchar, 50, 'pause', '{"reason": "doctor"}', $2, $2, $2, $2,
                        (SELECT captured_end_at FROM segments WHERE session_id = $1::varchar
                          AND seq_no = 1) + interval '1 second')
            """, cut, hashlib.sha256(b"p").digest())
            await sound_map.save(conn, cut, track(("s", 30), ("z", 30), ("s", 30)), "pieces")
            await sound_map.save(conn, fine, track(("s", 60)), "pieces")
        listed = await dashboard.recordings(patient_id=patient, scope=None)
        rows = {r["session_id"]: r for r in listed["recordings"]}
        assert rows[fine]["sound"] is None
        assert rows[cut]["sound"]["words"] == "0:30 cut" and rows[cut]["sound"]["measured"]
        assert rows[rough]["sound"] == {"worst": "cut", "lost_seconds": 30, "first_lost_at": None,
                                        "words": "about 0:30 cut", "measured": False}
        # 1 Dec 2026: no sound at all shows too, in red - measured, or from the
        # pieces when every one is below the recorder's line (a hum of 0.4 too).
        mute = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=17))
        hum = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=16))
        async with dbs.rec.acquire() as conn:
            for sid in (mute, hum):
                await conn.execute("UPDATE sessions SET patient_id = $2 WHERE session_id = $1",
                                   sid, patient)
            await _pieces(conn, mute, [0.0, 0.0])
            await _pieces(conn, hum, [0.4, 0.0])
            await sound_map.save(conn, mute, track(("z", 60)), "pieces")
        listed = await dashboard.recordings(patient_id=patient, scope=None)
        rows = {r["session_id"]: r for r in listed["recordings"]}
        assert rows[mute]["sound"]["words"] == "no sound at all" and rows[mute]["sound"]["measured"]
        assert rows[hum]["sound"] == {"worst": "no_sound", "lost_seconds": 0, "first_lost_at": None,
                                      "words": "no sound at all", "measured": False}
        silent = await dashboard.recordings(patient_id=patient, state="no_sound", scope=None)
        assert {r["session_id"] for r in silent["recordings"]} == {mute, hum}
        # 1 Dec 2026: a data collector sees no length, no place in the audio and
        # no sound map - only that the recording exists and what to fix.
        import portal
        from starlette.requests import Request as StarletteRequest
        collector = SimpleNamespace(role="collector", email="dc@example.test", place_id=None)
        real_person_for = portal.person_for

        async def as_collector(request):
            return collector

        portal.person_for = as_collector
        try:
            asked = StarletteRequest({"type": "http", "method": "GET", "headers": [],
                                      "query_string": b""})
            seen = await dashboard.recordings(patient_id=patient, request=asked, scope=None)
            for r in seen["recordings"]:
                assert r["minutes"] is None and r["sound"] is None
                assert r["paused_minutes"] is None
                assert all(p.get("minutes") is None for p in r["pause_list"])
                assert all(e["audio_seconds"] is None for e in r["doctor_log"])
            # 9 Dec 2026 (the owner): a collector sees the sound graph; playing and
            # downloading stay refused (downloads.may_download).
            seen_map = await sound_map.sound_map(cut, request=asked, scope=None)
            assert seen_map["session_id"] == cut and len(seen_map["levels"]) == 90
        finally:
            portal.person_for = real_person_for
        only = await dashboard.recordings(patient_id=patient, state="sound_cut", scope=None)
        assert {r["session_id"] for r in only["recordings"]} == {cut, rough}
        facets = await dashboard.recording_facets(scope=None)
        assert facets["counts"]["sound_cut"] >= 2

        m = await sound_map.sound_map(cut, request=None, scope=None)
        assert m["source"] == "pieces" and len(m["levels"]) == 90
        assert m["levels"][40] is None and m["levels"][0] == -40
        assert m["summary"]["worst"] == "cut" and m["words"] == "sound cut"
        # The pause, one second into piece 2, is at 0:31 of the audio, in the log too.
        assert m["pauses"] and m["pauses"][0]["audio_seconds"] == 31
        assert [e["what"] for e in m["events"]] == ["doctor paused"]
        assert [(p["seq_no"], p["start"], p["silent"]) for p in m["pieces"]] == [
            (1, 0.0, False), (2, 30.0, True), (3, 60.0, False)]
        # The recorder's log, when the recording closes: on the audio's clock.
        async with dbs.rec.acquire() as conn:
            first = await conn.fetchval("SELECT captured_start_at FROM segments "
                                        "WHERE session_id = $1 AND seq_no = 1", cut)
            await conn.execute("""
                UPDATE sessions SET manifest = jsonb_build_object('events', jsonb_build_array(
                    jsonb_build_object('event', 'microphone_switch', 'detail', 'now Intel',
                                       'at', to_char(($2::timestamptz + interval '70 s')
                                                     AT TIME ZONE 'UTC',
                                                     'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
                    jsonb_build_object('event', 'doctor_mark', 'detail', 'Patient left',
                                       'audio_seconds', 45.5, 'at', 'whenever'),
                    jsonb_build_object('event', 'gate_armed', 'detail', 'server')))
                 WHERE session_id = $1
            """, cut, first)
        m = await sound_map.sound_map(cut, request=None, scope=None)
        assert [(e["what"], e["kind"]) for e in m["events"]] == [
            ("doctor paused", "doctor"), ("Stop pressed", "doctor"), ("microphone switch", "mic")]
        at = [e["at"] for e in m["events"]]
        assert at[0] == 31 and at[1] == 45.5 and abs(at[2] - 70) <= 1   # clock to the second
        coarse = await sound_map.sound_map(rough, request=None, scope=None)
        assert coarse["source"] == "pieces_rms" and coarse["summary"]["lost_seconds"] == 30
        # A collector of another hospital sees nothing of it.
        with pytest.raises(Exception):
            await sound_map.sound_map(cut, request=None, scope=["ELSEWHERE"])
    finally:
        _unserve()


@needs_pg
@pytest.mark.asyncio
async def test_the_no_sound_card_turns_green_when_the_sound_comes_back(dbs):
    import watchers
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=10))
    start = datetime.now(timezone.utc) - timedelta(minutes=10)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE devices SET last_seen_at = now() WHERE device_id = $1",
                           device["device_id"])
        await _pieces(conn, sid, [300.0, 0.0, 0.0], start=start)
        alert_at = start + timedelta(seconds=90)
        alert = await conn.fetchval("""
            INSERT INTO integrity_alerts (raised_at, session_id, device_id, alert_type, severity)
            VALUES ($1, $2, $3, 'silent_session', 'warning') RETURNING id
        """, alert_at, sid, device["device_id"])
        first = {"event_key": f"alert:{alert}", "session_id": sid,
                 "device_id": device["device_id"], "created_at": alert_at,
                 "happened_at": alert_at}
        now = datetime.now(timezone.utc)
        state, how = await watchers._still_wrong(conn, "recording", first, now)
        assert state == "still"
        # The doctor unmutes: the next piece has sound.
        digest = hashlib.sha256(b"y").digest()
        await conn.execute("""
            INSERT INTO chain_entries (session_id, entry_no, entry_type, payload, payload_sha256,
                                       prev_hash, entry_hash, device_signature, occurred_at)
            VALUES ($1, 4, 'segment', '{}', $2, $2, $2, $2, now())
        """, sid, digest)
        await conn.execute("""
            INSERT INTO segments (session_id, seq_no, entry_no, object_key, sha256, bytes,
                                  duration_seconds, state, rms_mean, captured_start_at,
                                  captured_end_at)
            VALUES ($1, 4, 4, 'k4', $2, 100, 30, 'committed', 220.0, $3::timestamptz,
                    $3::timestamptz + interval '30 s')
        """, sid, digest, start + timedelta(seconds=91))
        state, how = await watchers._still_wrong(conn, "recording", first, now)
        assert state == "fixed" and "sound came back" in how and "same recording" in how
        # Another kind of recording problem is not touched by it.
        other = await conn.fetchval("""
            INSERT INTO integrity_alerts (session_id, device_id, alert_type, severity)
            VALUES ($1, $2, 'disk_full', 'critical') RETURNING id
        """, sid, device["device_id"])
        state, _ = await watchers._still_wrong(conn, "recording", {**first,
                                               "event_key": f"alert:{other}"}, now)
        assert state == "still"


@needs_pg
@pytest.mark.asyncio
async def test_the_shift_summary_carries_one_sound_cut_line_and_no_message(dbs, monkeypatch):
    import collectors
    import watchers
    sent = []

    async def nothing(*a, **k):
        sent.append(k)
        return 1

    monkeypatch.setattr(collectors, "notify", nothing)
    hid = f"H{uuid.uuid4().hex[:8].upper()}"
    await dbs.repo.upsert_hospital(hid, "Clinic", "Asia/Dhaka")
    token = await dbs.repo.create_enrollment_token(hospital_id=hid, doctor_id="",
                                                   created_by="tests")
    enrolled = await dbs.repo.enroll_device(token=token, tpm_pubkey=os.urandom(32),
                                            machine_name="GP-Female", os_version="",
                                            app_version="3.9.13", protocol_version=2)
    device = await dbs.repo.device_by_token(enrolled["device_token"])
    now = datetime.now(timezone.utc)
    # Both recordings on one clinic day, whatever the hour the tests run: in the
    # first hour after midnight "40 and 50 minutes ago" were yesterday, and the
    # report asked for today found none (2 Dec 2026, 00:23).
    since_midnight = now.astimezone(collectors.zone())
    shift = 0 if since_midnight.hour >= 1 else since_midnight.hour * 60 + since_midnight.minute + 60
    day = (now - timedelta(minutes=shift + 45)).astimezone(collectors.zone()).date()
    async with dbs.rec.acquire() as conn:
        for minutes, t in ((50, track(("s", 60), ("z", 120))), (40, track(("s", 60), ("z", 20),
                                                                          ("s", 60)))):
            sid = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=shift + minutes))
            await conn.execute("UPDATE sessions SET hospital_id = $2 WHERE session_id = $1",
                               sid, hid)
            await _pieces(conn, sid, [300.0, 0.0])
            await sound_map.save(conn, sid, t, "archive")
        text = await watchers.hospital_report(conn, hid, day)
    assert "Sound cuts: 2 recordings, 2 min lost · GP-Female" in text
    assert "no sound at all: 0" in text
    assert sent == []


@needs_pg
@pytest.mark.asyncio
async def test_a_collectors_shift_summary_carries_no_recording_length(dbs, monkeypatch):
    """1 Dec 2026 (the owner): as on the dashboard, no minutes in their summary."""
    import collectors
    device = await enrolled_device(dbs.repo)
    sid = await a_session(dbs.repo, device, opened_ago=timedelta(minutes=30))
    sent = []

    async def keep(conn, **kw):
        sent.append(kw)
        return None

    async def place(conn, place_id):
        return {"name": "Dholpur"}

    async def hospitals(place_id, conn=None):
        return ["HOSP003"]

    monkeypatch.setattr(collectors, "_record", keep)
    monkeypatch.setattr(collectors, "_place", place)
    monkeypatch.setattr(collectors, "place_hospitals", hospitals)
    now = datetime.now(timezone.utc)
    async with dbs.rec.acquire() as conn:
        await conn.execute("UPDATE sessions SET closed_at = now(), total_duration_seconds = 389, "
                           "close_reason = 'consultation_finished' WHERE session_id = $1", sid)
        await collectors.send_shift_summary(conn, {
            "id": 7, "place_id": 1, "email": "dc@example.test", "shift": "morning",
            "started_at": now - timedelta(hours=1), "ended_at": now + timedelta(minutes=1)})
    (note,) = sent
    rows = [line for line in note["body"].splitlines() if "doctor DR0042" in line]
    assert rows and all("min" not in line for line in rows)
    assert any("finished" in line for line in rows)
