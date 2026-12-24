"""Behavioural projection of one trace.

Four families, all built from roles rather than identities: state transitions, the order
of receives at each component, a few cross-stream orders, and coarse timing. Raw times,
ids, error strings, the policy and the verdicts are left out, so a search can steer by
behaviour without seeing what counts as a failure.
"""

from __future__ import annotations

from collections.abc import Iterable
from fractions import Fraction
from typing import Any

from agentsim.wire import Event, digest

FAMILIES = ("transition", "order", "cross", "timing")
FEATURE_REVISION = 1

Features = dict[str, frozenset[Any]]

_BINS = ((1_000, "1"), (5_000, "5"), (20_000, "20"), (50_000, "50"), (100_000, "100"), (250_000, "250"))


def _bin(delta_us: int) -> str:
    """Signed bucket of a time difference in milliseconds."""
    if delta_us == 0:
        return "0"
    size = abs(delta_us)
    label = next((name for limit, name in _BINS if size <= limit), "far")
    return ("-" if delta_us < 0 else "+") + label


class _State:
    """The coarse state named in the protocol, updated as events are read."""

    __slots__ = ("admitted", "audio", "control", "depth", "held", "model", "old", "peer", "staged", "talking")

    def __init__(self) -> None:
        self.control = 0
        self.audio = 0
        self.admitted = 0
        self.model = "none"
        self.talking = 0
        self.depth = 0
        self.staged = "0"
        self.peer = "empty"
        self.held = 0
        self.old = 0

    def key(self) -> tuple[Any, ...]:
        return (
            self.control,
            self.audio,
            self.admitted,
            self.model,
            1 if self.talking > 0 else 0,
            min(self.depth, 2),
            self.staged,
            "held" if self.held else self.peer,
            self.old,
        )


def _staged(after: int, block: int) -> str:
    return "0" if after == 0 else "full" if after >= block else "part"


