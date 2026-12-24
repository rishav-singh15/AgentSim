"""Tables from sealed campaign rows, and nothing that was not written down in them.

The unit of analysis is a block. Arms are compared within blocks, resampling draws whole
blocks, and a family counts once per arm and block at the moment any of its signatures was
first seen inside the budget. Upstream and labelled-fault campaigns are never pooled.

Campaign time. Every stratum of a block gets the same slice, and no policy knows how much of
its slice is left, so stopping all slices at ``t`` gives exactly the campaign that a budget
of ``strata * t`` would have produced. A find ``t`` seconds into its slice therefore belongs
to campaign time ``strata * t``, whatever order the strata ran in.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from math import ceil, comb
from typing import Any

import numpy as np

from agentsim.contracts import CampaignCell, ResultBundle
from agentsim.evidence.signatures import Registry
from agentsim.search.campaign import CHECKPOINTS
from agentsim.wire import digest

VERSION = "1"
RESAMPLES = 10_000
SIGN_PATTERNS = 100_000
EXACT_PAIRS = 20
CURVE_POINTS = 60


class CohortError(ValueError):
    """Rows from different targets, plans or experiments were mixed."""


# -- small, checkable statistics -----------------------------------------------------------------------


def percentile_rank(values: Sequence[float], p: float) -> float:
    """The value at sorted rank ceil(p * n). No interpolation."""
    ordered = sorted(values)
    rank = min(len(ordered), max(1, ceil(round(p * len(ordered), 9))))
    return ordered[rank - 1]


def sign_flip(differences: Sequence[float], seed: int) -> dict[str, Any]:
    """Two-sided paired randomisation test on the mean, under exchangeable labels.

    Zero differences do not change under a flip. Up to 20 nonzero pairs are enumerated.
    """
    d = np.array([x for x in differences if x != 0], dtype=float)
    if len(d) == 0:
        return {"p": 1.0, "method": "no pair differs", "nonzero_pairs": 0}
    observed = abs(d.sum())
    slack = 1e-9 * max(1.0, float(np.abs(d).sum()))
    if len(d) <= EXACT_PAIRS:
        patterns = 1 << len(d)
        bits = (np.arange(patterns)[:, None] >> np.arange(len(d))) & 1
        extreme = int((np.abs(((2 * bits - 1) * d).sum(axis=1)) >= observed - slack).sum())
        return {"p": extreme / patterns, "method": "exact", "nonzero_pairs": len(d)}
    rng = np.random.Generator(np.random.PCG64(seed))
    extreme = 0
    for start in range(0, SIGN_PATTERNS, 10_000):
        size = min(10_000, SIGN_PATTERNS - start)
        signs = rng.integers(0, 2, (size, len(d))) * 2 - 1
        extreme += int((np.abs((signs * d).sum(axis=1)) >= observed - slack).sum())
    return {
        "p": (extreme + 1) / (SIGN_PATTERNS + 1),
        "method": f"{SIGN_PATTERNS} random sign patterns",
        "nonzero_pairs": len(d),
    }


def sign_test(differences: Sequence[float]) -> float:
    """Exact two-sided test that wins and losses are equally likely among untied pairs."""
    wins = sum(x > 0 for x in differences)
    losses = sum(x < 0 for x in differences)
    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(comb(n, k) for k in range(max(wins, losses), n + 1)) / 2**n
    return min(1.0, 2 * tail)


def bootstrap_mean(values: Sequence[float], seed: int) -> list[float]:
    """95% percentile interval for a mean, resampling whole blocks."""
    data = np.array(values, dtype=float)
    rng = np.random.Generator(np.random.PCG64(seed))
    means = data[rng.integers(0, len(data), (RESAMPLES, len(data)))].mean(axis=1)
    low, high = np.percentile(means, [2.5, 97.5])
    return [float(low), float(high)]


def exact_binomial(hits: int, n: int, level: float = 0.95) -> list[float]:
    """Clopper-Pearson interval for independent per-block hit indicators."""
    from scipy.stats import beta

    a = (1 - level) / 2
    low = 0.0 if hits == 0 else float(beta.ppf(a, hits, n - hits + 1))
    high = 1.0 if hits == n else float(beta.ppf(1 - a, hits + 1, n - hits))
    return [low, high]


def holm(p_values: dict[str, float]) -> dict[str, float]:
    """Step-down adjusted p-values, reported in the order given."""
    ranked = sorted(p_values.items(), key=lambda kv: (kv[1], kv[0]))
    adjusted, running = {}, 0.0
    for index, (name, p) in enumerate(ranked):
        running = max(running, min(1.0, p * (len(ranked) - index)))
        adjusted[name] = running
    return {name: adjusted[name] for name in p_values}


def paired(left: Sequence[float], right: Sequence[float], seed: int) -> dict[str, Any]:
    """``left`` minus ``right``, block by block."""
    if len(left) != len(right) or not left:
        raise ValueError("a paired comparison needs the same non-empty blocks on both sides")
    d = [a - b for a, b in zip(left, right)]
    n = len(d)
    wins, losses = sum(x > 0 for x in d), sum(x < 0 for x in d)
    spread = float(np.std(np.array(d, dtype=float), ddof=1)) if n > 1 else 0.0
    return {
        "blocks": n,
        "mean_left": float(np.mean(left)),
        "mean_right": float(np.mean(right)),
        "mean_difference": float(np.mean(d)),
        "interval_95": bootstrap_mean(d, seed),
        "sd_difference": spread,
        "median_difference": float(np.median(d)),
        "wins": wins,
        "losses": losses,
        "ties": n - wins - losses,
        "superiority": (wins + 0.5 * (n - wins - losses)) / n,
        "sign_flip": sign_flip(d, seed),
        "sign_test_p": sign_test(d),
        "differences": d,
    }


# -- reading rows ---------------------------------------------------------------------------------------------


def cells_of(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if "stratum" in r]


def check_cohort(plan: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validated cells of exactly one experiment. Each block must hold every arm and cell once."""
    cells = cells_of(rows)
    lanes = {c["lane"] for c in plan["cells"]}
    seen = set()
    for cell in cells:
        CampaignCell.model_validate(cell)
        if cell["experiment_id"] != plan["id"]:
            raise CohortError(f"a row of {cell['experiment_id']} is mixed into {plan['id']}")
        if cell["lane"] not in lanes or cell["policy"] not in plan["arms"]:
            raise CohortError(f"{cell['lane']} / {cell['policy']} is not part of {plan['id']}")
        key = (cell["block"], cell["policy"], cell["lane"], cell["stratum"])
        if key in seen:
            raise CohortError(f"block {cell['block']} holds {cell['policy']} on {cell['lane']} twice")
        seen.add(key)
    kinds = {"upstream" if lane == "upstream" else "fault" for lane in lanes}
    if len(kinds) != 1:
        raise CohortError("upstream and labelled-fault cells cannot share an experiment")
    for block in {c["block"] for c in cells}:
        for arm in plan["arms"]:
            for spec in plan["cells"]:
                if (block, arm, spec["lane"], spec["stratum"]) not in seen:
                    raise CohortError(f"block {block} lacks {arm} on {spec['id']}")
    return cells


