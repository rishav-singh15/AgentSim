"""V1: the scheduler reaches every legal order of a tiny world, and no other."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from itertools import pairwise, product

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentsim.runtime.randomness import Stream
from agentsim.runtime.schedule import ChoiceTape, ScheduleError, Scheduler
from tests.support.enumerator import legal_orders


def explore(build: Callable[[Scheduler, Callable[[str], Callable[[], None]]], None]) -> set[tuple[str, ...]]:
    """Every order the scheduler produces, by walking the full tree of tie draws."""
    found: set[tuple[str, ...]] = set()
    frontier: list[list[int]] = [[]]
    while frontier:
        prefix = frontier.pop()
        now = [0]
        order: list[str] = []
        tape = ChoiceTape([*prefix, *[0] * 20], Stream(0, "x"))
        sched = Scheduler(lambda now=now: now[0], tape)
        build(sched, lambda name, order=order: lambda: order.append(name))
        while (t := sched.next_time()) is not None:
            now[0] = t
            enabled = sched.enabled(t)
            if enabled:
                sched.choose(enabled).run()
        found.add(tuple(order))
        for depth in range(len(prefix), len(tape.log)):
            width = len(tape.log[depth]["available_keys"])
            taken = [entry["raw_draw"] for entry in tape.log[:depth]]
            frontier += [[*taken, other] for other in range(1, width)]
    return found


def test_three_independent_releases_have_six_orders() -> None:
    def build(s: Scheduler, do: Callable[[str], Callable[[], None]]) -> None:
        for name in "abc":
            s.add(name, "x", 5, do(name))

    assert explore(build) == legal_orders("abc", {})
    assert len(legal_orders("abc", {})) == 6


def test_a_chain_of_two_and_a_free_third_have_three_orders() -> None:
    def build(s: Scheduler, do: Callable[[str], Callable[[], None]]) -> None:
        def first() -> None:
            do("a")()
            s.add("b", "x", 5, do("b"))

        s.add("a", "x", 5, first)
        s.add("c", "x", 5, do("c"))

    assert explore(build) == legal_orders("abc", {"b": ["a"]})
    assert len(legal_orders("abc", {"b": ["a"]})) == 3


def test_two_ordered_pairs_have_six_orders() -> None:
    def build(s: Scheduler, do: Callable[[str], Callable[[], None]]) -> None:
        for stream, names in (("one", "ab"), ("two", "cd")):
            for name in names:
                s.add(name, "x", 5, do(name), stream=stream)

    want = legal_orders("abcd", {"b": ["a"], "d": ["c"]})
    assert explore(build) == want
    assert len(want) == 6


def test_provider_events_race_only_across_tie_groups() -> None:
    def build(s: Scheduler, do: Callable[[str], Callable[[], None]]) -> None:
        for name, group in (("x0", "X"), ("x1", "X"), ("notice", "u1")):
            s.add(name, "x", 5, do(name), stream="model", commit_us=5, tie_group=group)

    assert explore(build) == legal_orders(["x0", "x1", "notice"], {"x1": ["x0"]})


@given(st.lists(st.tuples(st.integers(0, 40), st.integers(0, 60)), min_size=1, max_size=12))
def test_a_message_never_overtakes_an_earlier_one(plan: list[tuple[int, int]]) -> None:
    """Commit times and delays are arbitrary; arrival order must still be commit order."""
    now = [0]
    arrived: list[tuple[int, int]] = []
    sched = Scheduler(lambda: now[0], ChoiceTape([], Stream(1, "x")))
    commits = sorted(c for c, _ in plan)
    for index, commit in enumerate(commits):
        delay = plan[index][1]

        def send(index: int = index, delay: int = delay) -> None:
            sched.add(f"m{index}", "m", now[0] + delay, lambda: arrived.append((now[0], index)), stream="s")

        sched.add(f"c{index}", "c", commit, send, internal=True)
    while (t := sched.next_time()) is not None:
        assert t >= now[0]
        now[0] = t
        if (item := sched.pop_internal(t)) is not None:
            item.run()
            continue
        enabled = sched.enabled(t)
        assert len(enabled) <= 1, "one stream offers one head"
        if enabled:
            sched.choose(enabled).run()
    assert [i for _, i in arrived] == list(range(len(plan)))
    assert all(a <= b for (a, _), (b, _) in pairwise(arrived))
    for (at, index), commit in zip(arrived, commits):
        assert at >= commit + plan[index][1]


def test_anchored_nodes_wait_for_every_parent() -> None:
    now = [0]
    sched = Scheduler(lambda: now[0], ChoiceTape([], Stream(1, "x")))
    ready: list[int] = []
    sched.wait("n", 100, [["p", 30], ["q", 5]], ready.append)
    now[0] = 90
    sched.observe("p")
    assert ready == [] and "n" in sched.unreleased
    now[0] = 110
    sched.observe("q")
    assert ready == [120], "the latest of 100, 90+30 and 110+5"
    sched.observe("p")
    assert ready == [120], "an anchor counts once"


def test_replay_refuses_a_changed_choice_set() -> None:
    recorded = ChoiceTape([1], Stream(0, "x"))
    assert recorded.choose("tie", ["a", "b"]) == 1
    again = ChoiceTape([], Stream(0, "x"), recorded.log)
    assert again.choose("tie", ["a", "b"]) == 1 and again.finished()
    with pytest.raises(ScheduleError, match="different domain"):
        ChoiceTape([], Stream(0, "x"), recorded.log).choose("tie", ["a", "c"])
    with pytest.raises(ScheduleError, match="unrecorded"):
        again.choose("tie", ["a", "b"])


def test_the_past_is_closed() -> None:
    sched = Scheduler(lambda: 10, ChoiceTape([], Stream(0, "x")))
    with pytest.raises(ScheduleError, match="in the past"):
        sched.add("x", "x", 9, lambda: None)


def test_named_draws_are_stable_and_unbiased() -> None:
    first, second = Stream(7, "ties", 3), Stream(7, "ties", 3)
    Stream(7, "other").below(1000)
    assert [first.below(1000) for _ in range(5)] == [second.below(1000) for _ in range(5)]
    counts = [0] * 6
    draw = Stream(1, "fair")
    for _ in range(60_000):
        counts[draw.below(6)] += 1
    expected = 10_000
    chi = sum((c - expected) ** 2 / expected for c in counts)
    assert chi < 20.5, "99.9% point of chi-squared with five degrees of freedom"
    assert Stream(1, "a", "bc").below(1 << 60) != Stream(1, "ab", "c").below(1 << 60)


#: Frozen so that a change to the generator cannot pass unnoticed.
VECTORS = {(0, "ties"): (1763706281, 1401645429), (2**128 - 1, "x"): (3977332907, 3362850671)}


def test_fixed_vectors_and_their_published_construction() -> None:
    for (seed, name), want in VECTORS.items():
        stream = Stream(seed, name)
        assert (stream.below(1 << 32), stream.below(1 << 32)) == want
        label = b"s" + name.encode()
        prefix = sha256(b"agentsim-draw-v1" + seed.to_bytes(16, "big") + len(label).to_bytes(4, "big") + label).digest()
        by_hand = [
            int.from_bytes(sha256(prefix + k.to_bytes(8, "big")).digest()[:8], "big") % (1 << 32) for k in (0, 1)
        ]
        assert tuple(by_hand) == want


def test_explore_helper_is_exhaustive() -> None:
    """The tree walk itself: three binary draws give eight distinct paths."""

    def build(s: Scheduler, do: Callable[[str], Callable[[], None]]) -> None:
        for t, pair in ((1, "ab"), (2, "cd"), (3, "ef")):
            for name in pair:
                s.add(name, "x", t, do(name))

    want = {tuple("".join(p)) for p in product(("ab", "ba"), ("cd", "dc"), ("ef", "fe"))}
    assert explore(build) == want
