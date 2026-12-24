"""Behavioural projection: exact distances, and nothing private leaks into it."""

from __future__ import annotations

from fractions import Fraction

from agentsim.search.features import FAMILIES, GOAL_PREDICATES, _bin, distance, extract, timeline_digest
from agentsim.wire import event_from_row
from tests.support.reference import Script, case
from tests.test_oracle import SCRIPTS


def feature_set(name: str) -> dict:
    rows, config = SCRIPTS[name]()
    return extract([event_from_row(r) for r in rows], config)


def test_distance_is_the_mean_jaccard_distance() -> None:
    a = {"transition": frozenset("abc"), "order": frozenset("xy"), "cross": frozenset(), "timing": frozenset("p")}
    b = {"transition": frozenset("bcd"), "order": frozenset("xy"), "cross": frozenset(), "timing": frozenset("q")}
    # 1 - 2/4, 0, two empty sets are identical, 1
    assert distance(a, b) == (Fraction(1, 2) + 0 + 0 + 1) / 4
    assert distance(a, a) == 0
    assert distance(a, b, ("transition", "order")) == Fraction(1, 4)


def test_same_behaviour_same_features_despite_ids_and_shift() -> None:
    def script(shift: float, bot_suffix: str) -> list:
        s = Script().call().at(100 + shift)
        s.chunk("X", 2400)
        s.at(200 + shift)
        h = s.consume("audio_interrupted", "X", s.noticed("u1", "X"))
        s.discard(h)
        s.command(h, "interrupt")
        rows = s.at(400 + shift).end()
        for r in rows:
            r[5] = f"b{bot_suffix}"
        return [event_from_row(r) for r in rows]

    one, two = extract(script(0, "1"), case()), extract(script(333, "77"), case())
    assert one == two and timeline_digest(one) == timeline_digest(two)


def test_different_behaviour_is_visible() -> None:
    assert distance(feature_set("clear in time"), feature_set("no control connection")) > 0
    assert distance(feature_set("staged tail discarded"), feature_set("staged tail leaks into the next reply")) > 0


def test_time_bins_are_signed_and_closed_on_the_right() -> None:
    assert [_bin(x) for x in (0, 1, 1000, 1001, -20_000, 20_001, 250_000, 250_001)] == [
        "0", "+1", "+1", "+5", "-20", "+50", "+250", "+far",
    ]  # fmt: skip


def test_features_carry_no_identities() -> None:
    text = repr(feature_set("old audio comes back after the clear"))
    assert set(FAMILIES) == set(feature_set("clear in time"))
    for private in ("u1", "'X'", "pump-1", "h1", "FAIL", "@1|"):
        assert private not in text


def test_goals_name_situations_not_failures(catalog: dict) -> None:
    for spec in catalog.values():
        assert set(spec["goal"]) <= GOAL_PREDICATES, spec["id"]