def discoveries(
    plan: dict[str, Any],
    cells: list[dict[str, Any]],
    registry: Registry,
    *,
    max_slice_s: float | None = None,
    max_ordinal: int | None = None,
    max_wall_s: float | None = None,
) -> dict[tuple[int, str], dict[str, float]]:
    """For each block and arm: counted family -> campaign time in CPU seconds of its first witness."""
    strata = len(plan["cells"])
    found: dict[tuple[int, str], dict[str, float]] = {}
    for cell in cells:
        out = found.setdefault((cell["block"], cell["policy"]), {})
        for signature, witness in cell["first"].items():
            family = registry.family(signature)
            if family is None or not registry.families[family]["counted"]:
                continue
            if max_slice_s is not None and witness["cpu_ns"] > max_slice_s * 1e9:
                continue
            if max_ordinal is not None and witness["ordinal"] >= max_ordinal:
                continue
            if max_wall_s is not None and witness["wall_ns"] > max_wall_s * 1e9:
                continue
            out[family] = min(strata * witness["cpu_ns"] / 1e9, out.get(family, float("inf")))
    return found


def unresolved(cells: list[dict[str, Any]], registry: Registry) -> dict[str, int]:
    """Signatures no reviewed family covers, with the number of cells that saw them."""
    out: dict[str, int] = {}
    for cell in cells:
        for signature in cell["signatures"]:
            if registry.family(signature) is None:
                out[signature] = out.get(signature, 0) + 1
    return dict(sorted(out.items()))


# -- tables -----------------------------------------------------------------------------------------------------


def _by_arm(plan: dict[str, Any], found: dict[tuple[int, str], dict[str, float]]) -> dict[str, list[dict[str, float]]]:
    blocks = sorted({b for b, _ in found})
    return {arm: [found[(b, arm)] for b in blocks] for arm in plan["arms"]}


