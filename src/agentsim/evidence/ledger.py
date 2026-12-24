"""Rebuild what happened from the trace alone.

``View`` indexes one sealed trace and derives, without calling any runtime code:

* which reply each outbound sample came from, by replaying the staging buffer as a FIFO;
* the same answer again from the audio content itself, so the two can disagree;
* what the platform would have played, by interval arithmetic over delivered messages.

If any of these does not add up, the view says so and the monitors return INVALID or
UNKNOWN instead of a verdict. One disagreement is allowed: audio that never went through
the staging buffer but identifies itself cleanly is attributed by content and listed in
``unstaged``. The pinned bridge never produces any.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, NamedTuple

from agentsim.wire import TICKS_PER_SECOND, TICKS_PER_US, Event, event_from_row

RAMP_LEN = 240


class Span(NamedTuple):
    """Consecutive model-rate samples of one reply, with where they entered the buffer."""

    item: str
    start: int
    size: int
    append_i: int
    enqueue_i: int


class Message:
    """One outbound command and everything known about its fate."""

    __slots__ = (
        "attempt",
        "command",
        "content_ok",
        "delivered",
        "epoch",
        "error",
        "generation",
        "lost",
        "msg",
        "rejected",
        "returned",
        "sample_rate",
        "samples",
        "source",
        "spans",
        "task",
    )

    def __init__(self, event: Event) -> None:
        self.msg = int(event.payload["msg"])
        self.attempt = event
        self.command = str(event.payload["command"])
        self.samples = int(event.payload.get("samples", 0))
        self.sample_rate = int(event.payload.get("sample_rate", 0))
        self.task = event.task
        self.epoch = event.epoch
        self.generation: int | None = None
        self.spans: list[Span] = []
        self.source: int = 0  # the bridge.consume record that produced it
        self.content_ok = True
        self.returned: Event | None = None
        self.error: Event | None = None
        self.delivered: Event | None = None
        self.lost: Event | None = None
        self.rejected: Event | None = None


class Notice:
    """One interruption event, followed from the SDK queue to the platform."""

    __slots__ = ("clear", "consume", "cut_ticks", "enqueue", "item", "queue_clear")

    def __init__(self, enqueue: Event) -> None:
        self.enqueue = enqueue
        self.item = enqueue.item
        self.consume: Event | None = None
        self.clear: Message | None = None
        self.queue_clear: Event | None = None
        self.cut_ticks: int | None = None


class PlayedSpan(NamedTuple):
    item: str
    left: int  # ticks
    right: int  # ticks, half-open
    start: int  # model-rate sample index of the first sample
    msg: int


class LedgerError(ValueError):
    """The trace contradicts itself."""


class View:
    def __init__(self, rows: Iterable[list[Any]] | Iterable[Event], case: dict[str, Any]) -> None:
        self.case = case
        self.settings = case["settings"]
        self.events: list[Event] = [r if isinstance(r, Event) else event_from_row(r) for r in rows]
        self.problems: list[str] = []
        self.messages: dict[int, Message] = {}
        self.notices: list[Notice] = []
        self.consumes: list[Event] = []
        self.enqueues: dict[int, Event] = {}
        self.sound: dict[str, list[Event]] = {}
        self.by_kind: dict[str, list[Event]] = {}
        self.played: list[PlayedSpan] = []
        self.dropped_staged: list[tuple[int, list[Span], Event]] = []
        self.staged_at: dict[int, list[Span]] = {}
        self.unstaged: list[int] = []
        self._last_append: dict[str, tuple[int, int]] = {}
        self._check_order()
        self._index()
        self._playback()

    # -- structure ------------------------------------------------------------------

    def _check_order(self) -> None:
        last_t = 0
        for position, e in enumerate(self.events, 1):
            if e.i != position:
                raise LedgerError(f"record {position} has id {e.i}")
            if e.t_us < last_t:
                raise LedgerError(f"record {e.i} goes back in time")
            if any(p >= e.i or p < 1 for p in e.parents):
                raise LedgerError(f"record {e.i} names a later or missing parent")
            last_t = e.t_us

    def of(self, *kinds: str) -> list[Event]:
        if len(kinds) == 1:
            return self.by_kind.get(kinds[0], [])
        found = [e for kind in kinds for e in self.by_kind.get(kind, [])]
        return sorted(found, key=lambda e: e.i)

    def event(self, i: int) -> Event:
        return self.events[i - 1]

    def _index(self) -> None:
        buffers: dict[int, list[list[Any]]] = {}
        detached: set[int] = set()
        pending: dict[str | None, list[Span]] = {}
        helpers: dict[int, Event] = {}
        attempts: dict[int, Message] = {}
        notice_by_enqueue: dict[int, Notice] = {}
        notice_by_consume: dict[int, Notice] = {}
        for e in self.events:
            self.by_kind.setdefault(e.kind, []).append(e)
            kind, p = e.kind, e.payload
            if kind == "sdk.enqueue":
                self.enqueues[e.i] = e
                if p["type"] == "audio":
                    self.sound.setdefault(str(e.item), []).append(e)
                elif p["type"] == "audio_interrupted":
                    notice = Notice(e)
                    self.notices.append(notice)
                    notice_by_enqueue[e.i] = notice
            elif kind == "bridge.consume":
                self.consumes.append(e)
                if p["type"] in ("audio_interrupted", "audio_end"):
                    self.staged_at[e.i] = [
                        Span(*entry) for buf, held in buffers.items() if buf not in detached for entry in held
                    ]
                if e.parents and e.parents[0] in notice_by_enqueue:
                    notice = notice_by_enqueue[e.parents[0]]
                    notice.consume = e
                    notice_by_consume[e.i] = notice
            elif kind == "buffer.append":
                consume = self.event(e.parents[0]) if e.parents else None
                enqueue_i = consume.parents[0] if consume is not None and consume.parents else 0
                emitted = self._emission(enqueue_i)
                if consume is None or emitted is None or emitted["samples"] * 2 != p["bytes"]:
                    self.problems.append(f"append {e.i} does not match the chunk that caused it")
                    continue
                buffers.setdefault(p["buf"], []).append(
                    [emitted["item"], emitted["start"], emitted["samples"], e.i, enqueue_i]
                )
                self._last_append[emitted["item"]] = (e.i, enqueue_i)
            elif kind in ("buffer.remove", "buffer.flush"):
                pending[e.task] = self._take(buffers.get(p["buf"], []), p["bytes"] // 2, e.i)
            elif kind == "buffer.drop":
                staged = [Span(*entry) for entry in buffers.get(p["buf"], [])]
                detached.add(p["buf"])
                self.dropped_staged.append((e.i, staged, e))
            elif kind == "helper.call":
                helpers[e.i] = e
            elif kind == "send.attempt":
                message = Message(e)
                self.messages[message.msg] = message
                attempts[e.i] = message
                helper = helpers.get(e.parents[0]) if e.parents else None
                if helper is not None:
                    message.generation = helper.generation
                    message.source = helper.parents[0] if helper.parents else 0
                    if message.command == "interrupt" and message.source in notice_by_consume:
                        notice_by_consume[message.source].clear = message
                if message.command == "sendaudio":
                    message.spans = pending.pop(e.task, [])
                    self._check_content(message, p["content"])
            elif kind in ("send.return", "send.error", "peer.lost", "peer.deliver"):
                found = next((attempts[i] for i in e.parents if i in attempts), None)
                if found is not None:
                    slot = {
                        "send.return": "returned",
                        "send.error": "error",
                        "peer.lost": "lost",
                        "peer.deliver": "delivered",
                    }[kind]
                    setattr(found, slot, e)
            elif kind == "peer.reject":
                if p["msg"] in self.messages:
                    self.messages[p["msg"]].rejected = e
            elif kind == "queue.clear" and p["msg"] is not None:
                for notice in self.notices:
                    if notice.clear is not None and notice.clear.msg == p["msg"]:
                        notice.queue_clear = e
                        notice.cut_ticks = p["cut_ticks"]

    def _emission(self, enqueue_i: int) -> dict[str, Any] | None:
        if not enqueue_i:
            return None
        enqueue = self.event(enqueue_i)
        if not enqueue.parents:
            return None
        emit = self.event(enqueue.parents[0])
        if emit.kind != "model.emit" or emit.payload.get("type") != "audio":
            return None
        return emit.payload

    def _take(self, buffer: list[list[Any]], samples: int, i: int) -> list[Span]:
        """Remove ``samples`` from the front of a FIFO and return what they were."""
        out: list[Span] = []
        while samples:
            if not buffer:
                self.problems.append(f"record {i} removes audio that was never staged")
                return out
            item, start, count, append_i, enqueue_i = buffer[0]
            used = min(count, samples)
            out.append(Span(item, start, used, append_i, enqueue_i))
            if used == count:
                buffer.pop(0)
            else:
                buffer[0][1] += used
                buffer[0][2] -= used
            samples -= used
        return out

    def _check_content(self, message: Message, runs: list[list[Any]]) -> None:
        """Compare the FIFO's answer with the bands and ramps found in the audio itself."""
        rate = message.sample_rate
        if rate % 24000:
            message.content_ok = False
            self.problems.append(f"message {message.msg} has an unsupported rate {rate}")
            return
        up = rate // 24000
        want: list[list[Any]] = []
        for span in message.spans:
            if want and want[-1][0] == span.item:
                want[-1][1] += span.size * up
            else:
                want.append([span.item, span.size * up, span.start % RAMP_LEN])
        got = [r for r in runs if r[0] != "?"]
        unknown = sum(r[1] for r in runs if r[0] == "?")
        slack = up * max(0, len(want) - 1)
        if (
            sum(w[1] for w in want) == message.samples
            and [g[0] for g in got] == [w[0] for w in want]
            and unknown <= slack
            and all(abs(g[1] - w[1]) <= slack for g, w in zip(got, want))
            and (not got or got[0][2] == want[0][2])
        ):
            return
        if message.spans or unknown or any(g[0] not in self._last_append or g[1] % up for g in got):
            message.content_ok = False
            self.problems.append(f"message {message.msg} carries audio the ledger did not expect")
            return
        self.unstaged.append(message.msg)
        message.spans = [Span(g[0], g[2], g[1] // up, *self._last_append[g[0]]) for g in got]

    # -- playback, recomputed independently ---------------------------------------------

    def _playback(self) -> None:
        """Interval arithmetic over deliveries; shares no code with the platform model."""
        cfg = self.settings["peer"]
        platform = self.settings["platform"]
        buffer_ticks = cfg["start_buffer_us"] * TICKS_PER_US
        commit = cfg["commit_us"] * TICKS_PER_US
        steps: list[tuple[int, int, str, int | None]] = []
        busy = 0
        for e in self.of("peer.deliver", "meeting.admit", "meeting.leave", "socket.drop", "socket.close"):
            if e.kind == "peer.deliver":
                command = e.payload["command"]
                if command not in ("sendaudio", "interrupt", "resume_audio"):
                    continue
                at = max(e.t_us, busy)
                if command == "interrupt" and cfg["clear_us"]:
                    at += cfg["clear_us"]
                    busy = at
                steps.append((at, e.i, command, int(e.payload["msg"])))
            elif e.kind == "meeting.admit":
                steps.append((e.t_us, e.i, "admit", None))
            elif e.kind == "meeting.leave":
                steps.append((e.t_us, e.i, "leave", None))
            elif e.channel == "control":
                steps.append((e.t_us, e.i, "lost", None))
        steps.sort(key=lambda s: (s[0], s[1]))
        blocks: list[list[int]] = []  # msg, start, end, ticks per sample
        admitted = held = left = False
        free = 0

        def truncate(now: int) -> int:
            nonlocal blocks
            keep, end_of_device = [], now
            for msg, start, end, tps in blocks:
                if end <= now:
                    keep.append([msg, start, end, tps])
                elif start < now:
                    limit = min(end, now + commit)
                    shown = -(-(limit - start) // tps)
                    stop = min(end, start + shown * tps)
                    keep.append([msg, start, stop, tps])
                    end_of_device = max(end_of_device, limit)
            blocks = keep
            return end_of_device

        for at, _i, what, msg in steps:
            now = at * TICKS_PER_US
            if what == "admit":
                admitted = True
            elif what == "leave":
                free = truncate(now)
                left = True
            elif what == "lost":
                if cfg["on_disconnect"] == "discard":
                    free = truncate(now)
            elif not admitted or left:
                continue
            elif what == "resume_audio":
                held = False
            elif what == "interrupt":
                free = truncate(now)
                held = held or platform in ("zoom", "teams")
            elif msg is not None and not held:
                message = self.messages[msg]
                rate = 48000 if platform in ("meet", "permissive") else message.sample_rate
                if message.samples == 0:
                    continue
                tps = TICKS_PER_SECOND // rate
                start = now + buffer_ticks if free <= now else free
                blocks.append([msg, start, start + message.samples * tps, tps])
                free = start + message.samples * tps
        self._compare_playback(blocks)
        for msg, start, end, tps in blocks:
            message = self.messages[msg]
            up = max(1, message.sample_rate // 24000)
            left_edge = start
            for span in message.spans:
                right_edge = left_edge + span.size * up * tps
                if left_edge < end:
                    self.played.append(PlayedSpan(span.item, left_edge, min(right_edge, end), span.start, msg))
                left_edge = right_edge

    def _compare_playback(self, blocks: list[list[int]]) -> None:
        mine = {msg: (start, end) for msg, start, end, _ in blocks if end > start}
        theirs = {
            e.payload["msg"]: (e.payload["start_ticks"], e.payload["end_ticks"])
            for e in self.of("render.span")
            if e.payload["end_ticks"] > e.payload["start_ticks"]
        }
        if mine != theirs:
            odd = sorted(set(mine.items()) ^ set(theirs.items()))[:3]
            self.problems.append(f"the playback model and the independent recomputation differ: {odd}")

    # -- small queries used by the monitors ------------------------------------------------

    def item_turn(self, item: str) -> int:
        return int(self.case["media"]["items"][item]["turn"])

    def item_gen(self, item: str) -> int:
        return int(self.case["media"]["items"][item]["gen"])

    def audio_messages(self) -> list[Message]:
        return [m for m in self.messages.values() if m.command == "sendaudio"]

    def first(self, kind: str, **payload: Any) -> Event | None:
        for e in self.of(kind):
            if all(e.payload.get(k) == v for k, v in payload.items()):
                return e
        return None


def us(ticks: int) -> float:
    """Ticks as microseconds, for display only."""
    return ticks / TICKS_PER_US
