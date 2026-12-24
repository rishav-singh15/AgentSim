"""V8: the reducer keeps the right failure, claims only what it checked, and edits only stimuli."""

from __future__ import annotations

import copy
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from agentsim.evidence.shrink import FAIL, PASS, UNRESOLVED, Reducer, cost, rebased, without
from agentsim.world.compiler import compile_case, load_catalog, plain_genome

SIG = "R3-stage@1|a|b|c|d|bridge|"
OTHER = "R3-stage@1|a|b|c|OTHER|bridge|"


class FakeLab:
    """Answers with a rule about the stimulus instead of running anything."""

    def __init__(self, rule: Callable[[dict[str, Any]], Any]) -> None:
        self.rule = rule
        self.runs = 0

    def run(self, case: dict[str, Any], lane: str) -> Any:
        self.runs += 1
        answer = self.rule(case)
        invalid = answer is None
        found = [] if invalid else answer
        digest = f"{case['case_id']}{self.runs if answer == 'flaky' else ''}"
        return SimpleNamespace(
            valid=not invalid,
            termination="complete",
            digest=digest,
            signatures=[SIG] if answer == "flaky" else found,
            choices=[],
        )


def keys(case: dict[str, Any]) -> set[str]:
    return {n["key"] for n in case["graph"]}


@pytest.fixture
def busy(catalog: dict) -> dict[str, Any]:
    """A case full of irrelevant extras."""
    genome = plain_genome("S01", features=("extra_speaker", "extra_tool", "pacing", "extra_tail"))
    return compile_case(genome, catalog)


def test_irrelevant_episodes_disappear(busy: dict[str, Any]) -> None:
    lab = FakeLab(lambda c: [SIG] if {"X.3", "u1.notice"} <= keys(c) else [])
    small, report = Reducer(lab, "upstream", SIG, max_tests=5000).reduce(busy)
    assert report["one_minimal"] and not report["stopped_early"]
    optional = {n["key"] for n in small["graph"] if not n["required"]}
    assert optional == {"X.3", "u1.notice"}, "everything else was removable"
    assert small["settings"]["pace_ms"] == 0
    assert report["original_events"] == len(busy["graph"]) > 120


def test_removal_takes_dependents_along(busy: dict[str, Any]) -> None:
    assert not {k for k in keys(without(busy, {"X.0"})) if k.startswith("X.")}, "X's chunks all follow the first"
    kept = rebased(busy, "X.0")
    later = next(n for n in kept["graph"] if n["key"] == "X.1")
    assert later["parents"] == [["model.connected:1", 150_000 + 20_000]], "bypassing keeps the timing"
    assert busy["graph"][0]["key"] in keys(kept)


def test_nonmonotone_failure_still_ends_one_minimal(busy: dict[str, Any]) -> None:
    """The failure needs an odd number of X chunks, so bigger steps can fail while single ones pass."""

    def rule(c: dict[str, Any]) -> list[str]:
        n = sum(k.startswith("X.") and k != "X.done" for k in keys(c))
        return [SIG] if n % 2 == 1 and n >= 3 else []

    small, report = Reducer(FakeLab(rule), "upstream", SIG, max_tests=20_000, max_cpu_s=120).reduce(
        compile_case(plain_genome("S04", {"chunk_ms": 240, "threshold": 1}), _catalog())
    )
    left = sum(k.startswith("X.") for k in keys(small))
    assert left % 2 == 1
    assert report["one_minimal"]


def _catalog() -> dict[str, Any]:
    from agentsim.config import Paths

    return load_catalog(Paths.discover().scenarios)


def test_a_different_failure_is_not_accepted(busy: dict[str, Any]) -> None:
    """With the tool the wanted failure appears; without it a look-alike does."""
    lab = FakeLab(lambda c: [SIG] if "extra" in keys(c) else [OTHER])
    small, _ = Reducer(lab, "upstream", SIG).reduce(busy)
    assert "extra" in keys(small)


def test_flaky_and_invalid_candidates_are_unresolved(busy: dict[str, Any]) -> None:
    reducer = Reducer(FakeLab(lambda c: "flaky"), "upstream", SIG)
    assert reducer.test(busy) == UNRESOLVED
    assert Reducer(FakeLab(lambda c: None), "upstream", SIG).test(busy) == UNRESOLVED
    assert Reducer(FakeLab(lambda c: []), "upstream", SIG).test(busy) == PASS
    assert Reducer(FakeLab(lambda c: [SIG]), "upstream", SIG).test(busy) == FAIL
    with pytest.raises(ValueError, match="does not reproduce"):
        Reducer(FakeLab(lambda c: "flaky"), "upstream", SIG).reduce(busy)


def test_an_unresolved_deletion_withholds_the_minimal_claim(busy: dict[str, Any]) -> None:
    """Removing u1.notice breaks the apparatus instead of answering the question."""

    def rule(c: dict[str, Any]) -> list[str] | None:
        return [SIG] if "u1.notice" in keys(c) else None

    _, report = Reducer(FakeLab(rule), "upstream", SIG, max_tests=5000).reduce(busy)
    assert report["one_minimal"] is False
    assert report["unresolved_deletions"] == ["u1.notice"]


def test_the_budget_is_reported(busy: dict[str, Any]) -> None:
    _, report = Reducer(FakeLab(lambda c: [SIG]), "upstream", SIG, max_tests=5).reduce(busy)
    assert report["stopped_early"]


def test_required_events_and_outputs_are_untouched(busy: dict[str, Any]) -> None:
    before = copy.deepcopy(busy)
    small, _ = Reducer(FakeLab(lambda c: [SIG]), "upstream", SIG, max_tests=5000).reduce(busy)
    assert busy == before, "the input case is not modified"
    assert {n["key"] for n in busy["graph"] if n["required"]} <= keys(small)
    assert all(n["kind"] not in ("render.span", "send.attempt") for n in small["graph"])
    assert cost(small) < cost(busy)