def curve(sets: list[dict[str, float]], horizon: float, seed: int) -> dict[str, list[float]]:
    """Mean number of families found by each budget, with a block-bootstrap band.

    Most finds come early, so the grid is even in the square root of the budget.
    """
    grid = [horizon * (k / CURVE_POINTS) ** 2 for k in range(CURVE_POINTS + 1)]
    counts = np.array([[sum(t <= g for t in s.values()) for g in grid] for s in sets], dtype=float)
    rng = np.random.Generator(np.random.PCG64(seed))
    means = counts[rng.integers(0, len(counts), (2_000, len(counts)))].mean(axis=1)
    low, high = np.percentile(means, [2.5, 97.5], axis=0)
    return {
        "cpu_s": [round(g, 4) for g in grid],
        "mean": [round(float(x), 4) for x in counts.mean(axis=0)],
        "low": [round(float(x), 4) for x in low],
        "high": [round(float(x), 4) for x in high],
    }


def _mean(values: Sequence[float]) -> float:
    return float(np.mean(values))


def _counts(plan: dict[str, Any], sets: dict[str, list[dict[str, float]]]) -> dict[str, list[float]]:
    return {arm: [float(len(s)) for s in sets[arm]] for arm in plan["arms"]}


def _hits(
    names: list[str], sets: dict[str, list[dict[str, float]]], primary: float, horizon: float
) -> dict[str, dict[str, Any]]:
    """Per name and arm: blocks that found it by each horizon, and mean time with misses at the end."""
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        out[name] = {}
        for arm, blocks in sets.items():
            n = len(blocks)
            early = sum(s.get(name, float("inf")) <= primary for s in blocks)
            ever = sum(name in s for s in blocks)
            out[name][arm] = {
                "by_primary": early,
                "by_primary_95": exact_binomial(early, n),
                "by_end": ever,
                "by_end_95": exact_binomial(ever, n),
                "mean_cpu_s": _mean([min(s.get(name, horizon), horizon) for s in blocks]),
            }
    return out


def upstream_tables(
    plan: dict[str, Any],
    rows: list[dict[str, Any]],
    registry: Registry,
    *,
    seed: int,
    primary_slice_s: float,
    fixed_count: int | None = None,
    wall_cut_s: float | None = None,
) -> dict[str, Any]:
    """``primary_slice_s`` is the budget per stratum at which the primary count is taken."""
    cells = check_cohort(plan, rows)
    strata = len(plan["cells"])
    horizon, primary = plan["cpu_ms_per_cell"] / 1000 * strata, primary_slice_s * strata
    if primary > horizon:
        raise CohortError("the primary horizon lies beyond the budget")
    sets = _by_arm(plan, discoveries(plan, cells, registry))
    early = _counts(plan, _by_arm(plan, discoveries(plan, cells, registry, max_slice_s=primary_slice_s)))
    full = _counts(plan, sets)
    area = {arm: [sum((horizon - t) / horizon for t in s.values()) for s in sets[arm]] for arm in plan["arms"]}
    counted = sorted(f for f, spec in registry.families.items() if spec["counted"])
    kinds = ("transition", "order", "cross", "timing", "timelines")
    coverage = {kind: {arm: _union(rows, arm, kind) for arm in plan["arms"]} for kind in kinds}
    checks = sorted({primary / horizon * 100, *CHECKPOINTS})
    tables: dict[str, Any] = {
        "primary_cpu_s": primary,
        "horizon_cpu_s": horizon,
        "blocks": len(next(iter(sets.values()))),
        "arms": {arm: _arm(plan, cells, rows, arm) for arm in plan["arms"]},
        "families": _hits(counted, sets, primary, horizon),
        "counts": {"primary": early, "end": full},
        "area": area,
        "at_budget": {
            f"{horizon * p / 100:g}": {
                arm: _mean([sum(t <= horizon * p / 100 for t in s.values()) for s in sets[arm]]) for arm in plan["arms"]
            }
            for p in checks
        },
        "curves": {arm: curve(sets[arm], horizon, seed) for arm in plan["arms"]},
        "coverage": {kind: {arm: _mean(v) for arm, v in by.items()} for kind, by in coverage.items()},
        "comparisons": _comparisons(plan, early, full, area, coverage, seed),
        "unresolved_signatures": unresolved(cells, registry),
    }
    limits: dict[str, dict[str, Any]] = {}
    if fixed_count:
        limits["same number of valid cases"] = {"max_ordinal": fixed_count}
    if wall_cut_s:
        limits["same elapsed time"] = {"max_wall_s": wall_cut_s}
    tables["sensitivity"] = {}
    for name, cut in limits.items():
        values = _counts(plan, _by_arm(plan, discoveries(plan, cells, registry, **cut)))
        entry: dict[str, Any] = {
            "limit_per_cell": next(iter(cut.values())),
            "mean": {a: _mean(values[a]) for a in values},
        }
        if fixed_count and "max_ordinal" in cut:
            entry["cells_that_reached_it"] = {
                arm: sum(c["valid"] >= fixed_count for c in cells if c["policy"] == arm) for arm in plan["arms"]
            }
        if {"adaptive", "random"} <= set(plan["arms"]):
            entry["adaptive minus random"] = paired(values["adaptive"], values["random"], seed)
        tables["sensitivity"][name] = entry
    return tables


