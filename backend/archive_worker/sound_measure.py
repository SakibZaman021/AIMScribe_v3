"""
The sound map's measurement (1 Dec 2026): one byte a second from WAV audio.

    255      no signal: at least 90% of the second's 20 ms frames are below
             RMS 4 (16-bit), the recorder's own digital-silence line - a
             muted or blocked microphone delivers zeros; a live room never
             falls that low
    0..100   the second's level, dBFS + 100

The rules that turn a track into "sound cut" or "lost to the end" live on the
server (backend/src/sound_map.py); this only measures. Nothing is written to
disk and no audio leaves this machine: only the track is posted.
"""
from __future__ import annotations

import wave
from pathlib import Path
from typing import Iterable, List

import numpy as np

NO_SIGNAL = 255
DIGITAL_RMS = 4.0
FRAME_SECONDS = 0.02
FRAMES_PER_SECOND = 50
SILENT_SHARE = 0.9
FULL_SCALE = 32768.0


def frame_rms(path: Path) -> np.ndarray:
    """RMS of each 20 ms frame of one WAV, on the 16-bit scale, first channel."""
    with wave.open(str(path), "rb") as w:
        width, channels, rate = w.getsampwidth(), w.getnchannels(), w.getframerate()
        raw = w.readframes(w.getnframes())
    if width == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    elif width == 4:
        x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 65536.0
    elif width == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
    else:
        raise ValueError(f"{path.name}: {width * 8}-bit audio is not read here")
    if channels > 1:
        x = x[: len(x) // channels * channels].reshape(-1, channels)[:, 0]
    n = int(rate * FRAME_SECONDS)
    count = len(x) // n if n else 0
    if count == 0:
        return np.zeros(0, dtype=np.float32)
    frames = x[: count * n].reshape(count, n)
    return np.sqrt((frames ** 2).mean(axis=1))


def track_from_frames(rms: np.ndarray) -> bytes:
    """One byte a second. A last part-second of at least half a second counts."""
    whole = len(rms) // FRAMES_PER_SECOND
    rest = len(rms) - whole * FRAMES_PER_SECOND
    seconds: List[np.ndarray] = [rms[i * FRAMES_PER_SECOND:(i + 1) * FRAMES_PER_SECOND]
                                 for i in range(whole)]
    if rest >= FRAMES_PER_SECOND // 2:
        seconds.append(rms[whole * FRAMES_PER_SECOND:])
    out = bytearray()
    for s in seconds:
        if (s < DIGITAL_RMS).mean() >= SILENT_SHARE:
            out.append(NO_SIGNAL)
            continue
        power = float((s.astype(np.float64) ** 2).mean())
        db = 10.0 * np.log10(max(power, 1e-6) / FULL_SCALE ** 2)
        out.append(int(max(0, min(100, round(db + 100)))))
    return bytes(out)


def track_of(paths: Iterable[Path]) -> bytes:
    """The track of several WAVs played one after another (a recording's pieces)."""
    parts = [frame_rms(Path(p)) for p in paths]
    if not parts:
        return b""
    return track_from_frames(np.concatenate(parts))
