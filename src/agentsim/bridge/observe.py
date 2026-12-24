"""Passive probes around the real bridge and SDK session.

Every probe records and delegates. None of them awaits anything the original did not,
so the ready-queue order the target sees is unchanged; the test suite checks that by
running the same cases with the probes off and comparing the outbound messages.

The staging buffer is watched by giving the bridge a ``dict`` and ``bytearray`` subclass
that report their own mutations, which yields exact sequence points without guessing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.websockets import WebSocketState


class ProbeQueue(asyncio.Queue):  # type: ignore[type-arg]
    """The SDK session's queue, reporting what is put in it."""

    def __init__(self, observer: Observer, model: Any) -> None:
        super().__init__()
        self._observer = observer
        self._model = model

    def _put(self, item: Any) -> None:
        super()._put(item)
        self._observer.enqueued(self._model, item)


class StagedBuffer(bytearray):
    """One staging buffer. It keeps reporting after the bridge forgets it."""

    observer: Observer
    ordinal: int

    def extend(self, data: Any) -> None:
        before = len(self)
        super().extend(data)
        self.observer.buffer("append", self.ordinal, before, len(self))

    def __delitem__(self, key: Any) -> None:
        before = len(self)
        super().__delitem__(key)
        self.observer.buffer("remove", self.ordinal, before, len(self))

    def clear(self) -> None:
        before = len(self)
        super().clear()
        if before:
            self.observer.buffer("flush", self.ordinal, before, 0)


class StagedBuffers(dict):  # type: ignore[type-arg]
    def __init__(self, observer: Observer) -> None:
        super().__init__()
        self._observer = observer
        self._made = 0

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key not in self:
            self._made += 1
            fresh = StagedBuffer(default or b"")
            fresh.observer = self._observer
            fresh.ordinal = self._made
            self[key] = fresh
        return self[key]

    def pop(self, key: str, *default: Any) -> Any:
        held = super().get(key)
        value = super().pop(key, *default)
        if held is not None and len(held):
            self._observer.buffer("drop", held.ordinal, len(held), 0)
        return value


