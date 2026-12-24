"""V1: virtual waits, cancellation, timeouts and local ordering on the virtual loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agentsim.runtime.clock import (
    ClockError,
    UnsupportedLoopOperation,
    VirtualClock,
    VirtualLoop,
    seconds_to_us,
)
from agentsim.runtime.randomness import Stream
from agentsim.runtime.schedule import ChoiceTape, Scheduler
from agentsim.runtime.tasks import GateBoard, QuietError, TaskBook


class Rig:
    """The clock, scheduler and task book without any target."""

    def __init__(self, ties: list[int] | None = None) -> None:
        self.clock = VirtualClock()
        self.tape = ChoiceTape(ties or [], Stream(0, "test"))
        self.sched = Scheduler(lambda: self.clock.now_us, self.tape)
        self.items: dict[int, Any] = {}
        self.log: list[tuple[int, str]] = []

    def loop_factory(self) -> VirtualLoop:
        self.loop = VirtualLoop(self.clock, self._arm, self._cancel)
        self.gates = GateBoard(self.loop)
        self.tasks = TaskBook(self.loop, self.gates)
        self.loop.set_task_factory(self.tasks.factory)
        self.tasks._role_next = ("driver", {})
        return self.loop

    def _arm(self, when: int, handle: Any) -> None:
        for arg in handle._args or ():
            if isinstance(arg, asyncio.Future):
                self.gates.adopt(arg, "timer")
        self.items[id(handle)] = self.sched.add(f"timer@{when}", "timer", when, lambda: self.loop.fire(handle))

    def _cancel(self, handle: Any) -> None:
        item = self.items.pop(id(handle), None)
        if item is not None and not item.done:
            self.sched.cancel(item)

    def note(self, what: str) -> None:
        self.log.append((self.clock.now_us, what))

    async def drive(self) -> None:
        while True:
            await self.tasks.quiet()
            t = self.sched.next_time()
            if t is None:
                return
            if t > self.clock.now_us:
                self.tasks.assert_parked()
                self.clock.advance(t)
            enabled = self.sched.enabled(t)
            if enabled:
                self.sched.choose(enabled).run()

    def run(self, main: Callable[[Rig], Awaitable[None]]) -> list[tuple[int, str]]:
        async def body() -> None:
            await main(self)
            await self.drive()
            self.loop.set_task_factory(None)

        with asyncio.Runner(loop_factory=self.loop_factory) as runner:
            runner.run(body())
        return self.log


def test_sleep_costs_virtual_time_only() -> None:
    rig = Rig()

    async def sleeper(name: str, seconds: float) -> None:
        await asyncio.sleep(seconds)
        rig.note(name)

    async def main(r: Rig) -> None:
        r.tasks.spawn(sleeper("late", 0.5), "a")
        r.tasks.spawn(sleeper("early", 0.24), "b")

    assert rig.run(main) == [(240_000, "early"), (500_000, "late")]


def test_zero_sleep_is_a_real_yield_and_takes_no_time() -> None:
    rig = Rig()

    async def step(name: str) -> None:
        for k in range(3):
            rig.note(f"{name}{k}")
            await asyncio.sleep(0)

    async def main(r: Rig) -> None:
        r.tasks.spawn(step("a"), "a")
        r.tasks.spawn(step("b"), "b")

    assert [what for _, what in rig.run(main)] == ["a0", "b0", "a1", "b1", "a2", "b2"]
    assert rig.clock.now_us == 0


def test_timeout_and_cancelled_timer() -> None:
    rig = Rig()

    async def waits_too_long() -> None:
        try:
            async with asyncio.timeout(0.1):
                await rig.gates.future("never")
        except TimeoutError:
            rig.note("timed out")

    async def finishes_in_time() -> None:
        async with asyncio.timeout(0.3):
            await asyncio.sleep(0.05)
        rig.note("done")

    async def main(r: Rig) -> None:
        r.tasks.spawn(waits_too_long(), "a")
        r.tasks.spawn(finishes_in_time(), "b")

    assert rig.run(main) == [(50_000, "done"), (100_000, "timed out")]
    assert rig.sched.next_time() is None, "the unused 300 ms timer was cancelled, not left behind"


@pytest.mark.parametrize("first", [0, 1])
def test_cancellation_and_wakeup_at_the_same_tick_can_go_either_way(first: int) -> None:
    rig = Rig(ties=[first])

    async def sleeper() -> None:
        try:
            await asyncio.sleep(0.1)
            rig.note("woke")
        except asyncio.CancelledError:
            rig.note("cancelled")
            raise

    async def main(r: Rig) -> None:
        task = r.tasks.spawn(sleeper(), "a")
        r.sched.add("cancel", "cancel", 100_000, lambda: task.cancel() and None)

    assert rig.run(main) == [(100_000, ["cancelled", "woke"][first])]


def test_a_burst_of_zero_delay_callbacks_settles_before_time_moves() -> None:
    rig = Rig()
    seen: list[int] = []

    def chain(n: int) -> None:
        seen.append(rig.clock.now_us)
        if n:
            rig.loop.call_soon(chain, n - 1)

    async def main(r: Rig) -> None:
        r.sched.add("start", "x", 10, lambda: chain(50))
        r.sched.add("next", "x", 11, lambda: rig.note("next"))

    rig.run(main)
    assert seen == [10] * 51
    assert rig.log == [(11, "next")]


def test_an_unknown_wait_stops_the_run() -> None:
    rig = Rig()

    async def rogue() -> None:
        await asyncio.get_running_loop().create_future()

    async def main(r: Rig) -> None:
        r.tasks.spawn(rogue(), "rogue")
        r.sched.add("later", "x", 5, lambda: None)

    with pytest.raises(QuietError, match="rogue-1 is not parked"):
        rig.run(main)


def test_the_loop_never_waits_in_real_time() -> None:
    loop = VirtualLoop(VirtualClock(), lambda *_: None, lambda *_: None)
    try:
        with pytest.raises(ClockError, match="real time"):
            loop.run_until_complete(asyncio.Event().wait())
    finally:
        loop.close()


@pytest.mark.parametrize("name", ["create_connection", "run_in_executor", "add_reader", "subprocess_exec"])
def test_uncontrolled_loop_services_are_refused(name: str) -> None:
    loop = VirtualLoop(VirtualClock(), lambda *_: None, lambda *_: None)
    try:
        with pytest.raises(UnsupportedLoopOperation):
            getattr(loop, name)(None, None)
    finally:
        loop.close()


def test_ready_queue_order_matches_the_stock_loop() -> None:
    def order(loop: asyncio.AbstractEventLoop) -> list[int]:
        seen: list[int] = []

        async def body() -> None:
            for k in range(5):
                loop.call_soon(seen.append, k)
            loop.call_soon(lambda: loop.call_soon(seen.append, 99))
            for _ in range(4):
                await asyncio.sleep(0)

        loop.run_until_complete(body())
        loop.close()
        return seen

    assert order(VirtualLoop(VirtualClock(), lambda *_: None, lambda *_: None)) == order(asyncio.SelectorEventLoop())


def test_time_is_a_whole_number_of_microseconds() -> None:
    assert seconds_to_us(0.24) == 240_000
    assert seconds_to_us(0.0000005) == 0, "ties go to even"
    assert seconds_to_us(0.0000015) == 2
    assert seconds_to_us(-1) == 0
    clock = VirtualClock()
    clock.advance(7)
    with pytest.raises(ClockError):
        clock.advance(6)