def extract(events: Iterable[Event], case: dict[str, Any]) -> Features:
    block = case["settings"]["chunk_ms"] * 48  # bytes of 24 kHz PCM16 per block
    items = case["media"]["items"]
    gated = case["settings"]["platform"] in ("zoom", "teams")
    state = _State()
    transitions: set[Any] = set()
    order: set[Any] = set()
    cross: set[Any] = set()
    timing: set[Any] = set()
    seen: dict[str, set[str]] = {"bridge": set(), "model": set(), "peer": set()}
    marks: dict[str, tuple[int, int, int]] = {}
    queued = 0
    heard: set[str] = set()
    current_turn = -1
    sessions = 0

    def mark(name: str, e: Event) -> None:
        marks.setdefault(name, (e.t_us, e.microstep, e.i))

    def receive(where: str, what: str) -> None:
        known = seen[where]
        for earlier in known:
            order.add((where, earlier, what))
        known.add(what)

    for e in events:
        kind, p = e.kind, e.payload
        name = ""
        before = state.key()
        if kind == "bridge.consume":
            what = p["type"]
            name = {
                "audio": "chunk",
                "audio_interrupted": "notice",
                "audio_end": "end",
                "tool_start": "tool+",
                "tool_end": "tool-",
            }.get(what, "")
            if not name:
                continue
            if name == "chunk" and e.item in items:
                turn = items[e.item]["turn"]
                name = "chunk-old" if turn < current_turn else "chunk-now"
            state.depth = p["depth"] + (1 if name == "tool+" else 0)
            if name == "tool-":
                state.depth = max(0, p["depth"] - 1) if p["control_open"] else p["depth"]
            if name == "notice":
                current_turn = max(current_turn, items[e.item]["turn"] + 1 if e.item in items else 0)
                mark("notice", e)
                rest = p["staged"] % block
                timing.add(("lattice", {0: "on", 2: "above", block - 2: "below"}.get(rest, "away")))
                if not p["control_open"]:
                    name = "notice-cut-off"
            elif name == "tool-":
                mark("tool-", e)
            receive("bridge", name)
        elif kind in ("buffer.append", "buffer.remove", "buffer.flush", "buffer.drop"):
            state.staged = _staged(p["after"], block)
            if kind == "buffer.flush":
                name = "flush"
                mark("flush", e)
            elif kind == "buffer.drop":
                name = "discard"
            else:
                continue
        elif kind == "send.attempt":
            if e.channel != "control" or p["command"] not in ("sendaudio", "interrupt", "sendmsg"):
                continue
            name = {"sendaudio": "send", "interrupt": "clear", "sendmsg": "chat"}[p["command"]]
            if name == "send":
                labels = {r[0] for r in p["content"]}
                old = any(x in items and items[x]["turn"] < current_turn for x in labels)
                fresh = any(x in items and items[x]["turn"] >= current_turn for x in labels)
                name = "send-mixed" if old and fresh else "send-old" if old else "send-now"
                mark("send", e)
                if old and "clear" in marks:
                    mark("old-send-after-clear", e)
            elif name == "clear":
                mark("clear", e)
        elif kind == "queue.add":
            queued += 1
            state.peer, name = "playing", "queued"
            receive("peer", "audio")
        elif kind == "queue.clear":
            name = f"cleared-{p['reason']}"
            state.held = int(gated and p["reason"] == "clear") or state.held
            receive("peer", "clear" if p["reason"] == "clear" else "cut")
        elif kind == "render.span":
            queued -= 1
            if queued > 0:
                continue
            queued = 0
            state.peer, name = "empty", "drained"
        elif kind == "peer.reject":
            name = f"rejected-{p['reason']}"
            receive("peer", "rejected")
        elif kind == "peer.lost":
            name = "lost"
        elif kind == "socket.bind":
            ok = p["result"] == "bound"
            name = f"bind-{e.channel}" if ok else f"{p['result']}-{e.channel}"
            if ok and e.channel == "control":
                state.control = 1
            elif ok:
                state.audio = 1
            mark(f"bind-{e.epoch}", e)
            receive("bridge", name)
        elif kind == "socket.unbind":
            name = f"unbind-{e.channel}"
            if e.channel == "control":
                state.control = 0
            else:
                state.audio = 0
            receive("bridge", name)
        elif kind == "socket.drop":
            name = f"drop-{e.channel}"
            mark(f"drop-{e.channel}", e)
        elif kind == "meeting.admit":
            state.admitted, name = 1, "admit"
        elif kind == "speech.begin":
            state.talking += 1
            name = f"speak-{p['intent']}"
            if p["intent"] in ("interrupt", "turn"):
                mark("onset", e)
        elif kind == "speech.end":
            state.talking -= 1
            name = "hush"
        elif kind == "model.input":
            utt = p["utt"]
            if utt is None or utt in heard:
                continue
            heard.add(utt)
            name = "heard"
            receive("model", "heard")
        elif kind == "model.emit":
            what = p["type"]
            if what == "audio":
                state.model = "speaking"
                receive("model", "asked-audio")
                continue
            name = {"audio_interrupted": "cut-in", "audio_done": "done", "function_call": "call"}.get(what, "")
            if not name:
                continue
            state.model = {"cut-in": "stopped", "done": "idle", "call": "tool"}[name]
            receive("model", name)
        elif kind == "model.lost":
            state.model, name = "lost", f"provider-lost-{p['mode']}"
        elif kind == "session.start":
            sessions += 1
            state.model, state.old, name = "idle", int(sessions > 1), "session+"
            receive("bridge", "session+")
        elif kind == "session.start_failed":
            name = "start-failed"
            receive("bridge", name)
        elif kind == "session.exit_begin":
            name = "closing"
        elif kind == "session.closed":
            if not p["had_session"]:
                continue
            state.model, name = "none", "session-"
            mark(f"closed-{e.generation}", e)
            receive("bridge", "session-")
        elif kind == "handler.exit":
            name = f"handler-{p['outcome']}" + ("-registered" if p["still_registered"] else "")
        elif kind == "send.block":
            name = "blocked"
        elif kind == "timer.arm":
            name = "pacing"
        elif kind == "task.cancel":
            name = f"cancel-{p['role']}"
        elif kind == "tool.commit":
            name = "commit"
        else:
            continue
        transitions.add((before, name, state.key()))

    for left, right in (
        ("onset", "send"),
        ("notice", "flush"),
        ("clear", "old-send-after-clear"),
        ("drop-control", "notice"),
        ("closed-1", "bind-2"),
        ("tool-", "notice"),
    ):
        a, b = marks.get(left), marks.get(right)
        if a is None or b is None:
            if a is not None or b is not None:
                cross.add((left, right, "only-" + (left if a is not None else right)))
            continue
        relation = (
            "before" if a[0] < b[0] else "after" if a[0] > b[0] else "same-" + ("then" if a[2] < b[2] else "prior")
        )
        cross.add((left, right, relation))
        timing.add((left, right, _bin(b[0] - a[0])))
    return {
        "transition": frozenset(transitions),
        "order": frozenset(order),
        "cross": frozenset(cross),
        "timing": frozenset(timing),
    }


