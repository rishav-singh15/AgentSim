"""A virtual clock and an asyncio loop that can only move when the harness moves it.

``VirtualLoop`` is an ordinary CPython selector loop with three public seams
replaced: ``time()``, the timer calls, and the selector it is constructed with.
The ready queue, ``call_soon`` order and the private step function are untouched,
so coroutines run exactly as CPython would run them between two releases.
"""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Callable
from typing import Any

from agentsim.wire import MAX_TIME_US


class ClockError(RuntimeError):
    """Virtual time was used in a way the harness cannot control."""


class UnsupportedLoopOperation(ClockError):
    """Code under test asked the loop for something that cannot be made deterministic."""


class VirtualClock:
    __slots__ = ("now_us",)

    def __init__(self) -> None:
        self.now_us = 0

    def advance(self, t_us: int) -> None:
        if t_us < self.now_us:
            raise ClockError(f"time would run backwards: {self.now_us} -> {t_us}")
        if t_us > MAX_TIME_US:
            raise ClockError(f"virtual time {t_us} exceeds the contract maximum")
        self.now_us = t_us


def seconds_to_us(seconds: float) -> int:
    """Nearest microsecond, ties to even. Negative waits become zero."""
    return max(0, round(seconds * 1_000_000))


class _NoWaitSelector(selectors.BaseSelector):
    """Accepts the loop's internal self-pipe and refuses to wait for anything."""

    def __init__(self) -> None:
        self._map: dict[Any, selectors.SelectorKey] = {}

    def register(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        key = selectors.SelectorKey(fileobj, fileobj, events, data)
        self._map[fileobj] = key
        return key

    def unregister(self, fileobj: Any) -> selectors.SelectorKey:
        return self._map.pop(fileobj)

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        if timeout is None or timeout > 0:
            raise ClockError("the loop tried to wait in real time: something is not gated")
        return []

    def get_map(self) -> dict[Any, selectors.SelectorKey]:
        return self._map

    def get_key(self, fileobj: Any) -> selectors.SelectorKey:
        return self._map[fileobj]

    def close(self) -> None:
        self._map.clear()


TimerHook = Callable[[int, asyncio.TimerHandle], None]


class VirtualLoop(asyncio.SelectorEventLoop):
    """Selector loop on virtual time. Timers are handed to the scheduler, never fired here."""

    def __init__(self, clock: VirtualClock, arm: TimerHook, cancelled: Callable[[Any], None]) -> None:
        self._sim_clock = clock
        self._sim_arm = arm
        self._sim_cancelled = cancelled
        self.soon_calls = 0
        super().__init__(_NoWaitSelector())

    def time(self) -> float:
        return self._sim_clock.now_us / 1_000_000

    def call_soon(  # type: ignore[override]
        self, callback: Any, *args: Any, context: Any = None
    ) -> asyncio.Handle:
        self.soon_calls += 1
        return super().call_soon(callback, *args, context=context)

    def _sim_timer(self, when_us: int, callback: Any, args: Any, context: Any) -> asyncio.TimerHandle:
        self._check_closed()  # type: ignore[attr-defined]
        handle = asyncio.TimerHandle(when_us / 1_000_000, callback, args, self, context)
        handle._scheduled = True  # type: ignore[attr-defined]
        self._sim_arm(when_us, handle)
        return handle

    def call_later(  # type: ignore[override]
        self, delay: float, callback: Any, *args: Any, context: Any = None
    ) -> asyncio.TimerHandle:
        return self._sim_timer(self._sim_clock.now_us + seconds_to_us(delay), callback, args, context)

    def call_at(  # type: ignore[override]
        self, when: float, callback: Any, *args: Any, context: Any = None
    ) -> asyncio.TimerHandle:
        when_us = max(self._sim_clock.now_us, seconds_to_us(when))
        return self._sim_timer(when_us, callback, args, context)

    def _timer_handle_cancelled(self, handle: Any) -> None:
        self._sim_cancelled(handle)

    def fire(self, handle: Any) -> bool:
        """Queue a due timer exactly as the stock loop would. False when it was cancelled."""
        handle._scheduled = False
        if handle.cancelled():
            return False
        self._ready.append(handle)  # type: ignore[attr-defined]
        return True

    def ready_count(self) -> int:
        return len(self._ready)  # type: ignore[attr-defined]


def _refuse(name: str) -> Callable[..., Any]:
    def refused(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise UnsupportedLoopOperation(f"loop.{name} is not available on virtual time")

    refused.__name__ = name
    return refused


for _name in (
    "add_reader",
    "add_writer",
    "add_signal_handler",
    "connect_accepted_socket",
    "connect_read_pipe",
    "connect_write_pipe",
    "create_connection",
    "create_datagram_endpoint",
    "create_server",
    "create_unix_connection",
    "create_unix_server",
    "getaddrinfo",
    "getnameinfo",
    "run_in_executor",
    "sendfile",
    "sock_accept",
    "sock_connect",
    "sock_recv",
    "sock_sendall",
    "start_tls",
    "subprocess_exec",
    "subprocess_shell",
):
    setattr(VirtualLoop, _name, _refuse(_name))
