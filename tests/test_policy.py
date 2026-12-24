"""Search policies: shared domains, fair ties, legal mutants and a deterministic corpus."""

from __future__ import annotations

from collections import Counter
from fractions import Fraction
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentsim.config import Paths
from agentsim.contracts import Case
from agentsim.runtime.randomness import Stream
from agentsim.search.mutate import mutate
from agentsim.search.policies import CORPUS_LIMIT, POLICIES, AdaptivePolicy, SwarmPolicy, sample_genome, startup
from agentsim.world.compiler import EPISODES, MAX_EPISODES, compile_case

CATALOG = Paths.discover().catalog()
SEARCHED = [s for s in CATALOG if CATALOG[s]["stratum"] in "ABCD"]


@settings(max_examples=200, deadline=None)
@given(st.sampled_from(SEARCHED), st.integers(0, 2**64))
def test_every_sampled_genome_compiles(scenario: str, seed: int) -> None:
    genome = sample_genome(CATALOG[scenario], Stream(seed, "t"))
    case = compile_case(genome, CATALOG)
    Case.model_validate(case)
    assert compile_case(genome, CATALOG) == case, "compiling is a pure function"
    assert sum(f in EPISODES for f in genome["features"]) <= MAX_EPISODES


@settings(max_examples=150, deadline=None)
@given(st.sampled_from(SEARCHED), st.integers(0, 2**64))
def test_mutants_stay_legal(scenario: str, seed: int) -> None:
    draw = Stream(seed, "m")
    genome = sample_genome(CATALOG[scenario], draw)
    for _ in range(6):
        child = mutate(genome, [3, 1, 4], CATALOG[scenario], draw)
        if child is None:
            continue
        compile_case(child, CATALOG)
        assert child["scenario"] == scenario
        genome = child


def cell(policy: str, seed: int = 5, block: int = 0) -> Any:
    return POLICIES[policy](["S01", "S04", "S11"], CATALOG, seed, block, "upstream", "A")


def test_startup_cases_do_not_depend_on_the_policy() -> None:
    first = startup(["S01", "S04"], CATALOG, 5, 0, "upstream", "A")
    assert first == startup(["S01", "S04"], CATALOG, 5, 0, "upstream", "A")
    assert first != startup(["S01", "S04"], CATALOG, 5, 1, "upstream", "A")
    assert [g["scenario"] for g in first] == ["S01", "S04"]


def test_random_draws_templates_and_features_evenly() -> None:
    policy = cell("random")
    drawn = [policy.propose(0) for _ in range(3000)]
    counts = Counter(g["scenario"] for g in drawn)
    assert all(900 < n < 1100 for n in counts.values())
    s04 = [g for g in drawn if g["scenario"] == "S04"]
    share = sum("jitter" in g["features"] for g in s04) / len(s04)
    assert 0.44 < share < 0.56, "a setting feature is present half of the time"


def test_race_offsets_cluster_around_the_named_instants() -> None:
    draw = Stream(3, "race")
    values = [sample_genome(CATALOG["S01"], draw)["params"]["cut_us"] for _ in range(2000)]
    near = sum(min(abs(v - m) for m in (1000, 20_000, 100_000)) <= 20_000 for v in values)
    assert near / len(values) > 0.45
    assert all(0 <= v <= 1_000_000 for v in values)


def test_swarm_masks_only_remove_and_share_the_budget() -> None:
    policy = cell("swarm")
    assert isinstance(policy, SwarmPolicy)
    assert len(policy.masks) == 8 and len(set(policy.masks)) == 8
    for _ in range(400):
        genome = policy.propose(0)
        assert set(genome["features"]) <= policy.masks[policy._current]
        policy.learn(genome, [], {}, Fraction(0), 1 + len(genome["features"]))
    assert max(policy.spent) - min(policy.spent) <= 12


def features(tag: str) -> Any:
    return {f: frozenset([tag]) for f in ("transition", "order", "cross", "timing")}


def test_the_corpus_keeps_novelty_and_drops_repeats() -> None:
    policy = cell("adaptive")
    assert isinstance(policy, AdaptivePolicy)
    genome = policy.propose(0)
    policy.learn(genome, [], features("a"), Fraction(0), 1)
    policy.learn(genome, [], features("a"), Fraction(0), 1)
    assert len(policy.corpus) == 1 and policy.suppressed == 1
    policy.learn(genome, [], features("a"), Fraction(1, 2), 1)
    assert len(policy.corpus) == 2, "closer to the goal than anything before"
    # First entry: nothing to compare with, so distance 1; all four families new; no progress.
    assert policy.corpus[0].score == (Fraction(1, 20) + 1) * Fraction(1, 4)
    # Third: identical behaviour, half-way progress.
    assert policy.corpus[1].score == Fraction(1, 20) * (Fraction(1, 4) + Fraction(3, 8))


def test_eviction_is_deterministic_and_protects_templates() -> None:
    def fill() -> list[tuple[str, int]]:
        policy = cell("adaptive")
        assert isinstance(policy, AdaptivePolicy)
        draw = Stream(9, "corpus")
        lonely = sample_genome(CATALOG["S11"], draw)
        policy.learn(lonely, [], features("lonely"), Fraction(0), 1)
        for k in range(CORPUS_LIMIT + 40):
            genome = sample_genome(CATALOG["S01"], draw)
            policy.learn(genome, [], features(f"f{k}"), Fraction(k % 5, 5), 1)
        return [(e.genome["scenario"], e.order) for e in policy.corpus]

    kept = fill()
    assert len(kept) == CORPUS_LIMIT and kept == fill()
    assert ("S11", 1) in kept, "the only representative of a template survives"


@pytest.mark.parametrize("name", sorted(POLICIES))
def test_a_policy_is_reproducible(name: str) -> None:
    def run() -> list[Any]:
        policy, out = cell(name), []
        for k in range(60):
            genome = policy.propose(0)
            out.append(genome)
            policy.learn(genome, [k, 1], features(f"x{k % 9}"), Fraction(k % 4, 4), 10)
        return out

    assert run() == run()


def test_history_is_private_to_a_cell() -> None:
    left, right = cell("adaptive"), cell("adaptive")
    left.learn(left.propose(0), [], features("a"), Fraction(1), 1)
    assert right.corpus == [] and not any(right.seen.values())


def test_a_named_choice_can_change_to_any_other_name() -> None:
    """Found in the pilot: stepping through a list of names kept most of them out of reach."""
    from agentsim.search.mutate import _step

    domain = CATALOG["S21"]["params"]["failure"]
    draw = Stream(8, "names")
    reached = {_step(domain, "closed_ok", draw) for _ in range(400)}
    assert reached == set(domain["values"]) - {"closed_ok"}
    sizes = CATALOG["S08"]["params"]["chunk_ms"]
    assert {_step(sizes, 240, draw) for _ in range(100)} == {160, 480}, "sizes still move to a neighbour"
