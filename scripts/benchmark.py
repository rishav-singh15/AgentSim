"""Campaign helpers around ``agentsim bench``.

benchmark.py bench --config FILE [--out DIR]   the same as the command line
benchmark.py blocks                            write experiments/blocks.json
benchmark.py overhead [--cases N]              what the probes cost, on identical cases
benchmark.py confirm RUN                       run every credited find of a campaign again
benchmark.py seal RUN NAME                     freeze a finished run under experiments/results
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from agentsim.cli import main as command_line
from agentsim.config import Paths
from agentsim.evidence.replay import Lab
from agentsim.evidence.signatures import Registry
from agentsim.runtime.randomness import Stream
from agentsim.search.campaign import arm_order, cell_order, kills, load_plan, rebuild
from agentsim.search.policies import sample_genome, startup
from agentsim.search.report import load_experiment, seal
from agentsim.wire import digest
from agentsim.world.compiler import compile_case

CAMPAIGNS = ("pilot", "pilot-2", "pilot-faults", "study", "mutants", "ablation", "deep")


def blocks(paths: Paths) -> dict[str, Any]:
    """Everything that is fixed about each block before it runs."""
    catalog = paths.catalog()
    out: dict[str, Any] = {
        "schema_version": 1,
        "note": "Derived from configs/*.toml; checked by a test.",
        "campaigns": {},
    }
    for name in CAMPAIGNS:
        path = paths.configs / f"{name}.toml"
        if not path.is_file():
            continue
        plan = load_plan(path, catalog)
        out["campaigns"][name] = {
            "seed": plan["seed"],
            "analysis_seed": plan["analysis"]["seed"],
            "blocks": [
                {
                    "block": b,
                    "arms": arm_order(plan["arms"], b, plan["seed"]),
                    "cells": [c["id"] for c in cell_order(plan["cells"], b)],
                    "first_cases": digest(
                        [
                            startup(c["templates"], catalog, plan["seed"], b, c["lane"], c["stratum"])
                            for c in plan["cells"]
                        ]
                    )[:16],
                }
                for b in range(plan["blocks"])
            ],
        }
    return out


def overhead(paths: Paths, cases: int) -> dict[str, Any]:
    """Worker processor time with and without probes, alternating which goes first."""
    catalog = paths.catalog()
    templates = [s for s in sorted(catalog) if catalog[s]["stratum"] in "ABCD"]
    draw = Stream(1, "overhead")
    ratios, with_probes, without = [], 0, 0
    with Lab(paths) as lab:
        for k in range(cases + 1):
            case = compile_case(sample_genome(catalog[templates[k % len(templates)]], draw), catalog)
            taken = {}
            for observe in (True, False) if k % 2 else (False, True):
                taken[observe] = lab.run(case, observe=observe).result["run_cpu_ns"]
            if k == 0:
                continue  # first use
            with_probes += taken[True]
            without += taken[False]
            ratios.append(taken[True] / taken[False])
    return {
        "cases": cases,
        "cpu_ms_with_probes": round(with_probes / cases / 1e6, 3),
        "cpu_ms_without": round(without / cases / 1e6, 3),
        "overhead": round(with_probes / without - 1, 3),
        "median_ratio": round(statistics.median(ratios), 3),
    }


def confirm(paths: Paths, run: Path) -> dict[str, Any]:
    """Every find that a campaign was credited with: same trace again, and gone with the repair.

    A find of a planted fault must repeat too, and must be absent on the unmodified bridge.
    """
    registry = Registry.load(paths.root / "cases" / "index.json")
    _, rows, _ = load_experiment(run)
    finds: dict[tuple[str, str, str], dict[str, Any]] = {}
    credited = 0
    for row in rows:
        for signature, witness in row.get("first", {}).items():
            family = registry.family(signature)
            if row["lane"] == "upstream" and family and registry.families[family]["counted"]:
                credited += 1
                finds[(row["lane"], family, witness["trace_digest"])] = witness
        if row.get("kill"):
            credited += 1
            finds[(row["lane"], row["lane"].removeprefix("mutant:"), row["kill"]["trace_digest"])] = row["kill"]
    with Lab(paths) as lab:
        for (lane, name, _), witness in finds.items():
            again = rebuild(paths, lab, witness, lane)  # raises unless the trace is identical
            if lane == "upstream":
                fixed = lab.run(again.case, f"repair:{registry.families[name]['repair']}")
                if not fixed.valid or name in {registry.family(s) for s in fixed.signatures}:
                    raise SystemExit(f"{name}: the repair does not remove a credited find")
            elif not kills(again, lab.run(again.case), name):
                raise SystemExit(f"{name}: a credited detection does not repeat")
    return {"credited": credited, "distinct_runs": len(finds), "confirmed": len(finds)}


def main() -> int:
    if sys.argv[1:2] == ["bench"]:
        return command_line(sys.argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="what", required=True)
    sub.add_parser("blocks")
    sub.add_parser("overhead").add_argument("--cases", type=int, default=200)
    sub.add_parser("confirm").add_argument("run", type=Path)
    part = sub.add_parser("seal")
    part.add_argument("run", type=Path)
    part.add_argument("name")
    args = parser.parse_args()
    paths = Paths.discover()
    if args.what == "blocks":
        target = paths.root / "experiments" / "blocks.json"
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(blocks(paths), indent=1) + "\n", encoding="utf-8")
        print(f"wrote {target.relative_to(paths.root)}")
    elif args.what == "overhead":
        started = time.perf_counter()
        print(
            json.dumps(overhead(paths, args.cases) | {"elapsed_s": round(time.perf_counter() - started, 1)}, indent=1)
        )
    elif args.what == "confirm":
        print(json.dumps(confirm(paths, args.run), indent=1))
    else:
        target = paths.root / "experiments" / "results" / args.name
        print("\n".join(seal(args.run, target, paths.root / "cases" / "index.json")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
