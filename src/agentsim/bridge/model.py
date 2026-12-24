"""A scripted provider behind the SDK's own ``RealtimeModel`` interface.

The real ``RealtimeRunner`` and ``RealtimeSession`` run unchanged on top of it. Two
behaviours of the pinned ``OpenAIRealtimeWebSocketModel`` are kept because the bridge
depends on them:

* one task delivers events, and awaits every listener before taking the next, so a tool
  call holds back everything behind it;
* noticing speech interrupts only when there is a current audio item with more than zero
  elapsed time, and clears that item.

Closing follows the pinned ``websockets`` client as measured on a loopback server: a dead
connection closes at once, two callers closing a live one finish at the same moment, and
after the provider hangs up every send raises the same error again. A hang-up with code 1000
or 1001 ends the reader silently. A connection that simply vanishes makes it raise, which the
SDK turns into an exception event.

What the provider would *decide* is scripted. Nothing here connects anywhere.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from agents.realtime.model import RealtimeModel
from agents.realtime.model_events import (
    RealtimeModelAudioDoneEvent,
    RealtimeModelAudioEvent,
    RealtimeModelAudioInterruptedEvent,
    RealtimeModelExceptionEvent,
    RealtimeModelToolCallEvent,
)
from agents.realtime.model_inputs import (
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendToolOutput,
    RealtimeModelSendUserInput,
)

from agentsim.world.pcm import item_pcm


def connect_error(kind: str) -> Exception:
    if kind == "refused":
        return ConnectionRefusedError(111, "Connect call failed")
    if kind == "timeout":
        return TimeoutError("timed out during opening handshake")
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    return InvalidStatus(Response(503, "Service Unavailable", Headers()))


def closed_error(kind: str) -> Exception:
    """The exceptions a dead provider socket raises from ``send``."""
    from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
    from websockets.frames import Close

    if kind == "closed_ok":
        return ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True)
    if kind == "going_away":
        return ConnectionClosedOK(Close(1001, ""), Close(1001, ""), True)
    if kind == "no_close_frame":
        return ConnectionClosedError(None, None)
    if kind == "not_connected":
        return AssertionError("Not connected")
    return RuntimeError("temporary upstream error")


#: How a scripted loss ends the connection, and what each later send raises.
LOSSES = {"ok": "closed_ok", "away": "going_away", "error": "no_close_frame", "none": "not_connected"}


class ScriptedModel(RealtimeModel):  # type: ignore[misc]
    def __init__(self, run: Any, attempt: int) -> None:
        self.run = run
        self.attempt = attempt
        self.gen: int | None = None
        self.closed = False
        #: Set once the provider's side is gone: the error every later send raises.
        self.ended: str | None = None
        self.listeners: list[Any] = []
        self.current: tuple[str, int] | None = None
        self.first_audio_us: dict[str, int] = {}
        self.cancelled: set[str] = set()
        self.done_items: set[str] = set()
        self.emit_record = 0
        self._inbox: deque[dict[str, Any]] = deque()
        self._wake: Any = None
        self._task: Any = None
        self._closing_until: int | None = None

    # -- RealtimeModel -------------------------------------------------------

    def add_listener(self, listener: Any) -> None:
        if listener not in self.listeners:
            self.listeners.append(listener)

    def remove_listener(self, listener: Any) -> None:
        if listener in self.listeners:
            self.listeners.remove(listener)

    async def connect(self, options: Any) -> None:
        run = self.run
        fault = run.faults.connect(self.attempt)
        if fault is not None and fault["delay_us"]:
            waiter, _ = run.timed_gate(f"model.connect:{self.attempt}", fault["delay_us"], fault["key"])
            await waiter
        if fault is not None and fault["error"]:
            error = connect_error(fault["error"])
            run.record(
                "model.connect",
                "model",
                {"attempt": self.attempt, "outcome": type(error).__name__},
                task=run.task_name(),
            )
            raise error
        self.gen = run.model_connected(self)
        self._task = run.tasks.spawn(self._deliver(), "model", gen=self.gen)
        i = run.record(
            "model.connect",
            "model",
            {"attempt": self.attempt, "outcome": "ok"},
            generation=self.gen,
            task=run.task_name(),
        )
        run.observe(f"model.connected:{self.gen}", i)

    async def close(self) -> None:
        run = self.run
        fault = run.faults.close(self.gen) if self.gen is not None else None
        if fault is not None and not self.closed and self.ended is None:
            if self._closing_until is None:
                self._closing_until = run.now_us() + fault["delay_us"]
            wait = self._closing_until - run.now_us()
            if wait > 0:
                waiter, _ = run.timed_gate(f"model.close:{self.gen}", wait, f"{fault['key']}:{run.task_name()}")
                await waiter
        self.closed = True
        if self._task is not None:
            self._task.cancel()
            self._task = None
        run.record("model.close", "model", {}, generation=self.gen, task=run.task_name())

    async def send_event(self, event: Any) -> None:
        run = self.run
        task = run.task_name()
        if isinstance(event, RealtimeModelSendAudio):
            self._check_open(run.faults.ingest(self.gen))
            run.model_input(self, event.audio, task)
        elif isinstance(event, RealtimeModelSendInterrupt):
            self._check_open(None)
            i = run.record("model.command", "sdk", {"type": "interrupt"}, generation=self.gen, task=task)
            await self._interrupt(i, "command")
        elif isinstance(event, RealtimeModelSendToolOutput):
            self._check_open(None)
            call = event.tool_call.call_id
            i = run.record(
                "model.command", "sdk", {"type": "tool_output", "call": call}, generation=self.gen, task=task
            )
            run.observe(f"tool.output:{call}", i)
        elif isinstance(event, RealtimeModelSendUserInput):
            self._check_open(None)
            run.record("model.command", "sdk", {"type": "user_input"}, generation=self.gen, task=task)
        else:
            run.record("model.command", "sdk", {"type": type(event).__name__}, generation=self.gen, task=task)

    def _check_open(self, fault: dict[str, Any] | None) -> None:
        if self.ended is not None:
            raise closed_error(self.ended)
        if self.closed or self.gen is None:
            raise closed_error("not_connected")
        if fault is not None:
            mode = next((m for m, error in LOSSES.items() if error == fault["error"]), None)
            if mode is not None:
                self._hang_up(mode, [])
            raise closed_error(fault["error"])

    def _hang_up(self, mode: str, parents: list[int]) -> int:
        """The provider's side is gone. Only a vanished connection is reported by the reader."""
        self.ended = LOSSES[mode]
        i = self.run.record("model.lost", "model", {"mode": mode}, generation=self.gen, parents=parents)
        if mode == "error":
            self._queue({"kind": "model.lost", "payload": {"mode": mode}, "parents": [i], "record": i})
        return int(i)

    def _queue(self, node: dict[str, Any]) -> None:
        self._inbox.append(node)
        if self._wake is not None:
            waiter, self._wake = self._wake, None
            self.run.gates.open(waiter)

    # -- the provider's side -------------------------------------------------

    def arrive(self, node: dict[str, Any], parents: list[int]) -> None:
        """A scripted provider event reaches the connection."""
        run = self.run
        kind, p = node["kind"], node["payload"]
        reason = "closed" if self.closed else "lost" if self.ended is not None else None
        generated = kind in ("model.audio", "model.tool") and not p.get("late")
        if reason is None and generated and self.cancelled & {p.get("item"), p.get("after_item")}:
            reason = "cancelled"
        if reason is None and kind == "model.done" and p["item"] in self.done_items:
            reason = "already_done"
        if reason is None and kind == "model.done" and p["item"] in self.cancelled and not p.get("cancel"):
            reason = "cancelled"
        if reason is not None:
            run.suppress(node, reason, self.gen, parents)
            return
        node = {**node, "parents": parents}
        if kind == "model.recognize":
            node["record"] = run.record(
                "model.recognize",
                "model",
                {"utt": p["utt"], "mode": p["mode"]},
                generation=self.gen,
                parents=parents,
            )
            self._cancel_replies(p)
        elif kind == "model.lost":
            self._hang_up(p["mode"], parents)
            return
        self._queue(node)

    def _cancel_replies(self, p: dict[str, Any]) -> None:
        """Noticing speech cancels the reply in progress and any older one not yet started."""
        turn = self.run.utterances[p["utt"]]["turn"]
        for item, info in self.run.items.items():
            if info["gen"] != self.gen or item in self.done_items or item in self.cancelled:
                continue
            if info["turn"] >= turn and item not in self.first_audio_us:
                continue
            self.cancelled.add(item)
            if item in self.first_audio_us:
                self.run.schedule_cancel_done(self, item, int(p["done_after_us"]))

    async def _deliver(self) -> None:
        while True:
            while not self._inbox:
                self._wake = self.run.gates.future(f"model.inbox:{self.gen}")
                await self._wake
            node = self._inbox.popleft()
            try:
                await self._handle(node)
            except Exception as error:
                await self._emit(
                    RealtimeModelExceptionEvent(exception=error, context="Error handling WebSocket event"),
                    "exception",
                    {"error": type(error).__name__},
                    [],
                )

    async def _emit(self, event: Any, kind: str, payload: dict[str, Any], parents: list[int]) -> None:
        run = self.run
        self.emit_record = run.record(
            "model.emit",
            "model",
            {"type": kind, **payload},
            generation=self.gen,
            parents=parents,
            item=payload.get("item"),
            task=run.task_name(),
        )
        for listener in self.listeners:
            await listener.on_event(event)

    async def _handle(self, node: dict[str, Any]) -> None:
        kind, p = node["kind"], node["payload"]
        run, parents = self.run, node["parents"]
        if kind == "model.audio":
            item = p["item"]
            info = run.items[item]
            self.first_audio_us.setdefault(item, run.now_us())
            self.current = (item, 0)
            await self._emit(
                RealtimeModelAudioEvent(
                    data=item_pcm(info["band"], p["start"], p["samples"]),
                    response_id=info["response"],
                    item_id=item,
                    content_index=0,
                ),
                "audio",
                {"item": item, "start": p["start"], "samples": p["samples"], "late": bool(p.get("late"))},
                parents,
            )
        elif kind == "model.done":
            item = p["item"]
            if item not in self.first_audio_us or item in self.done_items:
                run.suppress(node, "no_audio_part", self.gen, parents)
                return
            self.done_items.add(item)
            await self._emit(
                RealtimeModelAudioDoneEvent(item_id=item, content_index=0),
                "audio_done",
                {"item": item, "cancelled": bool(p.get("cancel"))},
                parents,
            )
        elif kind == "model.recognize":
            await self._interrupt(node["record"], "speech")
        elif kind == "model.interrupt":
            self.current = None
            await self._emit(
                RealtimeModelAudioInterruptedEvent(item_id=p["item"], content_index=0),
                "audio_interrupted",
                {"item": p["item"], "source": "open_loop"},
                parents,
            )
        elif kind == "model.tool":
            await self._emit(
                RealtimeModelToolCallEvent(
                    name=p["name"], call_id=p["call"], arguments=p["arguments"], id=f"fc_{p['call']}"
                ),
                "function_call",
                {"call": p["call"], "name": p["name"], "tool_decision": p["tool_decision"]},
                parents,
            )
        elif kind == "model.lost":
            await self._emit(
                RealtimeModelExceptionEvent(
                    exception=closed_error("no_close_frame"),
                    context="WebSocket connection closed unexpectedly",
                ),
                "exception",
                {"error": "ConnectionClosedError"},
                [node["record"]],
            )

    async def _interrupt(self, parent: int, source: str) -> None:
        run = self.run
        if self.current is None:
            run.record(
                "model.suppress",
                "model",
                {"what": "audio_interrupted", "reason": "no_current_item"},
                generation=self.gen,
                parents=[parent],
            )
            return
        item, index = self.current
        if run.now_us() - self.first_audio_us[item] > 0:
            await self._emit(
                RealtimeModelAudioInterruptedEvent(item_id=item, content_index=index),
                "audio_interrupted",
                {"item": item, "source": source},
                [parent],
            )
        else:
            run.record(
                "model.suppress",
                "model",
                {"what": "audio_interrupted", "reason": "zero_elapsed"},
                generation=self.gen,
                parents=[parent],
            )
        self.current = None