def _union(rows: list[dict[str, Any]], arm: str, kind: str) -> list[float]:
    """Deduplicated totals over all cells of one arm in one block, in block order."""
    found = {r["block"]: r["union"][kind] for r in rows if "union" in r and r["policy"] == arm}
    return [float(found[b]) for b in sorted(found)]


BASELINES = ("random", "swarm")


def _comparisons(
    plan: dict[str, Any],
    early: dict[str, list[float]],
    full: dict[str, list[float]],
    area: dict[str, list[float]],
    coverage: dict[str, dict[str, list[float]]],
    seed: int,
) -> dict[str, Any]:
    """H1 on its own, then the predeclared secondary family, then everything exploratory."""
    arms = set(plan["arms"])
    out: dict[str, Any] = {"primary": {}, "secondary": {}, "exploratory": {}}
    if {"adaptive", "random"} <= arms:
        out["primary"]["families, adaptive minus random"] = paired(early["adaptive"], early["random"], seed)
        out["exploratory"]["families at the full budget, adaptive minus random"] = paired(
            full["adaptive"], full["random"], seed
        )
        out["exploratory"]["area under the discovery curve, adaptive minus random"] = paired(
            area["adaptive"], area["random"], seed
        )
        for kind in ("transition", "order"):
            out["secondary"][f"{kind} features at the full budget, adaptive minus random"] = paired(
                coverage[kind]["adaptive"], coverage[kind]["random"], seed
            )
    if {"swarm", "random"} <= arms:
        out["secondary"]["families, swarm minus random"] = paired(early["swarm"], early["random"], seed)
    if {"adaptive", "swarm"} <= arms:
        out["secondary"]["families, adaptive minus swarm"] = paired(early["adaptive"], early["swarm"], seed)
    for arm in plan["arms"]:
        if arm in ("adaptive", *BASELINES) or "adaptive" not in arms:
            continue
        out["exploratory"][f"families, {arm} minus adaptive"] = paired(early[arm], early["adaptive"], seed)
        out["exploratory"][f"transition features, {arm} minus adaptive"] = paired(
            coverage["transition"][arm], coverage["transition"]["adaptive"], seed
        )
    return out


