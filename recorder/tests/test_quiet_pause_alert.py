"""
11 Dec 2026: the recorder's "no sound" alert (silent_session).

Behind the Jabra's noise suppression a silent room is hiss of +/-1 step, under
the old RMS 4 line; Karail GP-Female sent at least 225 "no sound" alerts for
pauses alone (sound-fault diagnosis, 10 Dec 2026). Once the recording has had
sound, only zeros count; hiss from the very start still does.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from core.session_controller import SegmentSink, SessionController


def _run(levels):
    emitted = []
    seq = iter(range(1, 100))
    spool = SimpleNamespace(
        session_id="S1", refused=False,
        seal_segment=lambda pcm, **kw: SimpleNamespace(seq_no=next(seq), duration_seconds=30.0,
                                                       is_final=False))
    sink = SegmentSink(spool=spool)
    me = SimpleNamespace(_emit=lambda event, data: emitted.append((event, data)), _loop=None)
    now = datetime.now(timezone.utc)
    for rms in levels:
        sealed = SimpleNamespace(pcm=b"", captured_start_at=now, captured_end_at=now,
                                 rms_mean=rms, is_final=False)
        SessionController._seal_into(me, sink, sealed)
    return [d.get("alert_type") or e for e, d in emitted if e != "segment_sealed"]


def test_a_quiet_pause_after_speech_is_not_reported():
    assert _run([300.0, 0.7, 0.6, 0.6, 250.0]) == []


def test_zeros_after_speech_are_reported_and_cleared():
    assert _run([300.0, 0.0, 0.0, 0.0, 250.0]) == ["silent_session", "sound_restored"]


def test_hiss_from_the_start_is_still_reported():
    assert _run([0.6, 0.5]) == ["silent_session"]
    assert _run([0.6, 0.0]) == ["silent_session"]


def test_zeros_then_hiss_means_the_microphone_is_back():
    assert _run([300.0, 0.0, 0.0, 0.6]) == ["silent_session", "sound_restored"]
