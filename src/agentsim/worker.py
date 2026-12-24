"""One isolated, sequential worker: it owns the target and runs one case at a time.

The controller half (:class:`WorkerClient`) starts a child under the target's own
interpreter with an environment built from nothing, and talks to it over length-framed
JSON. The child half imports the pinned bridge once, then builds a fresh loop, bridge,
peers, model and playback model for every case.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import importlib.util
import json
import logging
import os
import platform as host
import select
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from agentsim.evidence.trace import TraceBuffer, TraceFull
from agentsim.runtime.clock import ClockError, VirtualClock, VirtualLoop
from agentsim.runtime.guards import Guard, IsolationError, clean_environment, network_namespace_prefix
from agentsim.runtime.randomness import Stream
from agentsim.runtime.schedule import ChoiceTape, ScheduleError, Scheduler
from agentsim.runtime.tasks import GateBoard, QuietError, TaskBook, TaskInfo
from agentsim.wire import MAX_FRAME_BYTES, WireError, loads, read_frame, write_frame
from agentsim.world.faults import FaultBoard, check_fault
from agentsim.world.pcm import (
    HUMAN_OFFSET,
    SILENCE,
    content_runs,
    frame_01,
    frame_04,
    human_pcm,
    legacy_chunk,
)
from agentsim.world.platform import Platform

BOT = "b1"
INTERNAL_KINDS = frozenset(
    {
        "speech.begin",
        "speech.end",
        "pcm.capture",
        "meeting.admit",
        "socket.text",
        "fault.send_delay",
        "fault.connect",
        "fault.close",
        "fault.ingest",
    }
)
MODEL_KINDS = frozenset({"model.audio", "model.done", "model.recognize", "model.interrupt", "model.tool", "model.lost"})


class CaseError(RuntimeError):
    """The case is inconsistent with itself."""


class CaseRun:
    """Everything belonging to one execution of one case."""

    def __init__(
        self,
        target: Any,
        case: dict[str, Any],
        *,
        observe: bool = True,
        recorded: list[dict[str, Any]] | None = None,
        mutant: Any = None,
        log_probe: Any = None,
    ) -> None:
        from agentsim.bridge.observe import Observer

        self.target = target
        self.case = case
        self.bot = BOT
        self.settings = case["settings"]
        self.link = self.settings["link"]
        self.items: dict[str, dict[str, Any]] = case["media"]["items"]
        self.speakers: dict[str, dict[str, Any]] = case["media"]["speakers"]
        self.utterances: dict[str, dict[str, Any]] = case["media"]["utterances"]
        self._item_by_band = {info["band"]: name for name, info in self.items.items()}
        self._speaker_by_band = {info["band"]: name for name, info in self.speakers.items()}
        limits = self.settings["limits"]
        self.limits = limits
        self.clock = VirtualClock()
        self.trace = TraceBuffer(self.now_us, self.bot, int(limits["records"]))
        tape = ChoiceTape(case["ties"], Stream(int(case["tie_seed"], 16), "ties"), recorded)
        self.tape = tape
        self.sched = Scheduler(self.now_us, tape)
        self.faults = FaultBoard()
        self.platform = Platform(self, self.settings["platform"], self.settings["peer"])
        self.observer = Observer(self, observe)
        self.mutant = mutant
        self.log_probe = log_probe
        self.peers: dict[tuple[str, int], Any] = {}
        self._peer_by_ws: dict[int, Any] = {}
        self.models: dict[int, Any] = {}
        self._attempts = 0
        self._generations = 0
        self._messages = 0
        self._last_out: dict[str, int] = {}
        self._in_flight: dict[tuple[str, int], list[Any]] = {}
        self._queues: list[tuple[Any, str]] = []
        self._anchor_record: dict[str, int] = {}
        self._suppressed: dict[tuple[str, str, str], int] = {}
        self._link_index: dict[str, int] = {}
        self.termination = "complete"
        self.commands: list[list[Any]] = []
        self.turns = 0
        self.failure: BaseException | None = None

    # -- services the adapters use ------------------------------------------------

    def now_us(self) -> int:
        return self.clock.now_us

    def record(self, kind: str, origin: str, payload: dict[str, Any], **fields: Any) -> int:
        return self.trace.add(kind, origin, payload, **fields)

    def observe(self, anchor: str, record: int = 0) -> None:
        if anchor not in self._anchor_record:
            self._anchor_record[anchor] = record or len(self.trace.rows)
        self.sched.observe(anchor)

    def internal(self, key: str, t_us: int, run: Callable[[], None]) -> None:
        self.sched.add(key, "internal", t_us, run, internal=True)

    def task_name(self) -> str | None:
        info = self.tasks.current()
        return info.name if info is not None and info.role != "driver" else None

    def helper_record(self, task: str | None) -> int:
        return self.observer.current_helper(task)

    def timed_gate(self, cause: str, delay_us: int, key: str) -> tuple[Any, Any]:
        waiter = self.gates.future(cause)
        item = self.sched.add(f"gate:{key}", "gate", self.now_us() + delay_us, lambda: self.gates.open(waiter))
        return waiter, item

    def next_message(self) -> int:
        self._messages += 1
        return self._messages

    def label_runs(self, runs: list[list[int]]) -> list[list[Any]]:
        out: list[list[Any]] = []
        for code, count, position in runs:
            if code == SILENCE:
                label = "~"
            elif code >= HUMAN_OFFSET:
                label = "@" + self._speaker_by_band.get(code - HUMAN_OFFSET, "?")
            else:
                label = self._item_by_band.get(code, "?")
            out.append([label, count, position])
        return out

    def peer_fields(self, ws: Any) -> dict[str, Any]:
        peer = self._peer_by_ws.get(id(ws))
        return {"channel": peer.channel, "epoch": peer.epoch} if peer is not None else {}

    def registered_epoch(self, channel: str) -> int | None:
        registry = self.bridge.control_ws if channel == "control" else self.bridge.audio_ws
        peer = self._peer_by_ws.get(id(registry.get(self.bot)))
        return peer.epoch if peer is not None else None

    def live_generation(self) -> int | None:
        session = self.bridge.sessions.get(self.bot)
        if session is None:
            return None
        return next((model.gen for made, model in self._sessions_made if made is session), None)

    def pump_generation(self) -> int | None:
        info = self.tasks.current()
        if info is not None and info.role == "pump":
            return int(info.detail["gen"])
        return self.live_generation()

    def model_connected(self, model: Any) -> int:
        self._generations += 1
        self.models[self._generations] = model
        return self._generations

    def watch_queue(self, queue: Any, model: Any) -> None:
        self._queues.append((queue, f"sdk.queue:{model.attempt}"))

    def faults_send(self, channel: str, command: str) -> tuple[int, str | None, str]:
        delay, key = self.faults.send_delay(channel, command)
        mode = next((e.get("mode", "return") for e in self.faults._sends if e["key"] == key), "return")
        return delay, key, mode

    def _why(self, fut: Any) -> str | None:
        for queue, cause in self._queues:
            if fut in queue._getters:
                return cause
        for bot, lock in self.bridge._locks.items():
            if lock._waiters and fut in lock._waiters:
                return f"bridge.lock:{bot}"
        return None

    # -- timers ---------------------------------------------------------------------

    def _arm_timer(self, when_us: int, handle: Any) -> None:
        for arg in handle._args or ():
            if isinstance(arg, asyncio.Future):
                self.gates.adopt(arg, "timer")
        task = self.task_name()
        i = self.record("timer.arm", "bridge", {"until_us": when_us}, task=task)
        # Numbered separately from the records, so recorded choices read the same with probes off.
        self._armed += 1
        name = f"timer:{self._armed}"
        self._timers[id(handle)] = self.sched.add(name, "timer", when_us, lambda: self._fire_timer(handle, i))

    def _fire_timer(self, handle: Any, armed: int) -> None:
        self._timers.pop(id(handle), None)
        if self.loop.fire(handle):
            self.record("timer.fire", "bridge", {}, parents=[armed])

    def _cancel_timer(self, handle: Any) -> None:
        item = self._timers.pop(id(handle), None)
        if item is not None and not item.done:
            self.sched.cancel(item)

    # -- model side -------------------------------------------------------------------

    def suppress(self, node: dict[str, Any], reason: str, gen: int | None, parents: list[int]) -> None:
        what = node["kind"]
        subject = str(node["payload"].get("item") or node["payload"].get("utt") or "")
        key = (what, subject, reason)
        count = self._suppressed.get(key, 0)
        self._suppressed[key] = count + 1
        if count == 0:
            self.record(
                "model.suppress",
                "model",
                {"what": what, "reason": reason},
                generation=gen,
                parents=parents,
                item=node["payload"].get("item"),
            )

    def schedule_cancel_done(self, model: Any, item: str, after_us: int) -> None:
        node = {
            "key": f"cancel.done:{item}",
            "kind": "model.done",
            "payload": {"item": item, "cancel": True, "gen": model.gen},
        }
        parents = [len(self.trace.rows)]
        sent_us = self.now_us() + after_us
        self.sched.add(
            node["key"],  # type: ignore[arg-type]
            "model.done",
            sent_us,
            lambda: model.arrive(node, parents),
            stream=f"model.{model.gen}",
            # Sent then, not now: audio the provider still sends in between goes first.
            commit_us=sent_us,
            tie_group=item,
        )

    def model_input(self, model: Any, audio: bytes, task: str | None) -> None:
        info = self.tasks.current()
        frame = None
        if info is not None and info.role == "handler.audio":
            frame = self.peers[("audio", info.detail["epoch"])].current_frame
        payload: dict[str, Any] = {
            "samples": len(audio) // 2,
            "content": self.label_runs(content_runs(audio)),
            "utt": frame["utt"] if frame else None,
            "frame": frame["key"] if frame else None,
        }
        i = self.record(
            "model.input",
            "bridge",
            payload,
            generation=model.gen,
            parents=[frame["record"]] if frame else [],
            task=task,
        )
        if frame and frame["utt"]:
            self.observe(f"model.input.first:{frame['utt']}", i)
            self.observe(f"model.input.first:{frame['utt']}:{model.gen}", i)

    # -- platform side ---------------------------------------------------------------

    def _delay(self, leg: str) -> int:
        """Base latency of a leg plus this message's own jitter, if the case scripts any."""
        tape = self.link["jitter"].get(leg, [])
        index = self._link_index.get(leg, 0)
        self._link_index[leg] = index + 1
        extra = tape[index % len(tape)] if tape else 0
        return int(self.link[f"{leg}_us"]) + int(extra)

    def commit_outbound(
        self, peer: Any, msg: int, body: dict[str, Any], meta: dict[str, Any], attempt: int, extra: int
    ) -> None:
        self.commands.append([self.now_us(), peer.epoch, msg, self.trace.rows[attempt - 1][15]])
        if peer.channel != "control":
            return
        stream = f"control.out.{peer.epoch}"
        due = max(self.now_us() + self._delay("control_out") + extra, self._last_out.get(stream, 0))
        self._last_out[stream] = due
        flight = self._in_flight.setdefault((peer.channel, peer.epoch), [])

        def deliver() -> None:
            flight[:] = [f for f in flight if f[0] != msg]
            item.done = True
            i = self.record(
                "peer.deliver",
                "platform",
                {"msg": msg, "command": body.get("command")},
                parents=[attempt],
                **peer.where("out"),
            )
            self.platform.deliver(msg, body, meta, i)

        item = self.sched.add(f"deliver:{msg}", "internal", due, deliver, internal=True)
        flight.append((msg, item, attempt, deliver))

    def app_closed(self, peer: Any, code: int) -> None:
        if peer.channel == "control":
            self.platform.control_lost(len(self.trace.rows))

    def platform_text(self, body: dict[str, Any], label: str) -> None:
        peer = self._open_peer("control")
        if peer is not None:
            self._send_text(peer, {**body, "bot_id": self.bot}, label)

    def _open_peer(self, channel: str) -> Any:
        live = [p for (c, _e), p in self.peers.items() if c == channel and p.open]
        return live[-1] if live else None

    def _send_text(self, peer: Any, body: dict[str, Any], label: str) -> None:
        text = json.dumps(body)

        def deliver() -> None:
            peer.in_seq += 1
            i = self.record(
                "socket.text",
                "platform",
                {"command": body.get("command") or body.get("type"), "unread": peer.app_done},
                **peer.where("in", peer.in_seq),
            )
            self.observe(f"text:{label}", i)
            peer.push({"type": "websocket.receive", "text": text})

        self.sched.add(
            f"text:{label}",
            "socket.text",
            self.now_us() + self._delay("control_in" if peer.channel == "control" else "audio_in"),
            deliver,
            stream=f"{peer.channel}.in.{peer.epoch}",
        )

    # -- scripted nodes ------------------------------------------------------------------

    def _load_graph(self) -> None:
        seen: set[str] = set()
        for node in self.case["graph"]:
            if node["key"] in seen:
                raise CaseError(f"duplicate node {node['key']}")
            seen.add(node["key"])
            if node["kind"].startswith("fault."):
                check_fault(node["kind"], node["payload"])
            self.sched.wait(
                node["key"],
                node["earliest_us"],
                node["parents"],
                lambda t, n=node: self._node_ready(n, t),  # type: ignore[misc]
            )

    def _node_ready(self, node: dict[str, Any], t_us: int) -> None:
        kind = node["kind"]
        latest = node["latest_us"]
        if latest is not None and t_us > latest:
            raise CaseError(f"{node['key']} became ready at {t_us}, after its window closed at {latest}")
        if kind in INTERNAL_KINDS:
            self.sched.add(node["key"], kind, t_us, lambda: self._internal_node(node), internal=True)
        elif kind in MODEL_KINDS:
            subject = node["payload"].get("item") or node["payload"].get("utt") or node["payload"].get("call")
            self.sched.add(
                node["key"],
                kind,
                t_us + int(node["payload"].get("link_us", 0)),
                lambda: self._model_node(node),
                stream=f"model.{node['payload']['gen']}",
                commit_us=t_us,
                tie_group=str(subject or node["key"]),
            )
        else:
            self.sched.add(node["key"], kind, t_us, lambda: self._external_node(node))

    def _parents(self, node: dict[str, Any]) -> list[int]:
        return [self._anchor_record.get(anchor, 0) for anchor, _ in node["parents"]]

    def _model_node(self, node: dict[str, Any]) -> None:
        parents = self._parents(node)
        model = self.models.get(node["payload"]["gen"])
        if model is None:
            self.suppress(node, "no_session", None, parents)
        else:
            model.arrive(node, parents)
        self.observe(f"node:{node['key']}")

    def _internal_node(self, node: dict[str, Any]) -> None:
        kind, p, parents = node["kind"], node["payload"], self._parents(node)
        record = 0
        if kind == "speech.begin":
            info = self.utterances[p["utt"]]
            record = self.record(
                kind,
                "world",
                {"utt": p["utt"], "speaker": info["speaker"], "intent": info["intent"], "turn": info["turn"]},
                parents=parents,
            )
        elif kind == "speech.end":
            record = self.record(kind, "world", {"utt": p["utt"]}, parents=parents)
        elif kind == "pcm.capture":
            record = self._capture(node, parents)
        elif kind == "meeting.admit":
            self.platform.admit()
            record = self.record(kind, "platform", {}, parents=parents)
            self.platform_text({"command": "meeting_ready"}, node["key"])
        elif kind == "socket.text":
            peer = self.peers.get((p["channel"], p["epoch"]))
            if peer is not None and peer.open:
                self._send_text(peer, p["body"], node["key"])
        else:
            self.faults.arm(node["key"], kind, p)
            record = self.record("fault.arm", "world", {"kind": kind, **p}, parents=parents)
        self.observe(f"node:{node['key']}", record)

    def _capture(self, node: dict[str, Any], parents: list[int]) -> int:
        """A frame finished capture, so it may now travel to the bridge."""
        p = node["payload"]
        peer = self._open_peer("audio")
        speaker = self.speakers[p["speaker"]]
        if peer is None or peer.closed_by_app is not None:
            return self.record("pcm.lost", "platform", {"utt": p["utt"], "frame": node["key"]}, parents=parents)
        pcm = human_pcm(speaker["band"], p["start"], p["samples"])
        if p["format"] == "01":
            message: dict[str, Any] = {"bytes": frame_01(speaker["id"], speaker["name"], pcm)}
        elif p["format"] == "04":
            message = {"bytes": frame_04(speaker["id"], speaker["name"], pcm, p["hz"])}
        else:
            message = {"text": legacy_chunk(speaker["name"], pcm)}
        frame = {"key": node["key"], "utt": p["utt"], "record": 0}

        def deliver() -> None:
            if peer.gone:
                self.record("pcm.lost", "platform", {"utt": p["utt"], "frame": node["key"]}, parents=parents)
                return
            peer.in_seq += 1
            frame["record"] = self.record(
                "pcm.receive",
                "platform",
                {
                    "utt": p["utt"],
                    "speaker": p["speaker"],
                    "name": speaker["name"],
                    "frame": node["key"],
                    "samples": p["samples"],
                    "hz": p["hz"],
                    "format": p["format"],
                    "unread": peer.app_done,
                },
                parents=parents,
                **peer.where("in", peer.in_seq),
            )
            peer.push({"type": "websocket.receive", **message}, frame)

        self.sched.add(
            f"frame:{node['key']}",
            "pcm.receive",
            self.now_us() + self._delay("audio_in"),
            deliver,
            stream=f"audio.in.{peer.epoch}",
        )
        return 0

    def _external_node(self, node: dict[str, Any]) -> None:
        kind, p, parents = node["kind"], node["payload"], self._parents(node)
        record = 0
        if kind == "socket.open":
            record = self._open_socket(p["channel"], p["epoch"], parents)
        elif kind == "socket.drop":
            record = self._drop_socket(node["key"], p, parents)
        elif kind == "fault.cancel":
            record = self._cancel_task(p, parents)
        else:
            raise CaseError(f"unknown node kind {kind!r}")
        self.observe(f"node:{node['key']}", record)

    def _open_socket(self, channel: str, epoch: int, parents: list[int]) -> int:
        from agentsim.bridge.peers import Peer

        if (channel, epoch) in self.peers:
            raise CaseError(f"{channel} epoch {epoch} opened twice")
        peer = Peer(self, channel, epoch)
        self.peers[(channel, epoch)] = peer
        self._peer_by_ws[id(peer.ws)] = peer
        i = self.record("socket.open", "platform", {}, parents=parents, **peer.where("in"))
        self.tasks.spawn(self._serve(peer), f"handler.{channel}", epoch=epoch)
        return i

    async def _serve(self, peer: Any) -> None:
        handlers = self.target.handlers
        loop_fn = handlers.control_channel_loop if peer.channel == "control" else handlers.audio_ingest_loop
        outcome, error = "returned", None
        try:
            await loop_fn(peer.ws, self.bridge)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome, error = "raised", type(exc).__name__
        finally:
            peer.finish(returned=outcome == "returned")
            self.record(
                "handler.exit",
                "bridge",
                {
                    "outcome": outcome,
                    "error": error,
                    "client_state": peer.ws.client_state.name,
                    "application_state": peer.ws.application_state.name,
                    "still_registered": self.registered_epoch(peer.channel) == peer.epoch,
                },
                task=self.task_name(),
                **peer.where(),
            )

    def _drop_socket(self, key: str, p: dict[str, Any], parents: list[int]) -> int:
        peer = self.peers.get((p["channel"], p["epoch"]))
        if peer is None or not peer.open:
            return 0
        flight = self._in_flight.get((peer.channel, peer.epoch), [])
        if p["in_flight"] == "deliver":
            # Bytes already on their way arrive before the peer vanishes, never after it.
            for _msg, item, _attempt, deliver in list(flight):
                self.sched.cancel(item)
                deliver()
        i = self.record(
            "socket.drop",
            "platform",
            {"code": p["code"], "in_flight": p["in_flight"], "notice_us": p["notice_us"]},
            parents=parents,
            **peer.where("in"),
        )
        for msg, item, attempt, _deliver in list(flight):
            self.sched.cancel(item)
            self.record("peer.lost", "peer", {"msg": msg, "reason": "drop"}, parents=[i, attempt], **peer.where("out"))
        flight.clear()

        def notice() -> None:
            peer.vanish(True)
            peer.push({"type": "websocket.disconnect", "code": p["code"], "reason": ""})

        if peer.channel == "control":
            self.platform.control_lost(i)
        stream = f"{peer.channel}.in.{peer.epoch}"
        if p["notice_us"] == 0 and not self.sched._streams.get(stream):
            notice()
        else:
            peer.vanish(False)
            self.sched.add(f"{key}~notice", "socket.notice", self.now_us() + p["notice_us"], notice, stream=stream)
        return i

    def _cancel_task(self, p: dict[str, Any], parents: list[int]) -> int:
        role = p["role"]
        info = self.tasks.find("pump", gen=p["epoch"]) if role == "pump" else self.tasks.find(role, epoch=p["epoch"])
        if info is None or info.task.done():
            return self.record("model.suppress", "world", {"what": "fault.cancel", "reason": "task_absent"})
        i = self.record(
            "task.cancel",
            "world",
            {"role": role, "epoch": p["epoch"], "waiting_on": self.tasks.why(info)},
            parents=parents,
            task=info.name,
        )
        info.task.cancel()
        return i

    # -- the run itself -------------------------------------------------------------------

    def _make_loop(self) -> VirtualLoop:
        self._timers: dict[int, Any] = {}
        self._armed = 0
        self.loop = VirtualLoop(self.clock, self._arm_timer, self._cancel_timer)
        self.gates = GateBoard(self.loop)
        self.tasks = TaskBook(self.loop, self.gates)
        self.tasks.extra_waits = self._why
        self.tasks.on_spawn = self._spawned
        self.tasks.on_done = self._finished
        self.loop.set_task_factory(self.tasks.factory)
        self.tasks._role_next = ("driver", {})
        return self.loop

    def _spawned(self, info: TaskInfo) -> None:
        if info.role in ("driver", "sdk"):
            return
        if info.role == "pump" and "gen" not in info.detail:
            frame = info.task.get_coro().cr_frame  # type: ignore[union-attr]
            info.detail["gen"] = int(frame.f_locals["gen"]) if frame is not None else 0
        detail = {k: v for k, v in info.detail.items() if k in ("epoch", "gen")}
        info.detail["record"] = self.record(
            "task.spawn",
            "bridge" if info.role == "pump" else "world",
            {"role": info.role, **detail},
            task=info.name,
            generation=info.detail.get("gen"),
        )

    def _finished(self, info: TaskInfo) -> None:
        if info.role in ("driver", "sdk"):
            return
        task = info.task
        error = None if task.cancelled() else task.exception()
        outcome = "cancelled" if task.cancelled() else "error" if error else "ok"
        self.record(
            "task.done",
            "bridge" if info.role == "pump" else "world",
            {"role": info.role, "outcome": outcome, "error": type(error).__name__ if error else None},
            parents=[info.detail.get("record", 0)],
            task=info.name,
            generation=info.detail.get("gen"),
        )

    def _build_target(self) -> None:
        from agentsim.bridge.session_double import LiteRunner

        target = self.target
        audio = target.config.AudioConfig(
            meeting_out_chunk_ms=int(self.settings["chunk_ms"]),
            sendaudio_pace_seconds=int(self.settings["pace_ms"]) / 1000.0,
        )
        target.audio._cfg = None
        self.bridge = target.pipeline.RealtimeMeetingBridge(audio_config=audio)
        self.observer.attach_bridge(self.bridge)
        original = target.originals
        self.call_clear = original["send_interrupt_clear_queue"]
        self.call_pcm = original["send_pcm_to_meeting"]
        self.call_chat = original["send_chat_to_meeting"]
        observer, run = self.observer, self
        lite = self.case["profile"] == "B-lite"

        def make_runner(agent: Any, **_kwargs: Any) -> Any:
            run._attempts += 1
            model = run._make_model(run._attempts)
            runner = LiteRunner(agent, model) if lite else original["RealtimeRunner"](agent, model=model)
            start = runner.run

            async def probe_run(*args: Any, **kwargs: Any) -> Any:
                session = await start(*args, **kwargs)
                observer.attach_session(session, model)
                model.session = session
                run._sessions_made.append((session, model))
                return session

            runner.run = probe_run  # type: ignore[method-assign]
            return runner

        def starting_agent() -> Any:
            return original["get_starting_agent"]().clone(tools=run._tools(), mcp_servers=[])

        async def no_preconnect(agent: Any) -> None:
            if agent.mcp_servers:
                raise IsolationError("an MCP server reached the simulated session")

        async def serialize(event: Any) -> Any:
            if observer.enabled:
                observer.consumed(event)
            return await original["serialize_session_event"](event)

        async def send_pcm(ws: Any, bot_id: str, pcm_b64: str, *, sample_rate: int) -> None:
            h = observer.helper("sendaudio", ws) if observer.enabled else 0
            await run.call_pcm(ws, bot_id, pcm_b64, sample_rate=sample_rate)
            if h:
                observer.helper_done(h)

        async def send_clear(ws: Any, bot_id: str) -> None:
            h = observer.helper("interrupt", ws) if observer.enabled else 0
            await run.call_clear(ws, bot_id)
            if h:
                observer.helper_done(h)

        async def send_chat(ws: Any, bot_id: str, text: str) -> None:
            h = observer.helper("sendmsg", ws) if observer.enabled else 0
            await run.call_chat(ws, bot_id, text)
            if h:
                observer.helper_done(h)

        self._sessions_made: list[tuple[Any, Any]] = []
        target.bind(
            RealtimeRunner=make_runner,
            get_starting_agent=starting_agent,
            preconnect_mcp_servers=no_preconnect,
            serialize_session_event=serialize,
            send_pcm_to_meeting=send_pcm,
            send_interrupt_clear_queue=send_clear,
            send_chat_to_meeting=send_chat,
        )
        if self.mutant is not None:
            self.mutant.install(self)

    def _make_model(self, attempt: int) -> Any:
        if self.case["profile"] == "T":
            from agentsim.bridge.tracking import TrackedModel

            return TrackedModel(self, attempt)
        from agentsim.bridge.model import ScriptedModel

        return ScriptedModel(self, attempt)

    def _tools(self) -> list[Any]:
        """Deterministic local tools with a gateable completion and a commit ledger."""
        from agents import FunctionTool

        run = self

        async def invoke(ctx: Any, arguments: str) -> str:
            args = json.loads(arguments)
            decision = str(args["decision"])
            i = run.record(
                "tool.begin",
                "tool",
                {"call": ctx.tool_call_id, "tool_decision": decision},
                task=run.task_name(),
            )
            run.observe(f"tool.begin:{ctx.tool_call_id}", i)
            if args["hold_us"]:
                waiter, _ = run.timed_gate(f"tool:{ctx.tool_call_id}", int(args["hold_us"]), f"tool:{ctx.tool_call_id}")
                await waiter
            run.record(
                "tool.commit",
                "tool",
                {"call": ctx.tool_call_id, "tool_decision": decision, "effect": "ledger", "target": "local"},
                parents=[i],
                task=run.task_name(),
            )
            return f"result-{decision}"

        return [
            FunctionTool(
                name="sim_lookup",
                description="Synthetic lookup with a scripted duration.",
                params_json_schema={
                    "type": "object",
                    "properties": {"decision": {"type": "string"}, "hold_us": {"type": "integer"}},
                    "required": ["decision", "hold_us"],
                    "additionalProperties": False,
                },
                on_invoke_tool=invoke,
            )
        ]

    async def _quiet(self) -> None:
        self.turns += await self.tasks.quiet(int(self.limits["turns"]))
        if self.failure is not None:
            raise self.failure

    async def _run_until(self, limit_us: int) -> bool:
        """Release work until nothing is left. False when the bound stopped it."""
        sched, clock, trace = self.sched, self.clock, self.trace
        while True:
            await self._quiet()
            t = sched.next_time()
            if t is None:
                return True
            if t > limit_us:
                return False
            if t > clock.now_us:
                self.tasks.assert_parked()
                clock.advance(t)
                trace.microstep = 0
            trace.decision = None
            while (item := sched.pop_internal(t)) is not None:
                item.run()
            enabled = sched.enabled(t)
            if not enabled:
                continue
            chosen = sched.choose(enabled)
            trace.microstep += 1
            trace.decision = chosen.key
            chosen.run()

    def _finale(self) -> None:
        """The call ends: whatever is still connected closes normally, in the scripted order."""
        plan = self.settings["finale"]
        order = ["control", "audio"] if plan["order"] != "audio_first" else ["audio", "control"]
        gap = 0 if plan["order"] == "tie" else int(plan["gap_us"])
        at = self.now_us() + int(plan["settle_us"])
        for position, channel in enumerate(order):
            peer = self._open_peer(channel)
            if peer is None:
                continue
            payload = {
                "channel": channel,
                "epoch": peer.epoch,
                "code": 1000,
                "in_flight": "deliver",
                "notice_us": 0,
            }
            key = f"finale:{channel}"
            self.sched.add(
                key,
                "socket.drop",
                at + position * gap,
                self._dropper(key, payload),
            )

    def _dropper(self, key: str, payload: dict[str, Any]) -> Callable[[], None]:
        def run() -> None:
            self._drop_socket(key, payload, [])

        return run

    def _leave(self) -> None:
        i = self.record("meeting.leave", "platform", {})
        self.platform.leave(i)

    async def _drive(self) -> None:
        self._load_graph()
        limit = int(self.limits["virtual_us"])
        if not await self._run_until(limit):
            self.termination = "bound"
        self.trace.decision = None
        self._finale()
        self._leave()
        if not await self._run_until(self.now_us() + int(self.limits["drain_us"])):
            self.termination = "bound"
        await self._quiet()
        self.trace.decision = None
        self._closing_records()
        await self._rescue()

    def _closing_records(self) -> None:
        for info in self.tasks.living():
            self.record(
                "task.residual",
                "bridge" if info.role == "pump" else "world",
                {"role": info.role, "waiting_on": self.tasks.why(info), "session_closed": self._closed(info)},
                task=info.name,
                generation=info.detail.get("gen"),
                parents=[info.detail.get("record", 0)],
            )
        bridge = self.bridge
        self.record(
            "registry",
            "bridge",
            {
                "control": self.registered_epoch("control"),
                "audio": self.registered_epoch("audio"),
                "session": self.live_generation(),
                "contexts": len(bridge.session_contexts),
                "staged": len(bridge._meeting_out_buf.get(self.bot, b"")),
                "depth": bridge._meeting_tool_depth.get(self.bot, 0),
            },
        )
        self.record(
            "run.end",
            "world",
            {
                "termination": self.termination,
                "unreleased": [[p.key, sorted(p.missing)] for p in self.sched.unreleased.values()],
                "suppressed": [[*k, n] for k, n in self._suppressed.items()],
                "unknown_tasks": sorted(set(self.tasks.unknown)),
            },
        )

    def _closed(self, info: TaskInfo) -> bool:
        gen = info.detail.get("gen")
        model = self.models.get(gen) if gen is not None else None
        return bool(model is not None and model.closed)

    async def _rescue(self) -> None:
        """Tidy up after the natural end has been recorded. Nothing here counts as success."""
        self.sealed_rows = len(self.trace.rows)
        living = list(self.tasks.living())
        self.rescued = [info.name for info in living]
        for info in living:
            info.task.cancel()
        for _ in range(8):
            await self.tasks.quiet()
            t = self.sched.next_time()
            if t is None and not any(True for _ in self.tasks.living()):
                break
            for info in self.tasks.living():
                info.task.cancel()
        if any(True for _ in self.tasks.living()):
            raise QuietError("tasks survived the rescue")
        self.loop.set_task_factory(None)

    def execute(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        invalid: dict[str, Any] | None = None
        if self.log_probe is not None:
            self.log_probe.run = self
        try:
            with asyncio.Runner(loop_factory=self._make_loop) as runner:
                self._build_target()
                runner.run(self._drive())
        except (
            CaseError,
            ClockError,
            IsolationError,
            QuietError,
            ScheduleError,
            TraceFull,
            WireError,
            ValueError,
        ) as error:
            invalid = {"class": type(error).__name__, "text": str(error)[:300]}
        except Exception as error:
            invalid = {
                "class": type(error).__name__,
                "text": str(error)[:300],
                "where": traceback.format_exc(limit=-4)[-1200:],
            }
        finally:
            if self.log_probe is not None:
                self.log_probe.run = None
            self.target.restore()
        rows = self.trace.rows[: getattr(self, "sealed_rows", len(self.trace.rows))]
        self.trace.rows = rows
        if invalid is None and not self.tape.finished():
            invalid = {"class": "ScheduleError", "text": "the recording has choices this run never reached"}
        result["rows"] = rows
        result["choices"] = self.tape.log
        result["digest"] = self.trace.digest()
        result["invalid"] = invalid
        result["termination"] = self.termination
        result["commands"] = self.commands
        result["stats"] = {
            "turns": self.turns,
            "released": self.sched.released,
            "rescued": getattr(self, "rescued", []),
            "virtual_us": self.clock.now_us,
        }
        return result


# -- child process -----------------------------------------------------------------------


def _load_mutant(spec: dict[str, Any] | None) -> Any:
    """Built-in test transforms only: the controller names a file it owns and its digest."""
    if spec is None:
        return None
    path = Path(spec["path"])
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != spec["sha256"]:
        raise WireError("the transform file does not match its declared digest")
    module_spec = importlib.util.spec_from_file_location("agentsim_test_transforms", path)
    if module_spec is None or module_spec.loader is None:
        raise WireError("the transform file cannot be loaded")
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module.build(spec["name"])


def main(upstream: str, lock_path: str) -> None:
    """Child entry point. File descriptor 1 is kept for frames; nothing else may print."""
    wire_out = os.fdopen(os.dup(1), "wb", buffering=0)
    wire_in = os.fdopen(os.dup(0), "rb")
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 1)
    os.dup2(devnull, 0)

    guard = Guard()
    guard.install()
    from agentsim.bridge.loader import Target
    from agentsim.bridge.observe import LogProbe

    lock = loads(Path(lock_path).read_bytes())
    target = Target(Path(upstream), lock)
    # Import everything a case can touch before threads are forbidden.
    import agentsim.bridge.model
    import agentsim.bridge.peers
    import agentsim.bridge.session_double
    import agentsim.bridge.tracking  # noqa: F401

    probe = LogProbe()
    for name in ("bridge", "asyncio"):
        logger = logging.getLogger(name)
        logger.handlers = [probe]
        logger.propagate = False
        logger.setLevel(logging.WARNING)
    for name in ("openai.agents", "openai.agents.tracing", "websockets"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    guard.sealed = True
    checks = guard.self_test()
    if not all(checks.values()):
        raise SystemExit("isolation self-test failed: " + ", ".join(k for k, ok in checks.items() if not ok))

    write_frame(
        wire_out,
        {
            "ready": True,
            "python": sys.version.split()[0],
            "build": list(host.python_build()),
            "implementation": host.python_implementation(),
            "machine": host.machine(),
            "system": host.system(),
            "libc": list(host.libc_ver()),
            "backend": target.backend(),
            "identity": target.identity(),
            "isolation": checks,
            "hash_seed": os.environ.get("PYTHONHASHSEED", ""),
            "loop": "SelectorEventLoop/virtual",
        },
    )
    # The collector may only run between cases, with nobody listening. Python reports a task's
    # unread exception when the task is collected, so a pass in the middle of a case could write
    # one run's leftovers into the next run's record.
    gc.collect()
    gc.freeze()
    gc.disable()
    while True:
        run = result = request = None
        gc.collect()
        try:
            request = read_frame(wire_in)
        except EOFError:
            return
        if request.get("op") == "stop":
            return
        start = time.process_time_ns()
        options = request.get("options", {})
        run = CaseRun(
            target,
            request["case"],
            observe=bool(options.get("observe", True)),
            recorded=options.get("recorded"),
            mutant=_load_mutant(options.get("mutant")),
            log_probe=probe,
        )
        result = run.execute()
        result["isolation_attempts"] = list(guard.attempts)
        guard.attempts.clear()
        if options.get("rows", True) is False:
            result.pop("rows")
        result["run_cpu_ns"] = time.process_time_ns() - start
        result["cpu_ns"] = time.process_time_ns()
        write_frame(wire_out, result)


# -- controller side ------------------------------------------------------------------------

_BOOT = (
    "import sys,importlib.util as u;"
    "p,a,b=sys.argv[1:4];"
    "s=u.spec_from_file_location('agentsim',p+'/__init__.py',submodule_search_locations=[p]);"
    "m=u.module_from_spec(s);sys.modules['agentsim']=m;s.loader.exec_module(m);"
    "from agentsim.worker import main;main(a,b)"
)


class WorkerFailure(RuntimeError):
    """The child died, broke the protocol or outlived its wall-clock watchdog."""


class WorkerClient:
    """Runs cases in one child process. Use as a context manager."""

    def __init__(self, python: Path, upstream: Path, lock_path: Path, *, namespace: bool = True) -> None:
        self._home = tempfile.TemporaryDirectory(prefix="agentsim-")
        package = Path(__file__).resolve().parent
        prefix = network_namespace_prefix() if namespace else []
        command = [
            *prefix,
            str(python),
            "-P",
            "-s",
            "-B",
            "-c",
            _BOOT,
            str(package),
            str(upstream),
            str(lock_path),
        ]
        self._stderr = tempfile.TemporaryFile()  # noqa: SIM115
        self._child = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            cwd=self._home.name,
            env=clean_environment(self._home.name),
            close_fds=True,
        )
        self.namespace = bool(prefix)
        self.cpu_ns = 0
        try:
            self.hello = self._read(60.0)
        except WorkerFailure:
            self.close()
            raise
        if not self.hello.get("ready"):
            raise WorkerFailure("the worker did not become ready")

    @property
    def pid(self) -> int:
        return self._child.pid

    def _tail(self) -> str:
        with contextlib.suppress(OSError, ValueError):
            self._stderr.seek(0)
            return self._stderr.read()[-2000:].decode("utf-8", "replace")
        return ""

    def _read(self, timeout: float) -> Any:
        """One frame, with a wall-clock limit that covers the whole read."""
        assert self._child.stdout is not None
        fd = self._child.stdout.fileno()
        deadline = time.monotonic() + timeout
        need, buffer, size = 4, bytearray(), -1
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                self._child.kill()
                raise WorkerFailure(f"wall-clock watchdog expired after {timeout:.0f} s")
            chunk = os.read(fd, min(1 << 20, need - len(buffer)))
            if not chunk:
                raise WorkerFailure(f"the worker exited: {self._tail()}")
            buffer += chunk
            if len(buffer) < need:
                continue
            if size < 0:
                (size,) = struct.unpack(">I", bytes(buffer))
                if size > MAX_FRAME_BYTES:
                    raise WireError(f"the worker announced a frame of {size} bytes")
                need, buffer = size, bytearray()
                continue
            return json.loads(bytes(buffer))

    def run(
        self,
        case: dict[str, Any],
        *,
        observe: bool = True,
        recorded: list[dict[str, Any]] | None = None,
        mutant: dict[str, Any] | None = None,
        rows: bool = True,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        assert self._child.stdin is not None
        options = {"observe": observe, "recorded": recorded, "mutant": mutant, "rows": rows}
        try:
            write_frame(self._child.stdin, {"op": "run", "case": case, "options": options})  # type: ignore[arg-type]
        except BrokenPipeError as error:
            raise WorkerFailure(f"the worker exited: {self._tail()}") from error
        result: dict[str, Any] = self._read(timeout)
        self.cpu_ns = int(result["cpu_ns"])
        return result

    def close(self) -> None:
        if self._child.poll() is None:
            with contextlib.suppress(OSError):
                assert self._child.stdin is not None
                write_frame(self._child.stdin, {"op": "stop"})  # type: ignore[arg-type]
                self._child.stdin.close()
            try:
                self._child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._child.kill()
                self._child.wait()
        for stream in (self._child.stdin, self._child.stdout, self._stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        self._home.cleanup()

    def __enter__(self) -> WorkerClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


@contextlib.contextmanager
def fresh_worker(python: Path, upstream: Path, lock_path: Path) -> Iterator[WorkerClient]:
    client = WorkerClient(python, upstream, lock_path)
    try:
        yield client
    finally:
        client.close()
