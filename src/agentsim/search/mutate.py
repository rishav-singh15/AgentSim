"""Edits to the choices that generated a case. The graph is always recompiled from them."""

from __future__ import annotations

import copy
from typing import Any

from agentsim.runtime.randomness import Stream
from agentsim.world.compiler import EPISODES, FEATURE_PARAMS, FEATURES, MAX_EPISODES

EDITS = (("timing", 35), ("tie", 20), ("block", 15), ("setting", 10), ("fault", 10), ("episode", 10))
JUMPS = (1, 2, 4, 8, 16, 32, 64, 128)
MAX_RETRIES = 8


def domains(genome: dict[str, Any], spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every parameter this genome currently uses, with its domain."""
    out = dict(spec["params"])
    for feature in genome["features"]:
        out |= FEATURE_PARAMS[feature]
    return out


def _step(domain: dict[str, Any], value: Any, draw: Stream) -> Any:
    """A neighbouring legal value, or None when there is none in the chosen direction.

    Names have no neighbours, so any other name is as near as the next one.
    """
    if domain["kind"] == "choice":
        values = domain["values"]
        if any(isinstance(v, str) for v in values):
            return draw.choice([v for v in values if v != value])
        index = values.index(value) + (1 if draw.chance(1, 2) else -1)
        return values[index] if 0 <= index < len(values) else None
    sign = 1 if draw.chance(1, 2) else -1
    unit = domain["step"] if domain["kind"] == "range" else 1_000
    if draw.chance(1, 2):
        size = unit if domain["kind"] == "range" else draw.choice((1, 21, 42, 1_000))
    else:
        size = unit * draw.choice(JUMPS)
    moved = min(domain["high"], max(domain["low"], value + sign * size))
    return moved if moved != value else None


def _edit(genome: dict[str, Any], spec: dict[str, Any], draw: Stream) -> bool:
    """Apply one random edit in place. False when the chosen kind had nothing to change."""
    kind = EDITS[draw.weighted([w for _, w in EDITS])][0]
    allowed = [f for f in FEATURES if f in spec["features"]]
    if kind == "tie":
        if not genome["ties"]:
            return False
        genome["ties"][draw.below(len(genome["ties"]))] = draw.below(1 << 32)
        return True
    if kind in ("setting", "episode"):
        pool = [f for f in allowed if (f in EPISODES) == (kind == "episode")]
        if not pool:
            return False
        feature = draw.choice(pool)
        if feature in genome["features"]:
            genome["features"].remove(feature)
            for name in FEATURE_PARAMS[feature]:
                if name not in spec["params"]:
                    genome["params"].pop(name, None)
            return True
        if feature in EPISODES and sum(f in EPISODES for f in genome["features"]) >= MAX_EPISODES:
            return False
        from agentsim.search.policies import sample_value

        genome["features"] = sorted([*genome["features"], feature])
        for name, domain in FEATURE_PARAMS[feature].items():
            genome["params"][name] = sample_value(domain, draw)
        return True
    tags = {"timing": ("timing",), "block": ("block", "profile"), "fault": ("fault",)}[kind]
    names = sorted(n for n, d in domains(genome, spec).items() if d["tag"] in tags and n in genome["params"])
    if not names:
        return False
    name = draw.choice(names)
    value = _step(domains(genome, spec)[name], genome["params"][name], draw)
    if value is None:
        return False
    genome["params"][name] = value
    return True


def mutate(parent: dict[str, Any], ties: list[int], spec: dict[str, Any], draw: Stream) -> dict[str, Any] | None:
    """A child with one to three edits, or None after eight fruitless attempts."""
    child = copy.deepcopy(parent)
    child["ties"] = list(ties)
    wanted = 1 + draw.weighted([60, 30, 10])
    done = misses = 0
    while done < wanted:
        if _edit(child, spec, draw):
            done += 1
        else:
            misses += 1
            if misses >= MAX_RETRIES:
                return child if done else None
    return child
