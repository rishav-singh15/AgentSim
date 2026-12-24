"""V3: playback is what the rules say, by three implementations that share no code."""

from __future__ import annotations

import heapq
from collections.abc import Callable
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from agentsim.world.platform import Platform
from tests.support.reference import reference_queue

CFG = {"start_buffer_us": 0, "clear_us": 0, "commit_us": 0, "on_disconnect": "retain"}


class World:
    """Just enough of a run to host the platform model."""

    def __init__(self) -> None:
        self.t = 0
        self.heap: list[tuple[int, int, Callable[[], None]]] = []
        self.records: list[tuple[int, str, dict[str, Any]]] = []
        self.replies: list[tuple[int, str]] = []
        self.anchors: dict[str, int] = {}

    def now_us(self) -> int:
        return self.t

    def record(self, kind: str, origin: str, payload: dict[str, Any], **_: Any) -> int:
        self.records.append((self.t, kind, payload))
        return len(self.records)

    def internal(self, key: str, t_us: int, run: Callable[[], None]) -> None:
        heapq.heappush(self.heap, (t_us, len(self.heap) + len(self.records) * 1000, run))

    def observe(self, anchor: str) -> None:
        self.anchors.setdefault(anchor, self.t)

    def platform_text(self, body: dict[str, Any], label: str) -> None:
        self.replies.append((self.t, body["command"]))

    def advance(self, until: int) -> None:
        while self.heap and self.heap[0][0] <= until:
            self.t, _, run = heapq.heappop(self.heap)
            run()
        self.t = until

    def spans(self) -> dict[int, tuple[int, int]]:
        return {
            p["msg"]: (p["start_ticks"], p["end_ticks"])
            for _, kind, p in self.records
            if kind == "render.span" and p["end_ticks"] > p["start_ticks"]
        }


def play(commands: list[tuple[int, str, int]], platform: str = "meet", **cfg: int) -> World:
    world = World()
    model = Platform(world, platform, CFG | cfg)
    model.admit()
    for index, (at, what, samples) in enumerate(commands):
        world.advance(at)
        body = {
            "audio": {"command": "sendaudio"},
            "clear": {"command": "interrupt", "action": "clear_audio_queue"},
            "resume": {"command": "resume_audio", "resume_id": "r"},
        }[what]
        model.deliver(index, body, {"samples": samples, "sample_rate": 48000, "content": [["X", samples, 0]]}, 0)
    world.advance(60_000_000)
    return world


def test_the_worked_example() -> None:
    """A 240 ms block from 100 ms, cleared at 160 ms with no tail, plays 60 ms."""
    world = play(
        [(100_000, "audio", 11_520), (110_000, "audio", 11_520), (160_000, "clear", 0), (300_000, "audio", 480)]
    )
    assert world.spans() == {0: (1_200_000, 1_920_000), 3: (3_600_000, 3_720_000)}
    assert 1_920_000 - 1_200_000 == 60_000 * 12
    cleared = next(p for _, kind, p in world.records if kind == "queue.clear")
    assert cleared["msgs_dropped"] == [1] and cleared["samples_dropped"] == 11_520 + (11_520 - 2_880)
    assert world.replies == [(160_000, "interrupt_ack")]


def test_gated_platforms_hold_audio_until_resumed() -> None:
    commands = [
        (0, "audio", 4800),
        (50_000, "clear", 0),
        (60_000, "audio", 4800),
        (70_000, "resume", 0),
        (80_000, "audio", 4800),
    ]
    zoom = play(commands, "zoom")
    assert set(zoom.spans()) == {0, 4}
    assert [p["reason"] for _, kind, p in zoom.records if kind == "peer.reject"] == ["held"]
    assert set(play(commands, "meet").spans()) == {0, 2, 4}


def test_an_acknowledgement_is_not_playback() -> None:
    """Clearing an empty queue is acknowledged although nothing was ever played."""
    world = play([(10_000, "clear", 0)])
    assert world.replies == [(10_000, "interrupt_ack")] and world.spans() == {}


def test_nothing_plays_before_admission_or_after_leaving() -> None:
    world = World()
    model = Platform(world, "meet", CFG)
    audio = {"samples": 480, "sample_rate": 48000, "content": [["X", 480, 0]]}
    model.deliver(1, {"command": "sendaudio"}, audio, 0)
    model.admit()
    model.leave(0)
    model.deliver(2, {"command": "sendaudio"}, audio, 0)
    world.advance(1_000_000)
    assert world.spans() == {}
    assert [p["reason"] for _, kind, p in world.records if kind == "peer.reject"] == ["not_admitted", "left"]


def test_processing_delay_and_device_tail() -> None:
    world = play(
        [(0, "audio", 48_000), (100_000, "clear", 0), (105_000, "audio", 480)], clear_us=50_000, commit_us=10_000
    )
    assert world.spans()[0] == (0, 160_000 * 12), "cleared 50 ms late, plus 10 ms already committed"
    assert world.spans()[2][0] == 160_000 * 12, "new audio waits for the committed tail"


command = st.tuples(
    st.integers(0, 300_000), st.sampled_from(["audio", "audio", "audio", "clear", "resume"]), st.integers(1, 2000)
)


@settings(max_examples=150, deadline=None)
@given(
    st.lists(command, min_size=1, max_size=8),
    st.sampled_from(["meet", "zoom"]),
    st.sampled_from([0, 20_000]),
    st.sampled_from([0, 10_000]),
)
def test_the_model_matches_a_sample_by_sample_queue(
    commands: list[tuple[int, str, int]], platform: str, start_buffer: int, commit: int
) -> None:
    commands = sorted(commands, key=lambda c: c[0])
    world = play(commands, platform, start_buffer_us=start_buffer, commit_us=commit)
    want = reference_queue(commands, gated=platform == "zoom", start_buffer_us=start_buffer, commit_us=commit)
    assert world.spans() == want
