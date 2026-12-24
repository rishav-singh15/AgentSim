"""Integer PCM fixtures that carry their own provenance, and the wire frames around them.

Each reply item owns an amplitude band and climbs a short ramp inside it. After the
bridge batches and resamples the audio, the band says which item a sample came from
and the ramp says roughly where in that item it was. That gives a check that does
not depend on any bookkeeping about the bridge's buffer.

Participants use mirrored negative bands, so an echo would be visible too.
"""

from __future__ import annotations

import struct
from functools import lru_cache
from typing import Any

BAND_BASE = 1500
BAND_STEP = 2000
RAMP_LEN = 240  # samples; one 10 ms period at 24 kHz
RAMP_GAIN = 2
RAMP_TOP = (RAMP_LEN - 1) * RAMP_GAIN
MAX_BANDS = 15

HUMAN_OFFSET = 100
SILENCE = -2
UNKNOWN = -1

RECIPE = "agentsim-ramp-v1"


@lru_cache(maxsize=64)
def _tile(band: int, sign: int, repeats: int) -> bytes:
    if not 0 <= band < MAX_BANDS:
        raise ValueError(f"band {band} is out of range")
    base = BAND_BASE + BAND_STEP * band
    one = struct.pack(f"<{RAMP_LEN}h", *(sign * (base + RAMP_GAIN * i) for i in range(RAMP_LEN)))
    return one * repeats


def item_pcm(band: int, start: int, count: int) -> bytes:
    """``count`` signed 16-bit little-endian samples of a reply, starting at sample ``start``."""
    return _slice(band, 1, start, count)


def human_pcm(band: int, start: int, count: int) -> bytes:
    return _slice(band, -1, start, count)


def _slice(band: int, sign: int, start: int, count: int) -> bytes:
    offset = start % RAMP_LEN
    need = (offset + count + RAMP_LEN - 1) // RAMP_LEN
    repeats = 16
    while repeats < need:
        repeats *= 2
    return _tile(band, sign, repeats)[offset * 2 : (offset + count) * 2]


def classify(value: int) -> tuple[int, int]:
    """(band code, ramp position) of one sample."""
    if value == 0:
        return SILENCE, 0
    magnitude = abs(value)
    if magnitude < BAND_BASE - 1:
        return UNKNOWN, 0
    band, rest = divmod(max(0, magnitude - BAND_BASE), BAND_STEP)
    if rest > RAMP_TOP or band >= MAX_BANDS:
        return UNKNOWN, 0
    return (band if value > 0 else HUMAN_OFFSET + band), rest // RAMP_GAIN


def content_runs(raw: bytes) -> list[list[int]]:
    """Run-length provenance of a PCM block: ``[code, sample_count, ramp_position]``.

    Uses NumPy when the interpreter has it and the scalar rule above otherwise; the
    test suite holds the two to the same answer. A lone sample between two different
    replies is an interpolation of both, so it is reported as unknown even when its
    value happens to fall inside a third reply's band.
    """
    if len(raw) % 2:
        raise ValueError("odd PCM byte count")
    if not raw:
        return []
    try:
        import numpy as np
    except ImportError:
        return _mask_seams(_content_runs_scalar(raw))
    x: Any = np.frombuffer(raw, dtype="<i2").astype(np.int32)
    mag = np.abs(x)
    shifted = np.maximum(0, mag - BAND_BASE)
    band = shifted // BAND_STEP
    rest = shifted - band * BAND_STEP
    code = np.where(x > 0, band, HUMAN_OFFSET + band)
    code = np.where((mag < BAND_BASE - 1) | (rest > RAMP_TOP) | (band >= MAX_BANDS), UNKNOWN, code)
    code = np.where(x == 0, SILENCE, code)
    edges = np.flatnonzero(np.diff(code)) + 1
    starts = [0, *edges.tolist()]
    ends = [*edges.tolist(), len(x)]
    return _mask_seams(
        [[int(code[s]), e - s, int(rest[s]) // RAMP_GAIN if code[s] >= 0 else 0] for s, e in zip(starts, ends)]
    )


def _mask_seams(runs: list[list[int]]) -> list[list[int]]:
    for left, middle, right in zip(runs, runs[1:], runs[2:]):
        if middle[1] == 1 and left[0] != right[0] and UNKNOWN not in (left[0], right[0]):
            middle[0], middle[2] = UNKNOWN, 0
    return runs


def _content_runs_scalar(raw: bytes) -> list[list[int]]:
    runs: list[list[int]] = []
    for (value,) in struct.iter_unpack("<h", raw):
        code, position = classify(value)
        if runs and runs[-1][0] == code:
            runs[-1][1] += 1
        else:
            runs.append([code, 1, position])
    return runs


# -- wire frames -----------------------------------------------------------


def _speaker(speaker_id: str, name: str) -> bytes:
    sid = speaker_id.encode("utf-8")
    label = name.encode("utf-8")
    return len(sid).to_bytes(2, "little") + sid + len(label).to_bytes(2, "little") + label


def frame_01(speaker_id: str, name: str, pcm: bytes) -> bytes:
    """Documented 0x01 frame: 48 kHz mono, no format header."""
    return b"\x01" + _speaker(speaker_id, name) + pcm


def frame_04(speaker_id: str, name: str, pcm: bytes, hz: int, channels: int = 1) -> bytes:
    """Documented 0x04 frame: rate and channel count precede the speaker fields."""
    return b"\x04" + hz.to_bytes(4, "little") + bytes([channels]) + _speaker(speaker_id, name) + pcm


def legacy_chunk(name: str, pcm: bytes) -> str:
    """The older JSON form the bridge still accepts."""
    import base64
    import json

    return json.dumps({"type": "PCMChunk", "speakerName": name, "audioData": base64.b64encode(pcm).decode("ascii")})


def samples_for_us(us: int, hz: int) -> int:
    """Whole samples in a duration, rounded down."""
    return us * hz // 1_000_000


def us_for_samples(samples: int, hz: int) -> int:
    """Duration in microseconds, rounded up to the next whole microsecond."""
    return -(-samples * 1_000_000 // hz)