def _arm(plan: dict[str, Any], cells: list[dict[str, Any]], rows: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    mine = [c for c in cells if c["policy"] == arm]
    invalid: dict[str, int] = {}
    for cell in mine:
        for run in cell["invalid"]:
            invalid[run["reason"]] = invalid.get(run["reason"], 0) + 1
    spent = sum(c["spent_ns"] for c in mine)
    valid = sum(c["valid"] for c in mine)
    cold = [r["cold_start_ns"] for r in rows if "union" in r and r["policy"] == arm]
    return {
        "attempts": sum(c["attempts"] for c in mine),
        "valid": valid,
        "invalid": invalid,
        "stopped_at_time_bound": sum(len(c["bounded"]) for c in mine),
        "rejected_proposals": sum(c["rejected_proposals"] for c in mine),
        "goals_reached": sum(c["goals"] for c in mine),
        "cpu_s": spent / 1e9,
        "overrun_cpu_s": sum(c["overrun_ns"] for c in mine) / 1e9,
        "wall_s": sum(c["wall_ns"] for c in mine) / 1e9,
        "cases_per_cpu_s": valid / (spent / 1e9) if spent else 0.0,
        "policy_share": sum(c["policy_ns"] for c in mine) / spent if spent else 0.0,
        "wall_capped_cells": sum(c["ended"] == "wall" for c in mine),
        "cold_start_s": float(np.mean(cold)) / 1e9 if cold else 0.0,
    }


def fault_tables(
    plan: dict[str, Any], rows: list[dict[str, Any]], *, seed: int, primary_slice_s: float
) -> dict[str, Any]:
    """Labelled faults detected per block, and time to detection with misses held at the budget.

    Each fault has its own slice, so times here are seconds within that slice.
    """
    cells = check_cohort(plan, rows)
    budget = plan["cpu_ms_per_cell"] / 1000
    blocks = sorted({c["block"] for c in cells})
    faults = [c["id"] for c in plan["cells"]]
    at: dict[tuple[int, str], dict[str, float]] = {(b, arm): {} for b in blocks for arm in plan["arms"]}
    for cell in cells:
        if cell["kill"] is not None:
            at[(cell["block"], cell["policy"])][cell["lane"].removeprefix("mutant:")] = cell["kill"]["cpu_ns"] / 1e9
    sets = _by_arm(plan, at)
    early = {arm: [float(sum(t <= primary_slice_s for t in s.values())) for s in sets[arm]] for arm in plan["arms"]}
    mean_time = {arm: [_mean([s.get(f, budget) for f in faults]) for s in sets[arm]] for arm in plan["arms"]}
    tables: dict[str, Any] = {
        "primary_cpu_s_per_fault": primary_slice_s,
        "budget_cpu_s_per_fault": budget,
        "blocks": len(blocks),
        "arms": {arm: _arm(plan, cells, rows, arm) for arm in plan["arms"]},
        "faults": _hits(faults, sets, primary_slice_s, budget),
        "counts": {"primary": early, "end": _counts(plan, sets)},
        "shared_candidates": {
            arm: sum(c["shared_candidates"] for c in cells if c["policy"] == arm) for arm in plan["arms"]
        },
        "comparisons": {"secondary": {}, "exploratory": {}},
    }
    if {"adaptive", "random"} <= set(plan["arms"]):
        tables["comparisons"]["secondary"]["labelled faults, adaptive minus random"] = paired(
            early["adaptive"], early["random"], seed
        )
        tables["comparisons"]["exploratory"]["mean CPU s to detect a fault, adaptive minus random"] = paired(
            mean_time["adaptive"], mean_time["random"], seed
        )
    if {"swarm", "random"} <= set(plan["arms"]):
        tables["comparisons"]["exploratory"]["labelled faults, swarm minus random"] = paired(
            early["swarm"], early["random"], seed
        )
    return tables


def detectable_effect(sd: float, blocks: int, z: float = 1.96 + 0.84) -> float:
    """Smallest mean paired difference with about 80% power, by the usual normal approximation."""
    return float(z * sd / blocks**0.5)


def planning(rates: dict[str, float], lift: float, blocks: int, seed: int, datasets: int = 10_000) -> dict[str, float]:
    """Simulated power for the primary comparison under independent family hits.

    Each family is hit with its pilot rate in the baseline and with that rate moved a share
    ``lift`` of the way to certainty in the other arm. ``lift`` 0 is the no-effect case.
    """
    rng = np.random.Generator(np.random.PCG64(seed))
    p = np.array(list(rates.values()))
    q = p + (1 - p) * lift
    base = (rng.random((datasets, blocks, len(p))) < p).sum(axis=2)
    other = (rng.random((datasets, blocks, len(p))) < q).sum(axis=2)
    d = other - base
    mean, sd = d.mean(axis=1), d.std(axis=1, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(sd > 0, np.abs(mean) / (sd / blocks**0.5), 0.0)
    return {"true_difference": float((q - p).sum()), "power": float((t > 1.96).mean()), "blocks": float(blocks)}


def bundle(who: dict[str, Any], rows: list[dict[str, Any]], registry: Registry, raw_digest: str) -> dict[str, Any]:
    """The summary document for one experiment, rebuilt from its rows and its own plan alone."""
    plan = who["plan"]
    options = plan["analysis"]
    primary_s = options["primary_cpu_ms_per_cell"] / 1000
    if plan["kind"] == "upstream":
        tables = upstream_tables(
            plan,
            rows,
            registry,
            seed=options["seed"],
            primary_slice_s=primary_s,
            fixed_count=options["fixed_count"] or None,
            wall_cut_s=options["wall_cut_s"] or None,
        )
    else:
        tables = fault_tables(plan, rows, seed=options["seed"], primary_slice_s=primary_s)
    cells = cells_of(rows)
    invalid: dict[str, int] = {}
    for cell in cells:
        for run in cell["invalid"]:
            invalid[run["reason"]] = invalid.get(run["reason"], 0) + 1
    document = {
        "schema_version": 1,
        "experiment_id": plan["id"],
        "protocol_digest": digest(plan),
        "lanes": sorted({c["lane"] for c in cells}),
        "attempted": sum(c["attempts"] for c in cells),
        "completed": sum(c["valid"] for c in cells),
        "censored": sum(c["ended"] == "wall" for c in cells),
        "invalid_by_reason": invalid,
        "family_registry_digest": registry.digest(),
        "analysis_version": VERSION,
        "raw_row_digest": raw_digest,
        "tables": tables,
    }
    ResultBundle.model_validate(document)
    return document


def joint_holm(*documents: dict[str, Any]) -> dict[str, dict[str, float]]:
    """The predeclared secondary tests of several studies, corrected together."""
    raw = {
        name: c["sign_flip"]["p"]
        for document in documents
        for name, c in document["tables"]["comparisons"]["secondary"].items()
    }
    adjusted = holm(raw)
    return {name: {"p": raw[name], "holm": adjusted[name]} for name in raw}


# -- latency on fixed schedules --------------------------------------------------------------------------------------


STAGES = (
    "queued_to_handled",
    "handled_to_sent",
    "queued_to_sent",
    "sent_to_delivered",
    "delivered_to_cleared",
    "onset_to_silence",
)


def latencies(view: Any) -> dict[str, float | None]:
    """Stage times in microseconds for the first interruption of a case. Missing stops stay missing."""
    out: dict[str, float | None] = dict.fromkeys(STAGES)
    if not view.notices:
        return out
    notice = view.notices[0]
    if notice.consume is not None:
        out["queued_to_handled"] = notice.consume.t_us - notice.enqueue.t_us
    if notice.clear is not None and notice.consume is not None:
        out["handled_to_sent"] = notice.clear.attempt.t_us - notice.consume.t_us
        out["queued_to_sent"] = notice.clear.attempt.t_us - notice.enqueue.t_us
        if notice.clear.delivered is not None:
            out["sent_to_delivered"] = notice.clear.delivered.t_us - notice.clear.attempt.t_us
            if notice.queue_clear is not None:
                out["delivered_to_cleared"] = notice.queue_clear.t_us - notice.clear.delivered.t_us
    onset = next((e.t_us for e in view.of("speech.begin") if e.payload["intent"] == "interrupt"), None)
    if onset is not None:
        spans = [s for s in view.played if s.item == notice.item and s.right > onset * 12]
        if any(s.left <= onset * 12 for s in spans):  # the same test as rule R3-yield
            out["onset_to_silence"] = max(s.right for s in spans) / 12 - onset
    return out


#: Experimental limits in milliseconds. The middle ones are those the rules use; the others
#: show how much the answer depends on that choice. None of them comes from MeetStream.
BUDGETS = {"queued_to_sent": (20, 50, 100, 200), "onset_to_silence": (100, 150, 200, 250, 300, 500)}


def within(samples: list[dict[str, float | None]]) -> dict[str, dict[str, int]]:
    """How many recorded runs meet each limit. Rescoring only: nothing is executed again."""
    return {
        stage: {str(limit): sum(s[stage] is not None and s[stage] <= limit * 1000 for s in samples) for limit in limits}  # type: ignore[operator]
        for stage, limits in BUDGETS.items()
    }


def stage_table(samples: list[dict[str, float | None]]) -> dict[str, dict[str, Any]]:
    """Counts, unknowns and sorted-rank percentiles per stage. No p99 below 100 observations."""
    table = {}
    for stage in STAGES:
        seen = [float(s[stage]) for s in samples if s[stage] is not None]  # type: ignore[arg-type]
        row: dict[str, Any] = {"observed": len(seen), "unknown": len(samples) - len(seen)}
        if seen:
            row |= {
                "p50_ms": percentile_rank(seen, 0.50) / 1000,
                "p95_ms": percentile_rank(seen, 0.95) / 1000,
                "p99_ms": percentile_rank(seen, 0.99) / 1000 if len(seen) >= 100 else None,
                "max_ms": max(seen) / 1000,
            }
        table[stage] = row
    return table


def grid(spec: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Every combination of the listed values, in the order written."""
    names = list(spec)
    return [dict(zip(names, values)) for values in itertools.product(*(spec[n] for n in names))]
