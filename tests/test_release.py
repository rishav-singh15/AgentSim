"""What is shipped agrees with itself: frozen plans, block list, sealed results and documents."""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path
from typing import Any

import pytest

from agentsim.config import Paths
from agentsim.evidence.signatures import Registry
from agentsim.search.campaign import load_plan
from agentsim.search.report import tables_text
from agentsim.wire import digest
from scripts import benchmark

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = (ROOT / "experiments" / "protocol.md").read_text(encoding="utf-8")


def test_the_block_list_follows_from_the_frozen_plans(paths: Paths) -> None:
    shipped = json.loads((ROOT / "experiments" / "blocks.json").read_text(encoding="utf-8"))
    assert shipped == benchmark.blocks(paths)


def test_arm_positions_are_balanced(paths: Paths) -> None:
    shipped = json.loads((ROOT / "experiments" / "blocks.json").read_text(encoding="utf-8"))
    for name in ("study", "mutants", "ablation", "deep"):
        blocks = shipped["campaigns"][name]["blocks"]
        arms = blocks[0]["arms"]
        for position in range(len(arms)):
            counts = [sum(b["arms"][position] == arm for b in blocks) for arm in arms]
            assert max(counts) - min(counts) <= 2, (name, position, counts)


@pytest.mark.parametrize("name", ["study", "mutants", "ablation", "deep"])
def test_the_protocol_states_what_the_plans_say(paths: Paths, catalog: dict, name: str) -> None:
    plan = load_plan(paths.configs / f"{name}.toml", catalog)
    row = next(line for line in PROTOCOL.splitlines() if line.startswith(f"| `{name}` |") and "CPU s" in line)
    assert plan["frozen"]
    assert f"| {plan['blocks']} |" in row
    assert f"{plan['cpu_ms_per_cell'] // 1000} CPU s" in row
    assert f"| {plan['seed']} | {plan['analysis']['seed']} |" in row


def test_the_judgements_are_those_that_were_frozen() -> None:
    registry = Registry.load(ROOT / "cases" / "index.json")
    if "\nNone.\n" in PROTOCOL.split("## Amendments")[1]:
        assert registry.digest() in PROTOCOL
    counted = sum(f["counted"] for f in registry.families.values())
    assert counted == 7 and re.search(r"\bSeven count\b", PROTOCOL)


def test_seeds_are_disjoint(paths: Paths, catalog: dict) -> None:
    seeds = [load_plan(p, catalog)["seed"] for p in paths.configs.glob("*.toml") if "[campaign]" in p.read_text()]
    assert len(set(seeds)) == len(seeds) >= 7
    assert len({digest(s) for s in seeds}) == len(seeds)


def turned(node: Any) -> Any:
    """The same document with the keys of every object in the opposite order."""
    if isinstance(node, dict):
        return {k: turned(v) for k, v in reversed(node.items())}
    return [turned(v) for v in node] if isinstance(node, list) else node


@pytest.mark.parametrize(
    "path", sorted((ROOT / "experiments/results").glob("*/summary.json")), ids=lambda p: p.parent.name
)
def test_a_table_does_not_depend_on_how_its_summary_was_stored(path: Path) -> None:
    document = json.loads(path.read_text(encoding="utf-8"))
    assert tables_text(turned(document)) == tables_text(document)


@pytest.mark.parametrize("name", ["study", "mutants", "ablation", "deep"])
def test_every_credited_find_was_paid_for(name: str) -> None:
    """In the shipped rows, a find counts only if its case was run and scored within the budget."""
    data = gzip.decompress((ROOT / "experiments" / "results" / name / "rows.jsonl.gz").read_bytes())
    cells = [row for row in map(json.loads, data.splitlines()) if "stratum" in row]
    assert len(cells) >= 60
    for row in cells:
        costs = [1000 * c for c in row["runs"]["cost_us"]]
        assert all(w["cpu_ns"] <= row["budget_ns"] for w in row["first"].values())
        assert sum(costs[:-1]) < row["budget_ns"] and sum(costs) <= row["spent_ns"] + row["overrun_ns"]
