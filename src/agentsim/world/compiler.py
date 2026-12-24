"""Turn a genome (scenario id, parameters, optional features) into a legal event graph.

The result is self-contained: every stimulus is a node with an earliest time and
anchors it must follow, and nothing in it depends on the genome afterwards. Reduction
and replay work on the graph alone.

Anchors are the first occurrence of something observable: ``node:KEY`` (a node was
released), ``render.start:ITEM``, ``model.input.first:UTT``, ``model.connected:GEN``,
``tool.output:CALL``. A node whose anchor never happens stays unreleased and is listed at
the end of the trace, which is how a missing input suppresses the reaction to it.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from agentsim.runtime.randomness import Stream
from agentsim.wire import digest
from agentsim.world.faults import check_fault
from agentsim.world.pcm import us_for_samples

MODEL_HZ = 24_000
IN_HZ = 48_000
MS = 1_000
X_AT = 150 * MS  # start of the first reply, after the model connects
MAX_DELTAS = 160

FEATURES = (
    "extra_speaker",
    "jitter",
    "extra_tool",
    "second_interruption",
    "disconnect",
    "pacing",
    "delayed_model",
    "extra_tail",
)
#: Features that add an episode, as opposed to changing a setting.
EPISODES = frozenset({"extra_speaker", "extra_tool", "second_interruption", "disconnect", "extra_tail"})
MAX_EPISODES = 3

FEATURE_PARAMS: dict[str, dict[str, dict[str, Any]]] = {
    "extra_speaker": {
        "es_at_us": {
            "kind": "range",
            "low": 0,
            "high": 800000,
            "step": 1000,
            "default": 200000,
            "tag": "timing",
        },
        "es_dur_us": {
            "kind": "choice",
            "values": [40000, 120000, 240000],
            "default": 120000,
            "tag": "timing",
        },
    },
    "jitter": {
        "jit_us": {"kind": "choice", "values": [10000, 50000, 100000], "default": 10000, "tag": "fault"},
        "stall_us": {"kind": "choice", "values": [0, 200000, 500000], "default": 0, "tag": "fault"},
        "jit_seed": {"kind": "choice", "values": [0, 1, 2, 3, 4, 5, 6, 7], "default": 0, "tag": "fault"},
    },
    "extra_tool": {
        "tool_at_us": {
            "kind": "range",
            "low": 0,
            "high": 1200000,
            "step": 1000,
            "default": 300000,
            "tag": "timing",
        },
        "tool_hold_us": {
            "kind": "choice",
            "values": [0, 20000, 200000, 600000],
            "default": 200000,
            "tag": "timing",
        },
    },
    "second_interruption": {
        "second_us": {
            "kind": "race",
            "low": 0,
            "high": 400000,
            "marks": [1000, 20000, 100000],
            "default": 100000,
            "tag": "timing",
        },
    },
    "disconnect": {
        "gap_at_us": {
            "kind": "range",
            "low": 0,
            "high": 1500000,
            "step": 1000,
            "default": 300000,
            "tag": "fault",
        },
        "gap_us": {
            "kind": "range",
            "low": 20000,
            "high": 1000000,
            "step": 10000,
            "default": 200000,
            "tag": "fault",
        },
        "gap_in_flight": {
            "kind": "choice",
            "values": ["deliver", "lose"],
            "default": "deliver",
            "tag": "fault",
        },
    },
    "pacing": {
        "pace_ms": {"kind": "choice", "values": [10, 50, 200, 500], "default": 50, "tag": "block"},
    },
    "delayed_model": {
        "extra_notice_us": {
            "kind": "choice",
            "values": [100000, 200000, 400000],
            "default": 200000,
            "tag": "timing",
        },
    },
    "extra_tail": {
        "tail_samples": {
            "kind": "choice",
            "values": [1, 120, 479, 480, 2400],
            "default": 480,
            "tag": "block",
        },
    },
}

SPEAKERS = {
    "h1": {"band": 0, "id": "p-101", "name": "Meera Shah", "role": "human"},
    "h2": {"band": 1, "id": "p-102", "name": "Žofie Dvořák", "role": "human"},
    # The default speaker filter matches the letters "ai" anywhere in a name.
    "h3": {"band": 2, "id": "p-103", "name": "Priya Nair", "role": "human"},
    "bot": {"band": 3, "id": "p-001", "name": "Meetstream Agent", "role": "self"},
    "ignored": {"band": 4, "id": "p-002", "name": "Meeting Assistant", "role": "configured"},
}

Anchor = Sequence[Any]


class CompileError(ValueError):
    """The genome does not describe a legal case."""


def default_settings() -> dict[str, Any]:
    """Design settings from the protocol: they are inputs to validation, not measurements."""
    return {
        "chunk_ms": 240,
        "pace_ms": 0,
        "platform": "meet",
        "peer": {"start_buffer_us": 0, "clear_us": 0, "commit_us": 0, "on_disconnect": "retain"},
        "link": {"audio_in_us": 20_000, "control_in_us": 20_000, "control_out_us": 20_000, "jitter": {}},
        "finale": {"order": "control_first", "gap_us": 0, "settle_us": 100_000},
        "limits": {"virtual_us": 10_000_000, "drain_us": 3_000_000, "records": 50_000, "turns": 10_000},
        "budgets": {
            "yield_us": 250_000,
            "reaction_us": 100_000,
            "recover_us": 1_000_000,
            "epsilon_us": 1_000,
        },
    }


class Builder:
    def __init__(self, genome: dict[str, Any], spec: dict[str, Any], base: dict[str, Any]) -> None:
        self.spec = spec
        self.p: dict[str, Any] = {k: v["default"] for k, v in spec["params"].items()}
        for name in genome["features"]:
            self.p |= {k: v["default"] for k, v in FEATURE_PARAMS[name].items()}
        self.p |= genome["params"]
        self.features = set(genome["features"])
        self.settings = copy.deepcopy(base)
        self.nodes: list[dict[str, Any]] = []
        self.items: dict[str, dict[str, Any]] = {}
        self.utts: dict[str, dict[str, Any]] = {}
        self.used_speakers: set[str] = set()
        self._epochs = {"control": 0, "audio": 0}
        self.frame_us = 20 * MS
        self.notes: list[str] = []
        self.control_gap: tuple[str, str] | None = None

    # -- basic pieces -------------------------------------------------------------

    def has(self, feature: str) -> bool:
        return feature in self.features

    def node(
        self,
        key: str,
        kind: str,
        payload: dict[str, Any],
        parents: Iterable[Anchor] = (),
        *,
        at: int = 0,
        unit: str,
        required: bool = False,
    ) -> str:
        if kind.startswith("fault."):
            check_fault(kind, payload)
        self.nodes.append(
            {
                "key": key,
                "kind": kind,
                "parents": [[str(a), int(o)] for a, o in parents],
                "stream": None,
                "epoch": payload.get("epoch"),
                "earliest_us": at,
                "latest_us": None,
                "payload": payload,
                "unit": unit,
                "required": required,
            }
        )
        return f"node:{key}"

    def notice_lag(self, base: int) -> int:
        return base + (int(self.p["extra_notice_us"]) if self.has("delayed_model") else 0)

    def input_lag(self) -> int:
        """Onset to model input without jitter: one frame of capture plus the audio link."""
        return self.frame_us + int(self.settings["link"]["audio_in_us"])

    def connect(
        self,
        channel: str,
        parents: Iterable[Anchor] = (),
        at: int = 0,
        *,
        unit: str = "call",
        admitted: bool = False,
    ) -> int:
        self._epochs[channel] += 1
        epoch = self._epochs[channel]
        tag = f"{channel[0]}{epoch}"
        opened = self.node(
            f"open.{tag}",
            "socket.open",
            {"channel": channel, "epoch": epoch},
            parents,
            at=at,
            unit=unit,
            required=epoch == 1,
        )
        self.node(
            f"ready.{tag}",
            "socket.text",
            {"channel": channel, "epoch": epoch, "body": {"type": "ready", "bot_id": "b1"}},
            [(opened, 0)],
            unit=unit,
            required=epoch == 1,
        )
        if channel == "control" and admitted:
            self.node(
                f"admitted.{tag}",
                "socket.text",
                {"channel": channel, "epoch": epoch, "body": {"command": "meeting_ready", "bot_id": "b1"}},
                [(f"node:ready.{tag}", 1 * MS)],
                unit=unit,
            )
        return epoch

    def handshake(self, order: str = "control_first", admit_at: int = 60 * MS) -> None:
        first, second = ("audio", "control") if order == "audio_first" else ("control", "audio")
        self.connect(first)
        self.connect(second, at=0 if order == "tie" else 1 * MS)
        self.node("admit", "meeting.admit", {}, at=admit_at, unit="call", required=True)

    def drop(
        self,
        channel: str,
        parents: Iterable[Anchor],
        *,
        in_flight: str = "deliver",
        notice_us: int = 0,
        code: int = 1006,
        unit: str,
        epoch: int | None = None,
        required: bool = False,
    ) -> str:
        epoch = epoch or self._epochs[channel]
        return self.node(
            f"drop.{channel[0]}{epoch}",
            "socket.drop",
            {
                "channel": channel,
                "epoch": epoch,
                "code": code,
                "in_flight": in_flight,
                "notice_us": notice_us,
            },
            parents,
            unit=unit,
            required=required,
        )

    def reply(
        self,
        item: str,
        parents: Iterable[Anchor],
        samples: int,
        *,
        turn: int,
        gen: int = 1,
        delta: int = 480,
        speedup: int = 1,
        done: bool = True,
        viable: bool = False,
        at: int = 0,
    ) -> str:
        """A scripted reply. Returns the anchor of its last chunk."""
        if samples < 1:
            raise CompileError(f"{item} has no audio")
        for size in (480, 1440, 6000):
            if samples / delta <= MAX_DELTAS:
                break
            if size > delta:
                delta = size
                self.notes.append(f"{item}: chunk size raised to {delta} samples to stay within {MAX_DELTAS} chunks")
        self.items[item] = {
            "band": len(self.items),
            "response": f"r{len(self.items) + 1}",
            "turn": turn,
            "gen": gen,
            "samples": samples,
            "viable": viable,
        }
        period = us_for_samples(delta, MODEL_HZ) // speedup
        start, k, last = 0, 0, ""
        first = f"node:{item}.0"
        anchors = list(parents)
        while start < samples:
            size = min(delta, samples - start)
            last = self.node(
                f"{item}.{k}",
                "model.audio",
                {"gen": gen, "item": item, "start": start, "samples": size, "late": False},
                anchors if k == 0 else [(first, k * period)],
                at=at if k == 0 else 0,
                unit=f"turn:{item}/audio",
            )
            start += size
            k += 1
        if done:
            self.node(
                f"{item}.done",
                "model.done",
                {"gen": gen, "item": item},
                [(last, max(1, period))],
                unit=f"turn:{item}/done",
            )
        return last

    def speech(
        self,
        utt: str,
        speaker: str,
        parents: Iterable[Anchor],
        duration: int,
        *,
        turn: int,
        intent: str = "interrupt",
        wire: str = "01",
        hz: int = IN_HZ,
        required: bool = False,
    ) -> str:
        """Annotated speech. Returns the anchor of its onset."""
        self.used_speakers.add(speaker)
        self.utts[utt] = {"speaker": speaker, "turn": turn, "intent": intent}
        unit = f"turn:{utt}/speech"
        onset = self.node(f"{utt}.begin", "speech.begin", {"utt": utt}, parents, unit=unit, required=required)
        frames = max(1, duration // self.frame_us)
        size = self.frame_us * hz // 1_000_000
        for k in range(frames):
            self.node(
                f"{utt}.{k}",
                "pcm.capture",
                {
                    "utt": utt,
                    "speaker": speaker,
                    "start": k * size,
                    "samples": size,
                    "hz": hz,
                    "format": wire,
                },
                [(onset, (k + 1) * self.frame_us)],
                unit=f"turn:{utt}/frames",
            )
        self.node(f"{utt}.end", "speech.end", {"utt": utt}, [(onset, frames * self.frame_us)], unit=unit)
        return onset

    def notice(self, utt: str, lag: int, *, gen: int = 1, mode: str = "closed", done_after: int = 20 * MS) -> str:
        """The scripted provider notices speech: after real model input, or on an open-loop clock."""
        parents: list[Anchor]
        if mode == "closed":
            parents = [(f"model.input.first:{utt}", lag)]
        else:
            parents = [(f"node:{utt}.begin", self.input_lag() + lag)]
        return self.node(
            f"{utt}.notice",
            "model.recognize",
            {"gen": gen, "utt": utt, "mode": mode, "done_after_us": done_after},
            parents,
            unit=f"turn:{utt}/notice",
        )

    def answer(
        self,
        item: str,
        utt: str,
        lag: int = 200 * MS,
        samples: int = 14_400,
        *,
        turn: int,
        gen: int = 1,
        **kw: Any,
    ) -> str:
        """A fresh reply to an utterance the provider actually noticed."""
        return self.reply(
            item,
            [(f"node:{utt}.end", lag), (f"node:{utt}.notice", 0)],
            samples,
            turn=turn,
            gen=gen,
            viable=True,
            **kw,
        )

    def tool(
        self,
        call: str,
        parents: Iterable[Anchor],
        hold: int,
        *,
        decision: str | None = None,
        gen: int = 1,
        after_item: str | None = None,
        unit: str = "tool",
    ) -> str:
        decision = decision or f"d-{call}"
        return self.node(
            call,
            "model.tool",
            {
                "gen": gen,
                "call": call,
                "name": "sim_lookup",
                "arguments": json.dumps({"decision": decision, "hold_us": hold}, sort_keys=True),
                "tool_decision": decision,
                "after_item": after_item,
            },
            parents,
            unit=f"{unit}:{call}",
        )

    def session_answer(self, item: str, gen: int) -> None:
        """An answer to ``u1`` from session ``gen``, released only if that session heard it."""
        self.node(
            f"u1.notice{gen}",
            "model.recognize",
            {"gen": gen, "utt": "u1", "mode": "closed", "done_after_us": 20 * MS},
            [(f"model.input.first:u1:{gen}", 40 * MS)],
            unit=f"turn:u1/notice{gen}",
        )
        self.reply(
            item,
            [("node:u1.end", 200 * MS), (f"node:u1.notice{gen}", 0)],
            9_600,
            turn=1,
            gen=gen,
            viable=True,
            speedup=2,
        )

    # -- shared shapes ----------------------------------------------------------------

    def x_samples(self, base: int) -> int:
        return base + (int(self.p["tail_samples"]) if self.has("extra_tail") else 0)

    def start_x(self, samples: int = 28_800, **kw: Any) -> str:
        return self.reply("X", [("model.connected:1", X_AT)], self.x_samples(samples), turn=0, **kw)

    def interrupt_playing(self, cut: int, lag: int, *, speaker: str = "h1", duration: int = 500 * MS) -> None:
        self.speech("u1", speaker, [("render.start:X", cut)], duration, turn=1, required=True)
        self.notice("u1", self.notice_lag(lag))

    def noticed_at(self, utt: str, anchor: str, when: int, lag: int, duration: int = 300 * MS) -> None:
        """Place speech so that, without jitter, it is noticed ``when`` microseconds after ``anchor``."""
        begin = when - self.input_lag() - lag
        self.speech(utt, "h1", [(anchor, begin)], duration, turn=1, required=True)
        self.notice(utt, lag)

    # -- optional features ---------------------------------------------------------------

    def apply_features(self) -> None:
        if self.has("pacing"):
            self.settings["pace_ms"] = int(self.p["pace_ms"])
        if self.has("jitter"):
            self.jitter(int(self.p["jit_us"]), int(self.p["stall_us"]), int(self.p["jit_seed"]))
        if self.has("extra_speaker"):
            self.speech(
                "side",
                "h2",
                [("model.connected:1", X_AT + int(self.p["es_at_us"]))],
                int(self.p["es_dur_us"]),
                turn=0,
                intent="side",
            )
        if self.has("extra_tool"):
            self.tool(
                "extra",
                [("model.connected:1", X_AT + int(self.p["tool_at_us"]))],
                int(self.p["tool_hold_us"]),
            )
        if self.has("second_interruption") and "Y" in self.items and "Z" not in self.items:
            self.second(int(self.p["second_us"]))
        if self.has("disconnect") and self._epochs["control"] == 1:
            self.control_outage(
                [("model.connected:1", X_AT + int(self.p["gap_at_us"]))],
                int(self.p["gap_us"]),
                in_flight=str(self.p["gap_in_flight"]),
                unit="feature:disconnect",
            )

    def jitter(self, size: int, stall: int, seed: int) -> None:
        """Repeating per-message delay tapes, one per leg. FIFO still holds on every stream."""
        draws = Stream(seed, "jitter")
        for leg in ("audio_in", "control_in", "control_out"):
            tape = [draws.below(size // MS + 1) * MS for _ in range(13)]
            if stall:
                tape[draws.below(len(tape))] = stall
            self.settings["link"]["jitter"][leg] = tape

    def second(self, cut: int) -> None:
        self.speech("u2", "h1", [("render.start:Y", cut)], 300 * MS, turn=2)
        self.notice("u2", 40 * MS)
        self.answer("Z", "u2", turn=2, samples=9_600)

    def control_outage(
        self,
        parents: Iterable[Anchor],
        gap: int,
        *,
        in_flight: str = "deliver",
        unit: str,
        required: bool = False,
    ) -> str:
        dropped = self.drop("control", parents, in_flight=in_flight, unit=unit, required=required)
        self.connect("control", [(dropped, gap)], unit=unit, admitted=True)
        return dropped

    # -- result -----------------------------------------------------------------------------

    def finish(self, genome: dict[str, Any]) -> dict[str, Any]:
        speakers = {k: SPEAKERS[k] for k in SPEAKERS if k in self.used_speakers}
        case: dict[str, Any] = {
            "schema_version": 1,
            "case_id": "",
            "scenario": self.spec["id"],
            "stratum": self.spec["stratum"],
            "profile": self.spec["profiles"][0],
            "settings": self.settings,
            "media": {
                "recipe": "agentsim-ramp-v1",
                "items": self.items,
                "speakers": speakers,
                "utterances": self.utts,
            },
            "graph": self.nodes,
            "ties": list(genome["ties"]),
            "tie_seed": genome["tie_seed"],
            "assertions": {"rules": list(self.spec["rules"]), "goal": list(self.spec["goal"])},
            "genome": genome,
            "notes": self.notes,
        }
        check_graph(case)
        case["case_id"] = case_id(case)
        return case


def case_id(case: dict[str, Any]) -> str:
    """Identity of the stimulus: settings, media, graph and tie inputs, but not its history."""
    body = {k: case[k] for k in ("schema_version", "profile", "settings", "media", "graph", "ties", "tie_seed")}
    return digest(body)[:24]


def check_graph(case: dict[str, Any]) -> None:
    """Acyclic, no dangling node anchors, unique keys, non-negative windows and legal faults."""
    keys = [n["key"] for n in case["graph"]]
    if len(set(keys)) != len(keys):
        raise CompileError("duplicate node key")
    known = set(keys)
    order: dict[str, int] = {k: i for i, k in enumerate(keys)}
    edges: dict[str, list[str]] = {}
    for n in case["graph"]:
        if n["earliest_us"] < 0:
            raise CompileError(f"{n['key']} starts before time zero")
        if n["latest_us"] is not None and n["latest_us"] < n["earliest_us"]:
            raise CompileError(f"{n['key']} has an empty window")
        for anchor, offset in n["parents"]:
            if offset < 0:
                raise CompileError(f"{n['key']} is scheduled before its anchor {anchor}")
            if anchor.startswith("node:"):
                parent = anchor[5:]
                if parent not in known:
                    raise CompileError(f"{n['key']} follows missing node {parent}")
                edges.setdefault(parent, []).append(n["key"])
        if n["kind"].startswith("fault."):
            check_fault(n["kind"], n["payload"])
    indegree = dict.fromkeys(keys, 0)
    for children in edges.values():
        for child in children:
            indegree[child] += 1
    ready = [k for k in keys if indegree[k] == 0]
    seen = 0
    while ready:
        node = ready.pop()
        seen += 1
        for child in edges.get(node, ()):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if seen != len(order):
        raise CompileError("the graph has a cycle")


# -- scenario shapes -----------------------------------------------------------------------------

Shape = Callable[[Builder, dict[str, Any]], None]
SHAPES: dict[str, Shape] = {}


def shape(name: str) -> Callable[[Shape], Shape]:
    def register(fn: Shape) -> Shape:
        SHAPES[name] = fn
        return fn

    return register


@shape("S00")
def _s00(b: Builder, p: dict[str, Any]) -> None:
    """Eleven chunks are staged. The twelfth would fill the block, and speech is noticed just then."""
    b.settings["pace_ms"] = p["pace_ms"]
    b.settings["link"]["audio_in_us"] = 0
    b.handshake()
    lead = 12 if p["preroll"] else 0
    b.items["X"] = {
        "band": 0,
        "response": "r1",
        "turn": 0,
        "gen": 1,
        "samples": 480 * (lead + 11 + p["final"]),
        "viable": False,
    }

    def chunk(k: int, parents: list[Anchor], late: bool = False) -> str:
        payload = {"gen": 1, "item": "X", "start": 480 * k, "samples": 480, "late": late}
        return b.node(f"X.{k}", "model.audio", payload, parents, unit="turn:X/audio")

    for k in range(lead):  # one complete block that is still playing when speech starts
        chunk(k, [("model.connected:1", X_AT - 60 * MS + k * 5 * MS)])
    for k in range(11):
        eleventh = chunk(lead + k, [("model.connected:1", X_AT + k * 20 * MS)])
    b.speech("u1", "h1", [("model.connected:1", X_AT + 180 * MS)], 500 * MS, turn=1, required=True)
    next(n for n in b.nodes if n["key"] == "u1.0")["parents"].append([eleventh, 0])
    noticed = b.notice("u1", 20 * MS)
    if p["final"] and p["order"] == "audio_first":
        twelfth = chunk(lead + 11, [(eleventh, 20 * MS)])
        next(n for n in b.nodes if n["key"] == "u1.notice")["parents"].append([twelfth, 0])
    elif p["final"]:
        chunk(lead + 11, [(noticed, 0)], late=True)
    b.reply("Y", [("node:u1.end", 100 * MS), (noticed, 0)], 7_200, turn=1, speedup=4, viable=True)


@shape("S01")
def _s01(b: Builder, p: dict[str, Any]) -> None:
    b.settings["platform"] = p["platform"]
    b.handshake()
    b.start_x(speedup=p["speedup"])
    b.interrupt_playing(p["cut_us"], p["notice_us"])
    b.answer("Y", "u1", turn=1)


@shape("S02")
def _s02(b: Builder, p: dict[str, Any]) -> None:
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.handshake()
    b.start_x(speedup=p["speedup"])
    b.speech("u1", "h1", [("model.connected:1", X_AT + p["lead_us"])], 500 * MS, turn=1, required=True)
    b.notice("u1", b.notice_lag(p["notice_us"]))
    b.answer("Y", "u1", turn=1)


@shape("S03")
def _s03(b: Builder, p: dict[str, Any]) -> None:
    b.settings["platform"] = p["platform"]
    b.handshake()
    b.start_x()
    b.speech("u1", "h1", [("render.start:X", 100 * MS)], 500 * MS, turn=1, required=True)
    gap = 20 * MS
    last = p["late_first_us"] + (p["late_count"] - 1) * gap
    noticed = b.notice("u1", 40 * MS, done_after=last + gap)
    for k in range(p["late_count"]):
        b.node(
            f"X.late{k}",
            "model.audio",
            {
                "gen": 1,
                "item": "X",
                "start": 28_800 + k * p["late_samples"],
                "samples": p["late_samples"],
                "late": True,
            },
            [(noticed, p["late_first_us"] + k * gap)],
            unit="turn:X/late",
        )
    b.answer("Y", "u1", turn=1)


@shape("S04")
def _s04(b: Builder, p: dict[str, Any]) -> None:
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.handshake()
    block = p["chunk_ms"] * MODEL_HZ // 1000
    samples = b.x_samples(block + p["threshold"])
    b.reply("X", [("model.connected:1", X_AT)], samples, turn=0, done=False)
    chunks = -(-samples // 480)
    b.noticed_at("u1", "model.connected:1", X_AT + (chunks - 1) * 20 * MS + p["gap_us"], 40 * MS)
    b.answer("Y", "u1", turn=1)


@shape("S05")
def _s05(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.start_x(speedup=2)
    b.interrupt_playing(p["cut_us"], p["notice_us"], duration=300 * MS)
    b.speech("u1b", "h2", [("node:u1.begin", p["overlap_us"])], 300 * MS, turn=1)
    b.notice("u1b", b.notice_lag(p["notice_us"]))
    b.reply(
        "Y",
        [("node:u1.end", 200 * MS), ("node:u1b.end", 200 * MS), ("node:u1.notice", 0)],
        14_400,
        turn=1,
        viable=True,
    )


@shape("S06")
def _s06(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.start_x(speedup=2)
    b.speech(
        "u1",
        "h1",
        [("render.start:X", p["cut_us"])],
        p["short_us"],
        turn=1,
        intent=p["intent"],
        required=True,
    )
    if p["signalled"]:
        b.notice("u1", p["notice_us"])
        b.answer("Y", "u1", turn=1)


@shape("S07")
def _s07(b: Builder, p: dict[str, Any]) -> None:
    b.settings["platform"] = p["platform"]
    b.handshake()
    b.start_x(speedup=2)
    b.interrupt_playing(p["cut_us"], 40 * MS, duration=300 * MS)
    b.answer("Y", "u1", p["reply_lag_us"], turn=1, speedup=2)
    b.second(p["second_us"])


@shape("S08")
def _s08(b: Builder, p: dict[str, Any]) -> None:
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.handshake()
    block = p["chunk_ms"] * MODEL_HZ // 1000
    samples = b.x_samples(p["blocks"] * block + p["threshold"])
    last = b.reply(
        "X",
        [("model.connected:1", X_AT)],
        samples,
        turn=0,
        delta=p["delta_samples"],
        speedup=p["speedup"],
        done=False,
    )
    b.speech("u1", "h1", [(last, 0)], 300 * MS, turn=1, required=True)
    b.notice("u1", b.notice_lag(1 * MS))
    b.answer("Y", "u1", turn=1, samples=min(48_000, block + 480), speedup=2, delta=1440)


@shape("S09")
def _s09(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.start_x(speedup=2)
    b.node(
        "slow",
        "fault.send_delay",
        {
            "channel": "control",
            "command": p["slow_command"],
            "nth": p["slow_nth"],
            "delay_us": p["slow_us"],
            "mode": p["slow_mode"],
        },
        [("node:X.0", 0)],
        unit="fault:slow",
    )
    b.interrupt_playing(p["cut_us"], 40 * MS)
    b.answer("Y", "u1", turn=1)


@shape("S10")
def _s10(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.jitter(p["jit_us"], p["stall_us"], p["jit_seed"])
    b.start_x(speedup=2)
    b.interrupt_playing(p["cut_us"], 40 * MS)
    b.answer("Y", "u1", turn=1)


@shape("S11")
def _s11(b: Builder, p: dict[str, Any]) -> None:
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.settings["pace_ms"] = p["pace_ms"]
    b.handshake()
    b.start_x(speedup=p["speedup"], delta=1440, done=False)
    b.interrupt_playing(p["cut_us"], p["notice_us"])
    lag = b.notice_lag(p["notice_us"])
    for k in range(p["burst"]):
        # These chunks reach the client in the same instant as the provider's notice.
        b.node(
            f"X.burst{k}",
            "model.audio",
            {"gen": 1, "item": "X", "start": 28_800 + k * 1440, "samples": 1440, "late": False},
            [("model.input.first:u1", lag), ("node:X.0", 0)],
            unit="turn:X/burst",
        )
    b.answer("Y", "u1", turn=1)


@shape("S24")
def _s24(b: Builder, p: dict[str, Any]) -> None:
    """Speech is placed on the provider's clock, so every setting meets the same incident."""
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.settings["pace_ms"] = p["pace_ms"]
    b.handshake()
    b.start_x(speedup=p["speedup"], delta=p["delta_samples"])
    b.speech("u1", "h1", [("model.connected:1", X_AT + p["cut_us"])], 500 * MS, turn=1, required=True)
    b.notice("u1", p["notice_us"])
    b.answer("Y", "u1", turn=1)


