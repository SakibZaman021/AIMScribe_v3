"""
The sound map's measurement (1 Dec 2026): one byte a second from WAV audio.

    255      no signal: at least 90% of the second's 20 ms frames are digital
             zeros - a muted or blocked microphone delivers exactly 0
    0..100   the second's level, dBFS + 100

11 Dec 2026 (method 2, the owner's go-ahead on the sound-fault diagnosis of
10 Dec): "no signal" means zeros, not "below RMS 4". The Jabra's noise
suppression turns a silent room into hiss of +/-1 step (about -94 dBFS), under
the old line; Karail GP-Female had 784 of 967 recordings marked "Sound cut"
for nothing but quiet (30 recordings checked sample by sample: not one zero
in 97 flagged stretches). That hiss is now measured as the level it is; the
rules (backend/src/sound_map.py) call a whole recording of it "no sound".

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
# A frame is digital silence below this RMS (16-bit): exact zeros, allowing two
# stray +/-1 samples in a 20 ms frame. A quiet room's hiss is 0.3-1.
ZERO_RMS = 0.05
METHOD = 2               # sound_maps.method (059): 1 = the RMS 4 line, 2 = zeros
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
        if (s < ZERO_RMS).mean() >= SILENT_SHARE:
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
