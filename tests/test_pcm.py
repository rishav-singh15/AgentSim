"""V2: frame layouts, sample counts and audio that identifies itself."""

from __future__ import annotations

import base64
import json
import struct

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentsim.world import pcm


def decode_by_table(frame: bytes) -> tuple[int, str, str, int, bytes]:
    """The published frame table, read independently of the builder."""
    head = 1 if frame[0] == 1 else 6
    hz = 48000 if frame[0] == 1 else struct.unpack_from("<I", frame, 1)[0]
    (id_len,) = struct.unpack_from("<H", frame, head)
    sid = frame[head + 2 : head + 2 + id_len].decode()
    (name_len,) = struct.unpack_from("<H", frame, head + 2 + id_len)
    start = head + 4 + id_len
    return frame[0], sid, frame[start : start + name_len].decode(), hz, frame[start + name_len :]


def test_documented_frame_layouts_with_non_ascii_names() -> None:
    audio = pcm.human_pcm(1, 0, 7)
    assert decode_by_table(pcm.frame_01("p-102", "Žofie Dvořák", audio)) == (1, "p-102", "Žofie Dvořák", 48000, audio)
    frame = pcm.frame_04("p-102", "Žofie Dvořák", audio, 32000)
    assert decode_by_table(frame) == (4, "p-102", "Žofie Dvořák", 32000, audio)
    assert frame[5] == 1, "one channel"
    body = json.loads(pcm.legacy_chunk("Žofie", audio))
    assert body["type"] == "PCMChunk" and base64.b64decode(body["audioData"]) == audio


@given(st.integers(0, 14), st.integers(0, 5000), st.integers(1, 3000))
def test_audio_names_its_item_and_position(band: int, start: int, count: int) -> None:
    raw = pcm.item_pcm(band, start, count)
    assert len(raw) == 2 * count
    assert pcm.content_runs(raw) == [[band, count, start % pcm.RAMP_LEN]]
    assert pcm.content_runs(pcm.human_pcm(band, start, count)) == [
        [pcm.HUMAN_OFFSET + band, count, start % pcm.RAMP_LEN]
    ]


@given(
    st.lists(
        st.tuples(st.sampled_from(["item", "human", "zero", "noise"]), st.integers(0, 14), st.integers(1, 40)),
        max_size=6,
    )
)
def test_the_two_decoders_agree(parts: list[tuple[str, int, int]]) -> None:
    raw = b""
    for kind, band, count in parts:
        if kind == "item":
            raw += pcm.item_pcm(band, band * 7, count)
        elif kind == "human":
            raw += pcm.human_pcm(band, band * 3, count)
        else:
            raw += struct.pack(f"<{count}h", *([0 if kind == "zero" else 977] * count))
    assert pcm.content_runs(raw) == pcm._mask_seams(pcm._content_runs_scalar(raw))


def upsample(x: np.ndarray, factor: int) -> np.ndarray:
    """The bridge's NumPy path: linear interpolation, then truncation."""
    n = len(x)
    out = np.interp(
        np.linspace(0, 1, n * factor, endpoint=False), np.linspace(0, 1, n, endpoint=False), x.astype(np.float32)
    )
    return np.clip(out, -32768, 32767).astype("<i2")


@pytest.mark.parametrize(("left", "right"), [(0, 1), (0, 2), (4, 0), (1, 9)])
def test_a_seam_between_two_replies_is_never_a_third_reply(left: int, right: int) -> None:
    mixed = np.frombuffer(pcm.item_pcm(left, 0, 100) + pcm.item_pcm(right, 0, 50), "<i2")
    runs = pcm.content_runs(upsample(mixed, 2).tobytes())
    labels = [r[0] for r in runs if r[0] != pcm.UNKNOWN]
    assert labels == [left, right]
    assert sum(r[1] for r in runs) == 300
    assert sum(r[1] for r in runs if r[0] == pcm.UNKNOWN) <= 1


@pytest.mark.parametrize("n", [1, 5759, 5760, 5761, 11520])
def test_nominal_upsampling_keeps_exact_counts(n: int) -> None:
    out = upsample(np.frombuffer(pcm.item_pcm(0, 0, n), "<i2"), 2)
    assert len(out) == 2 * n
    assert pcm.content_runs(out.tobytes()) == [[0, 2 * n, 0]]


def test_sample_arithmetic() -> None:
    assert pcm.samples_for_us(240_000, 24_000) == 5_760
    assert pcm.us_for_samples(5_760, 24_000) == 240_000
    assert pcm.us_for_samples(1, 48_000) == 21, "rounded up to a whole microsecond"
    assert pcm.content_runs(b"") == []
    with pytest.raises(ValueError, match="odd"):
        pcm.content_runs(b"\x00")
