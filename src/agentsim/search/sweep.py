"""Fixed grids of cases, chosen by hand and not by any search policy.

They answer questions a search cannot: how latency moves with one setting while the
incident stays the same, and what happens to random cases when a cause is removed.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentsim.config import ConfigError, Paths, load_toml
from agentsim.evidence.replay import Lab
from agentsim.evidence.signatures import Registry
from agentsim.runtime.randomness import Stream
from agentsim.search.analysis import grid, latencies
from agentsim.search.campaign import CampaignError, environment, identity, pack
from agentsim.search.policies import sample_genome
from agentsim.wire import canonical
from agentsim.world.compiler import compile_case, plain_genome


def is_sweep(path: Path) -> bool:
    return "sweep" in load_toml(path)


def load_sweep(path: Path, catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    raw = load_toml(path)
    body = raw["sweep"]
    parts = []
    for part in body["parts"]:
        kind = part.get("kind", "grid")
        if kind == "grid":
            if part["scenario"] not in catalog:
                raise ConfigError(f"{path.name}: unknown scenario {part['scenario']}")
            axes = {name: _axis(values) for name, values in part["grid"].items()}
            if unknown := set(axes) - set(catalog[part["scenario"]]["params"]):
                raise ConfigError(f"{path.name}: {part['scenario']} has no parameter {', '.join(sorted(unknown))}")
            parts.append({"name": part["name"], "kind": "grid", "scenario": part["scenario"], "grid": axes})
        elif kind == "paired":
            parts.append({k: part[k] for k in ("name", "kind", "cases", "seed", "lane")})
        else:
            raise ConfigError(f"{path.name}: unknown part kind {kind!r}")
    return {"schema_version": 1, "id": body["id"], "purpose": body.get("purpose", ""), "parts": parts}


def _axis(values: Any) -> list[Any]:
    if isinstance(values, dict):
        return list(range(values["from"], values["to"] + 1, values["step"]))
    return list(values)


def _grid_rows(lab: Lab, catalog: dict[str, dict[str, Any]], part: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for params in grid(part["grid"]):
        outcome = lab.run(compile_case(plain_genome(part["scenario"], params), catalog))
        row: dict[str, Any] = {"part": part["name"], "params": params, "valid": outcome.valid}
        if outcome.valid:
            row["stages"] = latencies(outcome.view())
            row["rules"] = {
                v["rule"]: [v["status"], v["measured"], v["threshold"]]
                for v in outcome.verdicts
                if v["rule"] in ("R3-clear", "R3-yield", "R3-history")
            }
            row["trace"] = outcome.digest[:16]
        rows.append(row)
    return rows


def _paired_rows(lab: Lab, catalog: dict[str, dict[str, Any]], part: dict[str, Any]) -> list[dict[str, Any]]:
    """The same random cases on the unmodified bridge and on one labelled variant."""
    templates = [s for s in sorted(catalog) if catalog[s]["stratum"] in "ABCD"]
    draw = Stream(part["seed"], "paired", part["name"])
    rows = []
    for k in range(part["cases"]):
        genome = sample_genome(catalog[templates[k % len(templates)]], draw)
        case = compile_case(genome, catalog)
        plain, changed = lab.run(case), lab.run(case, part["lane"])
        rows.append(
            {
                "part": part["name"],
                "case": k,
                "scenario": genome["scenario"],
                "valid": plain.valid and changed.valid,
                "active": any(r[3] == "mutant.active" for r in changed.rows),
                "before": plain.signatures,
                "after": changed.signatures,
                "traces": [plain.digest[:16], changed.digest[:16]],
            }
        )
    return rows


def run_sweep(paths: Paths, config: Path, out: Path, say: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    paths.require_target()
    catalog = paths.catalog()
    plan = load_sweep(config, catalog)
    if out.exists() and any(out.iterdir()):
        raise CampaignError(f"{out} is not empty; sweeps are never overwritten")
    out.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    with Lab(paths) as lab:
        for part in plan["parts"]:
            say(f"{plan['id']}: {part['name']}")
            rows += (_grid_rows if part["kind"] == "grid" else _paired_rows)(lab, catalog, part)
    (out / "campaign.json").write_bytes(canonical(identity(paths, plan)) + b"\n")
    (out / "environment.json").write_bytes(canonical(environment(paths)) + b"\n")
    (out / "rows.jsonl.gz").write_bytes(pack(rows))
    return {"id": plan["id"], "runs": len(rows) + sum("before" in r for r in rows), "out": out.as_posix()}


def paired_table(rows: list[dict[str, Any]], registry: Registry) -> dict[str, Any]:
    """Cases showing each family before and after, and cases where it appears only afterwards."""
    table: dict[str, dict[str, Any]] = {}
    for row in rows:
        before = {registry.family(s) or f"unreviewed:{s}" for s in row["before"]}
        after = {registry.family(s) or f"unreviewed:{s}" for s in row["after"]}
        for family in before | after:
            counted = bool(registry.families.get(family, {}).get("counted"))
            entry = table.setdefault(family, {"counted": counted, "before": 0, "after": 0, "only_after": 0})
            entry["before"] += family in before
            entry["after"] += family in after
            entry["only_after"] += family in after and family not in before
    return {
        "cases": len(rows),
        "invalid": sum(not r["valid"] for r in rows),
        "active": sum(r["active"] for r in rows),
        "families": dict(sorted(table.items(), key=lambda kv: (-kv[1]["before"], kv[0]))),
    }
