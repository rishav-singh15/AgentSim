"""V9: statistics and campaign tables against small datasets whose answers were worked out by hand."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from agentsim.evidence.signatures import Registry, RegistryError
from agentsim.search import analysis
from agentsim.search.analysis import (
    CohortError,
    bootstrap_mean,
    detectable_effect,
    exact_binomial,
    holm,
    paired,
    percentile_rank,
    planning,
    sign_flip,
    sign_test,
)

CAUSE = "R3-stage@1|surviving-tail|t|staging-buffer|x|bridge|"
TWIN = "R3-stage@1|surviving-tail|t2|staging-buffer|x|bridge|"
OTHER = "L1-task@1|stranded-pump|t|pump|x|bridge|"
NOISE = "R3-yield@1|late-yield|slow|platform-queue|played|script|"
NEW = "R3-hold@1|started|unknown|platform-queue|played|bridge|"

REGISTRY = Registry(
    {
        "families": [
            {"id": "tail", "stage": "adjudicated", "counted": True, "patterns": [{"rule": "R3-stage"}]},
            {"id": "pump", "stage": "adjudicated", "counted": True, "patterns": [{"rule": "L1-task"}]},
            {"id": "script", "stage": "simulator", "counted": False, "patterns": [{"category": "script"}]},
        ]
    }
)

PLAN: dict[str, Any] = {
    "schema_version": 1,
    "id": "toy",
    "kind": "upstream",
    "arms": ["random", "adaptive"],
    "blocks": 2,
    "seed": 1,
    "cpu_ms_per_cell": 10_000,
    "cells": [
        {"id": "A", "lane": "upstream", "stratum": "A", "templates": ["S01"]},
        {"id": "B", "lane": "upstream", "stratum": "B", "templates": ["S07"]},
    ],
}
GENOME = {"scenario": "S01", "params": {}, "features": [], "ties": [], "tie_seed": "0" * 32}


def witness(cpu_s: float, ordinal: int = 0, wall_s: float | None = None) -> dict[str, Any]:
    return {
        "attempt": ordinal,
        "ordinal": ordinal,
        "cpu_ns": int(cpu_s * 1e9),
        "wall_ns": int((wall_s if wall_s is not None else cpu_s) * 1e9),
        "genome": GENOME,
        "trace_digest": "ab" * 32,
    }


def cell(
    block: int, arm: str, stratum: str, first: dict[str, dict[str, Any]], *, invalid: int = 0, ended: str = "budget",
    spent_s: float = 10.0, policy_s: float = 0.0, lane: str = "upstream", kill: dict[str, Any] | None = None,
) -> dict[str, Any]:  # fmt: skip
    valid = 4
    counts = {"transition": 3, "order": 2, "cross": 1, "timing": 1, "timelines": 4}
    return {
        "experiment_id": "toy", "block": block, "policy": arm, "lane": lane, "stratum": stratum,
        "templates": ["S01"], "budget_ns": 10_000_000_000, "spent_ns": int(spent_s * 1e9), "overrun_ns": 0,
        "wall_ns": int(spent_s * 1e9), "policy_ns": int(policy_s * 1e9), "ended": ended,
        "attempts": valid + invalid, "valid": valid,
        "invalid": [{"attempt": valid + k, "reason": "TraceFull"} for k in range(invalid)],
        "bounded": [], "rejected_proposals": 0, "goals": 1, "coverage": counts,
        "coverage_at": {str(p): counts for p in (10, 25, 50, 100)},
        "signatures": sorted(first), "first": first, "kill": kill, "shared_candidates": 0, "masks": [], "mask_ns": [],
        "runs": {"cost_us": [1] * (valid + invalid), "scenario": [0] * valid, "signatures": [[]] * valid,
                 "fresh": [0] * valid, "mask": [-1] * valid},
        "traces": "00000000" * valid,
    }  # fmt: skip


def union(block: int, arm: str, transitions: int, orders: int) -> dict[str, Any]:
    both = {"transition": transitions, "order": orders, "cross": 1, "timing": 1, "timelines": 4}
    return {"experiment_id": "toy", "block": block, "policy": arm, "union": both, "cold_start_ns": 1_000_000_000}


def toy() -> list[dict[str, Any]]:
    """Two blocks with two strata of 10 s each. Campaign time is twice the time within a slice.

    ====== ======== ============================================== =======================
    block  arm      found                                           campaign time, CPU s
    ====== ======== ============================================== =======================
    0      random   tail in A at 4 s                                tail 8
    0      adaptive tail in A at 6 s and, by another signature,     tail 4, pump 6
                    at 2 s; pump in B at 3 s
    1      random   nothing that counts, only noise                 -
    1      adaptive pump in A at 5 s                                pump 10
    ====== ======== ============================================== =======================
    """
    return [
        cell(0, "random", "A", {CAUSE: witness(4, 2)}),
        cell(0, "random", "B", {NOISE: witness(1)}),
        cell(0, "adaptive", "A", {CAUSE: witness(6, 3), TWIN: witness(2, 1)}, policy_s=1.0),
        cell(0, "adaptive", "B", {OTHER: witness(3, 1), NEW: witness(9, 3)}),
        cell(1, "random", "A", {}, invalid=2, spent_s=6.0, ended="wall"),
        cell(1, "random", "B", {NOISE: witness(2)}),
        cell(1, "adaptive", "A", {OTHER: witness(5, 2)}),
        cell(1, "adaptive", "B", {}),
        union(0, "random", 10, 5),
        union(0, "adaptive", 14, 5),
        union(1, "random", 12, 7),
        union(1, "adaptive", 13, 6),
    ]


def tables(**options: Any) -> dict[str, Any]:
    return analysis.upstream_tables(PLAN, toy(), REGISTRY, seed=3, **({"primary_slice_s": 2.0} | options))


def test_counts_use_causes_not_signatures() -> None:
    t = tables()
    assert (t["primary_cpu_s"], t["horizon_cpu_s"]) == (4.0, 20.0)
    assert t["counts"]["end"] == {"random": [1.0, 0.0], "adaptive": [2.0, 1.0]}, "two signatures, one cause"
    assert t["counts"]["primary"] == {"random": [0.0, 0.0], "adaptive": [1.0, 0.0]}, "2 s into a slice is in time"
    at_end = t["comparisons"]["exploratory"]["families at the full budget, adaptive minus random"]
    assert at_end["mean_difference"] == 1.0
    assert (at_end["wins"], at_end["ties"], at_end["losses"], at_end["superiority"]) == (2, 0, 0, 1.0)
    # Two pairs that both differ by +1: of the four sign patterns, ++ and -- are as extreme.
    assert at_end["sign_flip"]["p"] == 0.5
    primary = t["comparisons"]["primary"]["families, adaptive minus random"]
    assert (primary["mean_difference"], primary["wins"], primary["ties"]) == (0.5, 1, 1)


def test_campaign_time_does_not_depend_on_the_order_of_strata() -> None:
    cells = analysis.check_cohort(PLAN, toy())
    found = analysis.discoveries(PLAN, cells, REGISTRY)
    assert found[(0, "random")] == {"tail": 8.0}
    assert found[(0, "adaptive")] == {"tail": 4.0, "pump": 6.0}
    assert found[(1, "adaptive")] == {"pump": 10.0}
    assert found[(1, "random")] == {}
    assert analysis.discoveries(PLAN, cells[::-1], REGISTRY) == found


def test_curves_areas_and_mean_times() -> None:
    t = tables()
    # (20-8)/20; (20-4)/20 + (20-6)/20; nothing; (20-10)/20
    assert t["area"]["random"] == pytest.approx([0.6, 0.0])
    assert t["area"]["adaptive"] == pytest.approx([1.5, 0.5])
    tail = t["families"]["tail"]
    assert tail["random"]["mean_cpu_s"] == (8 + 20) / 2, "a miss counts as the full budget, never as zero"
    assert tail["adaptive"]["mean_cpu_s"] == (4 + 20) / 2
    assert [(tail[a]["by_primary"], tail[a]["by_end"]) for a in ("random", "adaptive")] == [(0, 1), (1, 1)]
    assert t["at_budget"] == {
        "2": {"random": 0.0, "adaptive": 0.0},
        "4": {"random": 0.0, "adaptive": 0.5},
        "5": {"random": 0.0, "adaptive": 0.5},
        "10": {"random": 0.5, "adaptive": 1.5},
        "20": {"random": 0.5, "adaptive": 1.5},
    }
    curve = t["curves"]["adaptive"]
    assert curve["cpu_s"][-1] == 20.0 and curve["mean"][0] == 0.0 and curve["mean"][-1] == 1.5


def test_the_primary_horizon_must_fit() -> None:
    with pytest.raises(CohortError, match="beyond the budget"):
        tables(primary_slice_s=11.0)


def test_effort_invalids_and_censoring_are_reported() -> None:
    arm = tables()["arms"]["random"]
    assert (arm["attempts"], arm["valid"], arm["invalid"]) == (18, 16, {"TraceFull": 2})
    assert arm["cpu_s"] == 36.0 and arm["wall_capped_cells"] == 1
    assert arm["cases_per_cpu_s"] == pytest.approx(16 / 36)
    assert tables()["arms"]["adaptive"]["policy_share"] == pytest.approx(1 / 40)


def test_unreviewed_signatures_are_listed_not_counted() -> None:
    assert tables()["unresolved_signatures"] == {NEW: 1}


def test_fixed_count_and_elapsed_cuts() -> None:
    t = tables(fixed_count=2, wall_cut_s=4.5)["sensitivity"]
    # Ordinals below 2: random loses its find at ordinal 2; adaptive keeps tail (1) and pump (1), loses block 1 (2).
    assert t["same number of valid cases"]["mean"] == {"random": 0.0, "adaptive": 1.0}
    assert t["same number of valid cases"]["cells_that_reached_it"] == {"random": 4, "adaptive": 4}
    # At most 4.5 s into the cell: random 4 s stays; adaptive 2 s and 3 s stay, 5 s goes.
    assert t["same elapsed time"]["mean"] == {"random": 0.5, "adaptive": 1.0}


def test_coverage_uses_the_deduplicated_union() -> None:
    t = tables()
    assert t["coverage"]["transition"] == {"random": 11.0, "adaptive": 13.5}
    second = t["comparisons"]["secondary"]["transition features at the full budget, adaptive minus random"]
    assert second["mean_difference"] == 2.5 and second["wins"] == 2


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda rows: rows[0].__setitem__("experiment_id", "other"), "mixed into"),
        (lambda rows: rows[0].__setitem__("lane", "mutant:M01"), "not part of"),
        (lambda rows: rows.append(copy.deepcopy(rows[0])), "twice"),
        (lambda rows: rows.pop(1), "lacks random on B"),
    ],
)
def test_mixed_or_incomplete_cohorts_are_refused(change: Any, message: str) -> None:
    rows = toy()
    change(rows)
    with pytest.raises(CohortError, match=message):
        analysis.check_cohort(PLAN, rows)


def test_upstream_and_faults_cannot_share_an_experiment() -> None:
    plan = copy.deepcopy(PLAN)
    plan["cells"][1]["lane"] = "mutant:M05"
    rows = toy()
    for row in rows:
        if row.get("stratum") == "B":
            row["lane"] = "mutant:M05"
    with pytest.raises(CohortError, match="cannot share"):
        analysis.check_cohort(plan, rows)


def test_fault_tables() -> None:
    plan = copy.deepcopy(PLAN)
    plan["cells"] = [{"id": f, "lane": f"mutant:{f}", "stratum": "A", "templates": ["S01"]} for f in ("M01", "M02")]
    times = {
        (0, "random", "M01"): 2.0, (0, "random", "M02"): None, (1, "random", "M01"): 4.0, (1, "random", "M02"): None,
        (0, "adaptive", "M01"): 1.0, (0, "adaptive", "M02"): 6.0,
        (1, "adaptive", "M01"): None, (1, "adaptive", "M02"): 8.0,
    }  # fmt: skip
    rows = [
        cell(
            b,
            arm,
            "A",
            {},
            lane=f"mutant:{f}",
            kill=witness(t) if t is not None else None,
            ended="killed" if t else "budget",
        )
        for (b, arm, f), t in times.items()
    ]
    t = analysis.fault_tables(plan, rows, seed=1, primary_slice_s=4.0)
    assert t["counts"] == {
        "primary": {"random": [1.0, 1.0], "adaptive": [1.0, 0.0]},
        "end": {"random": [1.0, 1.0], "adaptive": [2.0, 1.0]},
    }
    first = t["faults"]["M01"]
    assert (first["random"]["by_primary"], first["random"]["by_end"], first["random"]["mean_cpu_s"]) == (2, 2, 3.0)
    assert (first["adaptive"]["by_end"], first["adaptive"]["mean_cpu_s"]) == (1, (1 + 10) / 2)
    assert first["random"]["by_end_95"] == exact_binomial(2, 2)
    c = t["comparisons"]
    assert c["secondary"]["labelled faults, adaptive minus random"]["mean_difference"] == -0.5
    # Mean time per block: random (2+10)/2, (4+10)/2; adaptive (1+6)/2, (10+8)/2.
    quick = c["exploratory"]["mean CPU s to detect a fault, adaptive minus random"]
    assert quick["differences"] == [3.5 - 6.0, 9.0 - 7.0]
    joint = analysis.joint_holm({"tables": {"comparisons": c}}, {"tables": tables()})
    assert "labelled faults, adaptive minus random" in joint and len(joint) == 3


# -- the small statistics --------------------------------------------------------------------------


def test_sign_flip_by_hand() -> None:
    # |sum| is 6 for 1, 2, 3. Patterns reaching 6: +++ and ---. Two of eight.
    assert sign_flip([1, 2, 3, 0, 0], 1) == {"p": 0.25, "method": "exact", "nonzero_pairs": 3}
    # 3, -1: |sum| is 2; patterns give 4, 2, 2, 4. All of them reach 2.
    assert sign_flip([3, -1], 1)["p"] == 1.0
    assert sign_flip([0, 0], 1) == {"p": 1.0, "method": "no pair differs", "nonzero_pairs": 0}


def test_sign_flip_sampling_agrees_with_theory() -> None:
    """25 equal differences: extreme only when all signs agree, so p is the smallest it can report."""
    result = sign_flip([1.0] * 25, 7)
    assert result["p"] == pytest.approx(1 / 100_001)
    # 13 against 12: every pattern of an odd number of units reaches |sum| >= 1.
    assert sign_flip([1.0] * 13 + [-1.0] * 12, 7)["p"] == 1.0


def test_sign_test_by_hand() -> None:
    # 5 wins, 1 loss: 2 * (C(6,5) + C(6,6)) / 64 = 14/64.
    assert sign_test([1, 1, 1, 1, 1, -1, 0]) == 14 / 64
    assert sign_test([0]) == 1.0


def test_holm_by_hand() -> None:
    # Sorted: .01*3, .03*2, .04*1 -> .03, .06, max(.06, .04)
    assert holm({"a": 0.04, "b": 0.01, "c": 0.03}) == {"a": 0.06, "b": 0.03, "c": 0.06}


def test_exact_binomial_known_values() -> None:
    assert exact_binomial(0, 10) == pytest.approx([0.0, 0.3085], abs=1e-4)
    assert exact_binomial(10, 10) == pytest.approx([0.6915, 1.0], abs=1e-4)
    assert exact_binomial(5, 10) == pytest.approx([0.1871, 0.8129], abs=1e-4)


def test_bootstrap_keeps_blocks_whole_and_repeats() -> None:
    assert bootstrap_mean([2.0] * 9, 5) == [2.0, 2.0], "no spread, no width; not evidence of equality"
    low, high = bootstrap_mean([0.0, 1.0] * 20, 5)
    assert [low, high] == bootstrap_mean([0.0, 1.0] * 20, 5)
    # Standard error of the mean is 0.5/sqrt(40) = 0.079; 1.96 of them either side of 0.5.
    assert low == pytest.approx(0.345, abs=0.03) and high == pytest.approx(0.655, abs=0.03)


def test_percentiles_are_sorted_ranks() -> None:
    values = list(range(1, 101))
    assert [percentile_rank(values, p) for p in (0.5, 0.95, 0.99)] == [50, 95, 99]
    assert percentile_rank([7, 3, 5], 0.5) == 5 and percentile_rank([7, 3, 5], 0.95) == 7


def test_stage_table_marks_missing_and_withholds_p99() -> None:
    samples: list[dict[str, float | None]] = [dict.fromkeys(analysis.STAGES) for _ in range(20)]
    for k, s in enumerate(samples[:19]):
        s["queued_to_sent"] = 1000.0 * k
    row = analysis.stage_table(samples)["queued_to_sent"]
    assert (row["observed"], row["unknown"], row["p99_ms"], row["max_ms"]) == (19, 1, None, 18.0)
    assert analysis.stage_table(samples)["onset_to_silence"] == {"observed": 0, "unknown": 20}


def test_paired_refuses_unequal_blocks() -> None:
    with pytest.raises(ValueError, match="same non-empty blocks"):
        paired([1.0], [1.0, 2.0], 1)


def test_planning_formula_and_simulation() -> None:
    assert detectable_effect(1.0, 40) == pytest.approx(2.8 / 40**0.5)
    quiet = planning({"x": 0.5, "y": 0.5}, 0.0, 40, 1, datasets=4000)
    assert quiet["true_difference"] == 0.0 and quiet["power"] < 0.08, "about 5% false alarms without an effect"
    strong = planning({"x": 0.5, "y": 0.5}, 0.6, 40, 1, datasets=4000)
    assert strong["true_difference"] == pytest.approx(0.6) and strong["power"] > 0.9


def test_registry_rules() -> None:
    assert REGISTRY.family(TWIN) == "tail" and REGISTRY.family(NEW) is None
    assert REGISTRY.counted([CAUSE, TWIN, NOISE]) == {"tail"}
    both = {
        "families": [
            {"id": i, "stage": "challenge", "counted": False, "patterns": [{"rule": "R3-stage"}]} for i in "ab"
        ]
    }
    with pytest.raises(RegistryError, match="matches a, b"):
        Registry(both).family(CAUSE)
    with pytest.raises(RegistryError, match="counted without being adjudicated"):
        Registry({"families": [{"id": "a", "stage": "modelled", "counted": True, "patterns": []}]})