def distance(a: Features, b: Features, families: tuple[str, ...] = FAMILIES) -> Fraction:
    """Mean Jaccard distance over the families. Two empty sets are identical."""
    total = Fraction(0)
    for family in families:
        x, y = a[family], b[family]
        if not x and not y:
            continue
        common = len(x & y)
        total += 1 - Fraction(common, len(x) + len(y) - common)
    return total / len(families)


def timeline_digest(features: Features) -> str:
    return digest({k: sorted(map(repr, v)) for k, v in features.items()})[:24]


# -- scenario progress --------------------------------------------------------------------------


def progress(events: list[Event], case: dict[str, Any]) -> Fraction:
    """Share of the scenario's fixed goal predicates that held. None of them names a failure."""
    goal = case["assertions"]["goal"]
    if not goal:
        return Fraction(1)
    facts = _facts(events, case)
    return Fraction(sum(1 for g in goal if g in facts), len(goal))


GOAL_PREDICATES = frozenset(
    {
        "backlog",
        "both_dropped",
        "clear_sent",
        "control_lost",
        "filtered_input",
        "fresh_reply_rendered",
        "interrupt_noticed",
        "notice_while_absent",
        "peer_returned",
        "provider_lost",
        "reconnected",
        "second_interrupt",
        "second_session",
        "send_blocked",
        "short_speech",
        "slow_close",
        "speech_before_render",
        "start_failed",
        "task_cancelled",
        "tool_active",
        "tool_finished",
        "two_speakers",
        "x_rendered",
        "x_staged",
    }
)


def _facts(events: list[Event], case: dict[str, Any]) -> set[str]:
    items = case["media"]["items"]
    facts: set[str] = set()
    notices = 0
    dropped: set[str] = set()
    contents: dict[int, set[str]] = {}
    speakers: set[str] = set()
    received = heard = 0
    rendered = False
    pending = 0
    for e in events:
        kind, p = e.kind, e.payload
        if kind == "bridge.consume":
            pending = max(0, pending - 1)
            if p["staged"] and p["type"] == "audio":
                facts.add("x_staged")
            if p["type"] == "audio_interrupted":
                notices += 1
                facts.add("interrupt_noticed")
                if notices > 1:
                    facts.add("second_interrupt")
                if not p["control_open"]:
                    facts.add("notice_while_absent")
            elif p["type"] == "tool_start":
                facts.add("tool_active")
            elif p["type"] == "tool_end":
                facts.add("tool_finished")
        elif kind == "sdk.enqueue":
            pending += 1
            if pending >= 3:
                facts.add("backlog")
        elif kind == "send.attempt" and e.channel == "control":
            if p["command"] == "sendaudio":
                contents[p["msg"]] = {r[0] for r in p["content"] if r[0] in items}
            elif p["command"] == "interrupt":
                facts.add("clear_sent")
        elif kind == "render.start":
            rendered = True
            labels = contents.get(p["msg"], set())
            if any(items[x]["turn"] == 0 for x in labels):
                facts.add("x_rendered")
            if any(items[x]["viable"] for x in labels):
                facts.add("fresh_reply_rendered")
        elif kind == "speech.begin":
            speakers.add(p["speaker"])
            if not rendered:
                facts.add("speech_before_render")
            if len(speakers) > 1:
                facts.add("two_speakers")
        elif kind == "speech.end":
            facts.add("short_speech")
        elif kind == "socket.drop":
            dropped.add(str(e.channel))
            if e.channel == "control" and not (e.decision or "").startswith("finale"):
                facts.add("control_lost")
            if len(dropped) == 2 and not (e.decision or "").startswith("finale"):
                facts.add("both_dropped")
        elif kind == "socket.bind" and (e.epoch or 1) > 1:
            facts.add("peer_returned")
            if p["result"] == "bound":
                facts.add("reconnected")
        elif kind == "session.start" and (e.generation or 1) > 1:
            facts.add("second_session")
        elif kind == "session.start_failed":
            facts.add("start_failed")
        elif kind == "fault.arm" and p["kind"] == "fault.close":
            facts.add("slow_close")
        elif kind == "send.block":
            facts.add("send_blocked")
        elif kind == "task.cancel":
            facts.add("task_cancelled")
        elif kind == "model.lost" or (kind == "log" and "send to Realtime failed" in p["template"]):
            facts.add("provider_lost")
        elif kind == "pcm.receive":
            received += 1
        elif kind == "model.input":
            heard += 1
    if received and not heard:
        facts.add("filtered_input")
    return facts