@shape("S12")
def _s12(b: Builder, p: dict[str, Any]) -> None:
    b.settings["peer"]["on_disconnect"] = p["keeps"]
    b.handshake()
    b.start_x(speedup=2)
    b.interrupt_playing(p["cut_us"], 40 * MS)
    handled = b.input_lag() + 40 * MS
    b.control_outage(
        [("node:u1.begin", handled + p["drop_us"])],
        p["reconnect_us"],
        in_flight=p["in_flight"],
        unit="fault:outage",
        required=True,
    )
    b.reply(
        "Y",
        [("node:u1.end", 200 * MS), ("node:u1.notice", 0), ("node:ready.c2", 100 * MS)],
        14_400,
        turn=1,
        viable=True,
    )


@shape("S13")
def _s13(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    samples = b.x_samples(p["stage_samples"])
    b.reply("X", [("model.connected:1", X_AT)], samples, turn=0, done=False)
    staged = X_AT + (-(-samples // 480) - 1) * 20 * MS
    lost = staged + p["drop_after_us"]
    b.control_outage([("model.connected:1", lost)], p["reconnect_us"], unit="fault:outage", required=True)
    ending = max(staged + 1, lost + p["notice_after_us"])
    after: list[Anchor] = [("node:ready.c2", 300 * MS)]
    if p["ending"] == "interrupted":
        b.noticed_at("u1", "model.connected:1", ending, 40 * MS)
        after += [("node:u1.end", 200 * MS), ("node:u1.notice", 0)]
    else:
        b.node(
            "X.done",
            "model.done",
            {"gen": 1, "item": "X"},
            [("model.connected:1", ending)],
            unit="turn:X/done",
        )
        after += [("node:X.done", 0)]
    b.reply("Y", after, 14_400, turn=1, viable=True)


@shape("S14")
def _s14(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.start_x(speedup=2)
    if p["close_us"]:
        b.node("slow_close", "fault.close", {"gen": 1, "delay_us": p["close_us"]}, unit="fault:close")
    first, second = ("control", "audio") if p["end_order"] == "control_first" else ("audio", "control")
    end = [("node:X.0", p["end_at_us"])]
    b.drop(first, end, code=1000, unit="fault:end", required=True)
    last = b.drop(second, [("node:X.0", p["end_at_us"] + p["end_gap_us"])], code=1000, unit="fault:end", required=True)
    if p["provider_end"] != "none":
        when = max(0, p["end_at_us"] - 5 * MS) if p["provider_end"] == "before" else p["end_at_us"] + p["end_gap_us"]
        b.node("lost", "model.lost", {"gen": 1, "mode": "error"}, [("node:X.0", when)], unit="fault:provider")
    if p["reopen_us"] >= 0:
        b.connect("control", [(last, p["reopen_us"])], unit="reopen", admitted=True)
        b.connect("audio", [(last, p["reopen_us"] + 1 * MS)], unit="reopen")
        b.reply("Y", [("model.connected:2", X_AT)], 9_600, turn=1, gen=2, viable=True)


@shape("S18")
def _s18(b: Builder, p: dict[str, Any]) -> None:
    where, offset = p["where"], p["cancel_us"]
    b.handshake()
    b.start_x(speedup=2, delta=1440)

    def cancel(role: str, epoch: int, parents: list[Anchor]) -> str:
        return b.node(
            "cancel",
            "fault.cancel",
            {"role": role, "epoch": epoch},
            parents,
            unit="fault:cancel",
            required=True,
        )

    if where == "bind":
        b.node(
            "slow_connect",
            "fault.connect",
            {"attempt": 1, "delay_us": 100 * MS, "error": None},
            unit="fault:connect",
        )
        cancelled = cancel("handler.control", 1, [("text:ready.c1", offset)])
        b.connect("control", [(cancelled, 200 * MS)], unit="reopen", admitted=True)
    elif where in ("receive_control", "receive_audio"):
        channel = where.removeprefix("receive_")
        cancelled = cancel(f"handler.{channel}", 1, [("node:X.0", 100 * MS + offset)])
        b.connect(channel, [(cancelled, 200 * MS)], unit="reopen", admitted=channel == "control")
    elif where == "send":
        b.node(
            "slow",
            "fault.send_delay",
            {"channel": "control", "command": "sendaudio", "nth": 1, "delay_us": 200 * MS, "mode": "return"},
            unit="fault:slow",
        )
        cancelled = cancel("pump", 1, [("render.start:X", offset)])
    elif where == "pace":
        b.settings["pace_ms"] = 200
        cancelled = cancel("pump", 1, [("render.start:X", offset)])
    elif where == "queue":
        cancelled = cancel("pump", 1, [("node:X.done", 50 * MS + offset)])
    else:
        b.node("slow_close", "fault.close", {"gen": 1, "delay_us": 200 * MS}, unit="fault:close")
        # Whoever disconnects last closes the session, so the order must be fixed for the
        # cancellation to land on that wait.
        first = b.drop("control", [("node:X.0", 100 * MS)], code=1000, unit="fault:end")
        last = b.drop("audio", [(first, 1 * MS)], code=1000, unit="fault:end")
        cancelled = cancel("handler.audio", 1, [(last, 1 * MS + offset)])
        b.connect("control", [(cancelled, 300 * MS)], unit="reopen", admitted=True)
        b.connect("audio", [(cancelled, 301 * MS)], unit="reopen")
    b.speech("u1", "h1", [(cancelled, 500 * MS)], 300 * MS, turn=1, intent="turn")
    for gen in (1, 2):
        # Whichever session hears the participant answers; the other branch stays unreleased.
        b.session_answer(f"Y{gen}", gen)


@shape("S21")
def _s21(b: Builder, p: dict[str, Any]) -> None:
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.handshake()
    b.start_x(speedup=4, delta=p["delta_samples"])
    if p["close_us"]:
        b.node("slow_close", "fault.close", {"gen": 1, "delay_us": p["close_us"]}, unit="fault:close")
    failure = p["failure"]
    if failure.startswith("lost_"):
        b.node(
            "lost",
            "model.lost",
            {"gen": 1, "mode": failure.removeprefix("lost_")},
            [("node:X.0", p["fail_us"])],
            unit="fault:provider",
            required=True,
        )
    else:
        b.node(
            "ingest",
            "fault.ingest",
            {"gen": 1, "nth": 1, "error": failure},
            unit="fault:provider",
            required=True,
        )
    b.speech("u1", "h1", [("node:X.0", p["fail_us"])], 500 * MS, turn=1, intent="turn", required=True)
    for gen in (1, 2):
        b.session_answer(f"Y{gen}", gen)


@shape("S23")
def _s23(b: Builder, p: dict[str, Any]) -> None:
    b.node(
        "start_fault",
        "fault.connect",
        {"attempt": 1, "delay_us": p["connect_us"], "error": p["error"]},
        unit="fault:connect",
        required=True,
    )
    b.handshake(p["open_order"])
    first = "audio" if p["open_order"] == "audio_first" else "control"
    dropped = b.drop(first, [("node:admit", p["connect_us"] + p["retry_us"])], code=1006, unit="retry", required=True)
    b.connect(first, [(dropped, 20 * MS)], unit="retry", admitted=first == "control")
    b.speech("u1", "h1", [(f"node:ready.{first[0]}2", 200 * MS)], 300 * MS, turn=1, intent="turn")
    b.session_answer("Y1", 1)


@shape("S15")
def _s15(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    last = b.reply(
        "X", [("model.connected:1", X_AT)], b.x_samples(p["tool_after"] * 480), turn=0, speedup=2, done=False
    )
    b.tool("t1", [(last, 1 * MS)], p["hold_us"], after_item="X")
    if p["calls"] == 2:
        # Two calls in one response: the second is already on its way while the first runs.
        b.tool("t2", [("node:t1", 1 * MS)], p["hold_us"], after_item="X")
    started = X_AT + _span(b, "X") + 1 * MS
    noticed = started + max(0, p["hold_us"] - p["finish_us"])
    b.speech(
        "u1",
        "h1",
        [("model.connected:1", noticed - b.input_lag() - 40 * MS)],
        300 * MS,
        turn=1,
        required=True,
    )
    b.notice("u1", b.notice_lag(40 * MS))
    b.reply(
        "Y",
        [("node:u1.end", 200 * MS), ("node:u1.notice", 0), (f"tool.output:t{p['calls']}", 50 * MS)],
        14_400,
        turn=1,
        viable=True,
    )


def _span(b: Builder, item: str) -> int:
    """Time from an item's first chunk to its last."""
    offsets = [n["parents"][0][1] for n in b.nodes if n["key"].startswith(f"{item}.") and n["key"] != f"{item}.0"]
    return max(offsets, default=0)


@shape("S16")
def _s16(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.start_x(speedup=2)
    speaker, intent = {
        "person": ("h1", "interrupt"),
        "self": ("bot", "echo"),
        "configured": ("ignored", "echo"),
        "substring": ("h3", "interrupt"),
    }[p["who"]]
    b.speech("u1", speaker, [("render.start:X", p["cut_us"])], 300 * MS, turn=1, intent=intent, required=True)
    b.notice("u1", 40 * MS)
    b.answer("Y", "u1", turn=1)


@shape("S17")
def _s17(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.tool("t1", [("model.connected:1", X_AT)], p["hold_us"], decision="book-room")
    b.node("lost", "model.lost", {"gen": 1, "mode": "error"}, [("tool.output:t1", 1 * MS)], unit="fault:provider")
    b.speech("u1", "h1", [("node:lost", 100 * MS)], 300 * MS, turn=1, intent="turn", required=True)
    decision = "book-room" if p["repeat"] else "send-notes"
    b.tool("t2", [("model.connected:2", 100 * MS)], p["hold_us"], decision=decision, gen=2)


@shape("S19")
def _s19(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    wire = p["wire"]
    formats = {
        "01": [("01", 48_000)],
        "04-24": [("04", 24_000)],
        "04-32": [("04", 32_000)],
        "switch": [("01", 48_000), ("04", 24_000)],
        "legacy": [("legacy", 48_000)],
    }[wire]
    for k, (layout, hz) in enumerate(formats, 1):
        b.speech(
            f"u{k}",
            "h1",
            [("model.connected:1", X_AT + (k - 1) * 600 * MS)],
            300 * MS,
            turn=k,
            intent="turn",
            wire=layout,
            hz=hz,
            required=True,
        )


@shape("S20")
def _s20(b: Builder, p: dict[str, Any]) -> None:
    b.settings["platform"] = p["platform"]
    admit = 600 * MS
    b.handshake(admit_at=admit)
    b.reply("X", [("model.connected:1", 0)], 14_400, turn=0, speedup=4, at=admit + p["offset_us"])
    b.reply("Y", [("node:admit", 900 * MS)], 9_600, turn=1, speedup=2, viable=True)


@shape("S22")
def _s22(b: Builder, p: dict[str, Any]) -> None:
    b.settings["chunk_ms"] = p["chunk_ms"]
    b.settings["peer"]["start_buffer_us"] = p["start_buffer_us"]
    b.handshake()
    b.start_x(speedup=p["speedup"])
    # The provider's speech-started event is placed directly, so the estimate is isolated.
    b.speech("u1", "h1", [("node:X.0", p["interrupt_us"])], 300 * MS, turn=1, required=True)
    b.node(
        "u1.notice",
        "model.recognize",
        {"gen": 1, "utt": "u1", "mode": "open", "done_after_us": 20 * MS},
        [("node:u1.begin", 0)],
        unit="turn:u1/notice",
    )


@shape("C01")
def _c01(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.reply("Y", [("model.connected:1", X_AT)], 28_800, turn=0, viable=True)


@shape("C02")
def _c02(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.speech("u1", "h1", [("model.connected:1", X_AT)], 300 * MS, turn=1, intent="turn")
    b.notice("u1", 40 * MS)
    b.answer("Y", "u1", turn=1)


@shape("C03")
def _c03(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()


@shape("C04")
def _c04(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.reply("Y", [("model.connected:1", X_AT)], p["x_samples"], turn=0, viable=True)


@shape("C05")
def _c05(b: Builder, p: dict[str, Any]) -> None:
    b.connect("audio")
    b.node("admit", "meeting.admit", {}, at=60 * MS, unit="call", required=True)
    b.start_x()
    b.speech("u1", "h1", [("node:X.0", 300 * MS)], 300 * MS, turn=1)
    b.notice("u1", 40 * MS)


@shape("C06")
def _c06(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.reply("X", [("model.connected:1", X_AT)], 14_400, turn=0, viable=True)
    b.reply("Y", [("node:X.done", 100 * MS)], 14_400, turn=1, viable=True)


@shape("C07")
def _c07(b: Builder, p: dict[str, Any]) -> None:
    b.handshake()
    b.reply("X", [("model.connected:1", X_AT)], 11_520, turn=0, viable=True)
    b.control_outage([("node:X.done", 900 * MS)], 200 * MS, unit="fault:outage", required=True)
    b.reply("Y", [("node:ready.c2", 300 * MS)], 14_400, turn=1, viable=True)


def compile_case(
    genome: dict[str, Any], catalog: dict[str, dict[str, Any]], base: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the graph for one genome. The same genome always yields the same bytes."""
    spec = catalog.get(genome["scenario"])
    if spec is None or genome["scenario"] not in SHAPES:
        raise CompileError(f"unknown scenario {genome['scenario']!r}")
    allowed = set(spec["features"])
    extra = [f for f in genome["features"] if f not in allowed]
    if extra:
        raise CompileError(f"{spec['id']} does not support {', '.join(extra)}")
    if sum(f in EPISODES for f in genome["features"]) > MAX_EPISODES:
        raise CompileError(f"more than {MAX_EPISODES} optional episodes")
    builder = Builder(genome, spec, base or default_settings())
    SHAPES[spec["id"]](builder, builder.p)
    builder.apply_features()
    return builder.finish(genome)


def plain_genome(
    scenario: str, params: dict[str, Any] | None = None, features: Sequence[str] = (), seed: int = 0
) -> dict[str, Any]:
    return {
        "scenario": scenario,
        "params": dict(params or {}),
        "features": sorted(features),
        "ties": [],
        "tie_seed": f"{seed:032x}",
    }


def load_catalog(directory: Any) -> dict[str, dict[str, Any]]:
    """Every scenario document in a directory, keyed by id."""
    from pathlib import Path

    from agentsim.wire import loads

    catalog: dict[str, dict[str, Any]] = {}
    for path in sorted(Path(directory).glob("*.json")):
        document = loads(path.read_bytes())
        for spec in document["scenarios"]:
            if spec["id"] in catalog:
                raise CompileError(f"scenario {spec['id']} is defined twice")
            catalog[spec["id"]] = {**spec, "group": document["group"]}
    return catalog
