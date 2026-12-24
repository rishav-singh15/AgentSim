"""Task ownership, wait causes and the quiet-point test.

Virtual time may only move when every task is parked on something the harness
knows about. ``TaskBook`` names each task as it is created, and explains what each
living task is waiting for. An unexplained wait stops the run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from typing import Any

from agentsim.runtime.clock import VirtualLoop


class QuietError(RuntimeError):
    """The program under test is waiting on something the harness does not control."""


class _Turn:
    """Awaiting this gives every handle already in the ready queue one turn."""

    def __await__(self) -> Any:
        yield


class GateBoard:
    """Futures the harness created on purpose, each with a readable cause."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._causes: dict[int, tuple[asyncio.Future[Any], str]] = {}

    def future(self, cause: str) -> asyncio.Future[Any]:
        fut = self._loop.create_future()
        self._causes[id(fut)] = (fut, cause)
        return fut

    def adopt(self, fut: asyncio.Future[Any], cause: str) -> None:
        self._causes[id(fut)] = (fut, cause)

    def open(self, fut: asyncio.Future[Any], value: Any = None) -> None:
        self._causes.pop(id(fut), None)
        if not fut.done():
            fut.set_result(value)

    def fail(self, fut: asyncio.Future[Any], error: BaseException) -> None:
        self._causes.pop(id(fut), None)
        if not fut.done():
            fut.set_exception(error)

    def cause(self, fut: Any) -> str | None:
        entry = self._causes.get(id(fut))
        return entry[1] if entry is not None and entry[0] is fut else None


class TaskInfo:
    __slots__ = ("detail", "done_seen", "name", "ordinal", "role", "task")

    def __init__(self, task: asyncio.Task[Any], role: str, ordinal: int, name: str) -> None:
        self.task = task
        self.role = role
        self.ordinal = ordinal
        self.name = name
        self.done_seen = False
        self.detail: dict[str, Any] = {}


#: Coroutines the pinned target creates by itself, by qualified name.
KNOWN_TARGET_TASKS = {
    "RealtimeMeetingBridge._pump_model_events": "pump",
    "AgentBase.get_all_tools": "sdk",
    "AgentBase.get_all_tools.<locals>._check_tool_enabled": "sdk",
    "AgentBase.get_mcp_tools": "sdk",
    "RealtimeAgent.get_system_prompt": "sdk",
    "RealtimeSession._get_handoffs": "sdk",
}


class TaskBook:
    def __init__(self, loop: VirtualLoop, gates: GateBoard) -> None:
        self._loop = loop
        self._gates = gates
        self._counts: dict[str, int] = {}
        self._role_next: tuple[str, dict[str, Any]] | None = None
        self.infos: list[TaskInfo] = []
        self._by_task: dict[asyncio.Task[Any], TaskInfo] = {}
        self.on_spawn: Callable[[TaskInfo], None] = lambda info: None
        self.on_done: Callable[[TaskInfo], None] = lambda info: None
        self.extra_waits: Callable[[Any], str | None] = lambda fut: None
        self.unknown: list[str] = []

    def factory(self, loop: Any, coro: Coroutine[Any, Any, Any], context: Any = None) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.Task(coro, loop=loop, context=context)
        if self._role_next is not None:
            role, detail = self._role_next
            self._role_next = None
        else:
            qualname = getattr(coro, "__qualname__", type(coro).__name__)
            detail = {}
            role = KNOWN_TARGET_TASKS.get(qualname, "")
            if not role:
                role = "unknown"
                self.unknown.append(qualname)
        ordinal = self._counts.get(role, 0) + 1
        self._counts[role] = ordinal
        info = TaskInfo(task, role, ordinal, f"{role}-{ordinal}")
        info.detail = detail
        self.infos.append(info)
        self._by_task[task] = info
        self.on_spawn(info)
        return task

    def spawn(self, coro: Coroutine[Any, Any, Any], role: str, **detail: Any) -> asyncio.Task[Any]:
        self._role_next = (role, detail)
        return self._loop.create_task(coro)

    def current(self) -> TaskInfo | None:
        try:
            task = asyncio.current_task(self._loop)
        except RuntimeError:
            return None
        return self._by_task.get(task) if task is not None else None

    def find(self, role: str, **detail: Any) -> TaskInfo | None:
        for info in reversed(self.infos):
            if info.role == role and all(info.detail.get(k) == v for k, v in detail.items()):
                return info
        return None

    def living(self) -> Iterable[TaskInfo]:
        return (info for info in self.infos if info.role != "driver" and not info.task.done())

    def sweep(self) -> None:
        """Report tasks that finished since the last quiet point."""
        for info in self.infos:
            if not info.done_seen and info.task.done():
                info.done_seen = True
                self.on_done(info)

    def why(self, info: TaskInfo) -> str | None:
        """Readable wait cause, or None when the harness cannot explain it."""
        waiter = getattr(info.task, "_fut_waiter", None)
        if waiter is None:
            return None
        return self._gates.cause(waiter) or self.extra_waits(waiter)

    def assert_parked(self) -> None:
        for info in self.living():
            if self.why(info) is None:
                raise QuietError(f"{info.name} is not parked on a known wait")

    async def quiet(self, max_turns: int = 10_000) -> int:
        """Run local work until two consecutive turns change nothing. Returns the turn count."""
        loop = self._loop
        still = 0
        turns = 0
        while still < 2:
            before = loop.soon_calls
            await _Turn()
            turns += 1
            # The driver's own wake-up is exactly one call_soon.
            if loop.soon_calls == before + 1 and loop.ready_count() == 0:
                still += 1
            else:
                still = 0
            if turns > max_turns:
                raise QuietError("local work did not settle within the turn limit")
        self.sweep()
        return turns