class LogProbe(logging.Handler):
    """Keeps warnings and errors the target logs, without letting them reach a stream."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.run: Any = None

    def emit(self, record: logging.LogRecord) -> None:
        if self.run is None:
            return
        args = record.args if isinstance(record.args, tuple) else (record.args,)
        errors = [a for a in args if isinstance(a, BaseException)]
        payload: dict[str, Any] = {
            "logger": record.name,
            "level": record.levelname.lower(),
            "template": str(record.msg)[:200],
        }
        if errors:
            payload["error"] = type(errors[0]).__name__
            payload["text"] = str(errors[0])[:200]
        self.run.record("log", "bridge", payload, task=self.run.task_name())


class Observer:
    """Records what the target does for one case."""

    def __init__(self, run: Any, enabled: bool) -> None:
        self.run = run
        self.enabled = enabled
        self._enqueued: dict[int, int] = {}
        self._consumed: dict[str | None, int] = {}
        self._helpers: dict[str | None, list[int]] = {}

    # -- installation ----------------------------------------------------------

    def attach_bridge(self, bridge: Any) -> None:
        if not self.enabled:
            return
        bridge._meeting_out_buf = StagedBuffers(self)
        for name, channel in (
            ("bind_control", "control"),
            ("bind_audio_channel", "audio"),
        ):
            setattr(bridge, name, self._bind_probe(getattr(bridge, name), channel))
        for name, channel in (
            ("unbind_control", "control"),
            ("unbind_audio_channel", "audio"),
        ):
            setattr(bridge, name, self._unbind_probe(getattr(bridge, name), channel))
        bridge.close_session = self._close_probe(bridge.close_session)

    def _bind_probe(self, original: Any, channel: str) -> Any:
        async def probe(bot_id: str, ws: Any) -> bool:
            run = self.run
            before = run.registered_epoch(channel)
            try:
                result = await original(bot_id, ws)
            except BaseException as error:
                run.record(
                    "socket.bind",
                    "bridge",
                    {"result": "raised", "error": type(error).__name__, "holder_before": before},
                    task=run.task_name(),
                    **run.peer_fields(ws),
                )
                raise
            run.record(
                "socket.bind",
                "bridge",
                {"result": "bound" if result else "refused", "error": None, "holder_before": before},
                generation=run.live_generation(),
                task=run.task_name(),
                **run.peer_fields(ws),
            )
            if result:
                run.observe(f"bound:{channel}:{run.peer_fields(ws)['epoch']}", len(run.trace.rows))
            return bool(result)

        return probe

    def _unbind_probe(self, original: Any, channel: str) -> Any:
        async def probe(bot_id: str, ws: Any = None) -> None:
            run = self.run
            held = run.registered_epoch(channel)
            run.record(
                "socket.unbind",
                "bridge",
                {"holder_before": held},
                task=run.task_name(),
                **run.peer_fields(ws),
            )
            await original(bot_id, ws)

        return probe

    def _close_probe(self, original: Any) -> Any:
        async def probe(bot_id: str) -> None:
            run = self.run
            gen = run.live_generation()
            await original(bot_id)
            run.record(
                "session.closed",
                "bridge",
                {"had_session": gen is not None},
                generation=gen,
                task=run.task_name(),
            )
            if gen is not None:
                run.observe(f"session.closed:{gen}", len(run.trace.rows))

        return probe

    def attach_session(self, session: Any, model: Any) -> None:
        """Called before the bridge enters the context."""
        run = self.run
        if self.enabled:
            session._event_queue = ProbeQueue(self, model)
        run.watch_queue(session._event_queue, model)
        enter, leave = session.__aenter__, session.__aexit__

        async def probe_enter() -> Any:
            try:
                value = await enter()
            except BaseException as error:
                run.record(
                    "session.start_failed",
                    "sdk",
                    {"attempt": model.attempt, "error": type(error).__name__},
                    task=run.task_name(),
                )
                raise
            run.record("session.start", "sdk", {"attempt": model.attempt}, generation=model.gen, task=run.task_name())
            return value

        async def probe_leave(*exc: Any) -> Any:
            run.record("session.exit_begin", "sdk", {}, generation=model.gen, task=run.task_name())
            try:
                return await leave(*exc)
            finally:
                run.record("session.exit", "sdk", {}, generation=model.gen, task=run.task_name())

        session.__aenter__ = probe_enter
        session.__aexit__ = probe_leave

    # -- sequence points ----------------------------------------------------------

    def enqueued(self, model: Any, event: Any) -> None:
        if event.type in ("raw_model_event", "history_updated", "history_added"):
            return
        payload: dict[str, Any] = {"type": event.type}
        item = getattr(event, "item_id", None)
        if event.type == "audio":
            payload["samples"] = len(event.audio.data) // 2
        elif event.type in ("tool_start", "tool_end"):
            payload["tool"] = event.tool.name
        i = self.run.record("sdk.enqueue", "sdk", payload, generation=model.gen, parents=[model.emit_record], item=item)
        self._enqueued[id(event)] = i

    def consumed(self, event: Any) -> None:
        run = self.run
        task = run.task_name()
        if event.type in ("history_updated", "history_added"):
            self._consumed[task] = 0
            return
        ws = run.bridge.control_ws.get(run.bot)
        staged = run.bridge._meeting_out_buf.get(run.bot)
        i = run.record(
            "bridge.consume",
            "bridge",
            {
                "type": event.type,
                "control_open": bool(ws is not None and ws.client_state == WebSocketState.CONNECTED),
                "depth": run.bridge._meeting_tool_depth.get(run.bot, 0),
                "staged": len(staged) if staged else 0,
            },
            generation=run.pump_generation(),
            parents=[self._enqueued.pop(id(event), 0)],
            task=task,
            item=getattr(event, "item_id", None),
        )
        self._consumed[task] = i

    def buffer(self, op: str, ordinal: int, before: int, after: int) -> None:
        run = self.run
        task = run.task_name()
        run.record(
            f"buffer.{op}",
            "bridge",
            {"buf": ordinal, "bytes": abs(after - before), "before": before, "after": after},
            generation=run.pump_generation(),
            parents=[self._consumed.get(task, 0)],
            task=task,
        )

    def helper(self, command: str, ws: Any) -> int:
        run = self.run
        task = run.task_name()
        i = run.record(
            "helper.call",
            "bridge",
            {"command": command},
            generation=run.pump_generation(),
            parents=[self._consumed.get(task, 0)],
            task=task,
            **run.peer_fields(ws),
        )
        self._helpers.setdefault(task, []).append(i)
        return int(i)

    def helper_done(self, i: int) -> None:
        run = self.run
        task = run.task_name()
        stack = self._helpers.get(task, [])
        if stack and stack[-1] == i:
            stack.pop()
        sent = any(row[3] == "send.attempt" and i in row[11] for row in run.trace.rows[i:])
        if not sent:
            run.record(
                "helper.return",
                "bridge",
                {"sent": False},
                generation=run.pump_generation(),
                parents=[i],
                task=task,
            )

    def current_helper(self, task: str | None) -> int:
        stack = self._helpers.get(task)
        return stack[-1] if stack else 0
