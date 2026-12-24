"""Paired search campaigns with a processor-time ledger.

A *block* gives every arm the same start-up cases, templates and budget. A *cell* is one
arm on one stratum (or on one labelled fault) inside a block, with private history. Every
nanosecond the controller and its worker spend between the start and the end of a cell is
charged to that cell, including proposals, rejected proposals, scoring and feedback.

The runner stores what happened. Which signatures belong to one cause is decided later and
joined in ``analysis``; nothing here knows what counts as a discovery.
"""

from __future__ import annotations

import gzip
import itertools
import json
import os
import platform
import sys
import time
from collections.abc import Callable, Iterator
from math import factorial
from pathlib import Path
from typing import Any

from agentsim import __version__
from agentsim.config import (
    PACKAGE,
    ConfigError,
    Paths,
    engine_digest,
    load_toml,
    oracle_digest,
)
from agentsim.contracts import CampaignCell
from agentsim.evidence.replay import Lab, Outcome
from agentsim.evidence.signatures import split
from agentsim.runtime.randomness import Stream
from agentsim.search.features import FAMILIES, progress, timeline_digest
from agentsim.search.policies import POLICIES, Genome, SwarmPolicy, startup
from agentsim.wire import canonical, digest, digest_bytes, event_from_row
from agentsim.world.compiler import CompileError, compile_case, plain_genome

CHECKPOINTS = (10, 25, 50, 100)  # per cent of a cell's budget

#: Owned files that decide which case is tried next, and what is written down about it.
SEARCH_FILES = (
    "search/campaign.py",
    "search/features.py",
    "search/mutate.py",
    "search/policies.py",
    "world/compiler.py",
)

#: For each labelled fault: the stratum whose templates can trigger it, and the rule and
#: clauses that should notice. Written before any campaign; the monitors never see it.
PREDICTIONS: dict[str, dict[str, Any]] = {
    "M01": {"stratum": "A", "rule": "R3-clear", "clauses": ["missing-clear"]},
    "M02": {"stratum": "A", "rule": "R3-stage", "clauses": ["surviving-tail"]},
    "M03": {"stratum": "A", "rule": "R3-clear", "clauses": ["late-clear"]},
    "M04": {"stratum": "A", "rule": "R3-restart", "clauses": ["requeued-after-clear"]},
    "M05": {"stratum": "B", "rule": "L2-registry", "clauses": ["live-socket-forgotten"]},
    "M06": {"stratum": "C", "rule": "L1-context", "clauses": ["never-exited"]},
    "M07": {"stratum": "C", "rule": "L2-wrong-close", "clauses": ["closed-by-old-pump"]},
    "M08": {"stratum": "C", "rule": "L2-stale-send", "clauses": ["sent-after-close"]},
}


class CampaignError(RuntimeError):
    """A campaign directory is inconsistent with the plan that is meant to continue it."""


def search_digest() -> str:
    return digest({name: digest_bytes((PACKAGE / name).read_bytes()) for name in SEARCH_FILES})


# -- plans --------------------------------------------------------------------------------------------


def load_plan(path: Path, catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Read and check one campaign file. Every field is explicit; unknown ones are refused."""
    raw = load_toml(path)
    if raw.get("schema_version") != 1 or "campaign" not in raw:
        raise ConfigError(f"{path.name} is not a campaign file")
    known = {
        "id",
        "purpose",
        "kind",
        "arms",
        "blocks",
        "seed",
        "cpu_ms_per_cell",
        "wall_factor",
        "wall_extra_s",
        "frozen",
        "strata",
        "faults",
    }
    body = raw["campaign"]
    analysis = raw.get("analysis", {})
    if unknown := (set(raw) - {"schema_version", "campaign", "analysis"}) | (
        set(analysis) - {"seed", "primary_cpu_ms_per_cell", "fixed_count", "wall_cut_s"}
    ):
        raise ConfigError(f"{path.name}: unknown field {', '.join(sorted(unknown))}")
    if unknown := set(body) - known:
        raise ConfigError(f"{path.name}: unknown field {', '.join(sorted(unknown))}")
    if missing := {"id", "kind", "arms", "blocks", "seed", "cpu_ms_per_cell", "strata"} - set(body):
        raise ConfigError(f"{path.name}: missing field {', '.join(sorted(missing))}")
    if body["kind"] not in ("upstream", "faults"):
        raise ConfigError(f"{path.name}: kind must be 'upstream' or 'faults', never both")
    if unknown := set(body["arms"]) - set(POLICIES):
        raise ConfigError(f"{path.name}: unknown arm {', '.join(sorted(unknown))}")
    if len(set(body["arms"])) != len(body["arms"]) or not body["arms"]:
        raise ConfigError(f"{path.name}: arms must be a non-empty list without repeats")
    for name, templates in body["strata"].items():
        for template in templates:
            if template not in catalog:
                raise ConfigError(f"{path.name}: unknown scenario {template}")
            if catalog[template]["stratum"] != name:
                raise ConfigError(f"{path.name}: {template} belongs to stratum {catalog[template]['stratum']}")
    if body["blocks"] < 1 or body["cpu_ms_per_cell"] < 1:
        raise ConfigError(f"{path.name}: blocks and budget must be positive")
    if body["kind"] == "upstream":
        cells = [{"id": s, "lane": "upstream", "stratum": s, "templates": t} for s, t in body["strata"].items()]
    else:
        cells = []
        for fault in body.get("faults", list(PREDICTIONS)):
            stratum = PREDICTIONS[fault]["stratum"]
            if stratum not in body["strata"]:
                raise ConfigError(f"{path.name}: {fault} needs stratum {stratum}")
            cells.append(
                {
                    "id": fault,
                    "lane": f"mutant:{fault}",
                    "stratum": stratum,
                    "templates": body["strata"][stratum],
                }
            )
    return {
        "schema_version": 1,
        "id": body["id"],
        "purpose": body.get("purpose", ""),
        "kind": body["kind"],
        "arms": list(body["arms"]),
        "blocks": int(body["blocks"]),
        "seed": int(body["seed"]),
        "cpu_ms_per_cell": int(body["cpu_ms_per_cell"]),
        "wall_factor": float(body.get("wall_factor", 5.0)),
        "wall_extra_s": float(body.get("wall_extra_s", 30.0)),
        "frozen": bool(body.get("frozen", False)),
        "cells": cells,
        "analysis": {
            "seed": int(analysis.get("seed", 1)),
            "primary_cpu_ms_per_cell": int(analysis.get("primary_cpu_ms_per_cell", body["cpu_ms_per_cell"])),
            "fixed_count": int(analysis.get("fixed_count", 0)),
            "wall_cut_s": float(analysis.get("wall_cut_s", 0.0)),
        },
    }


def arm_order(arms: list[str], block: int, seed: int) -> list[str]:
    """Balanced over positions: walk the permutations when there are few, else rotate."""
    shift = Stream(seed, "arm-order").below(factorial(min(len(arms), 6)))
    if len(arms) <= 3:
        orders = list(itertools.permutations(arms))
        return list(orders[(block + shift) % len(orders)])
    turn = (block + shift) % len(arms)
    return arms[turn:] + arms[:turn]


def cell_order(cells: list[dict[str, Any]], block: int) -> list[dict[str, Any]]:
    """One order shared by all arms of a block, moved on by one place per block."""
    turn = block % len(cells)
    return cells[turn:] + cells[:turn]


# -- one cell ------------------------------------------------------------------------------------------


class Ledger:
    """Processor time of this process plus its worker, with wall-clock time beside it.

    When an invalid run costs the worker its life, the replacement's start-up is charged too:
    it is part of what that run cost.
    """

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        self._own = time.process_time_ns()
        self._workers = lab.worker_cpu_ns()
        self._wall = time.perf_counter_ns()

    def cpu_ns(self) -> int:
        return time.process_time_ns() - self._own + self.lab.worker_cpu_ns() - self._workers

    def wall_ns(self) -> int:
        return time.perf_counter_ns() - self._wall


class Coverage:
    """Distinct observations over one arm of one block, for the deduplicated totals."""

    def __init__(self) -> None:
        self.features: dict[str, set[Any]] = {f: set() for f in FAMILIES}
        self.timelines: set[str] = set()

    def counts(self) -> dict[str, int]:
        return {**{f: len(s) for f, s in self.features.items()}, "timelines": len(self.timelines)}

    def merge(self, other: Coverage) -> None:
        for family in FAMILIES:
            self.features[family] |= other.features[family]
        self.timelines |= other.timelines


def warm_up(lab: Lab, catalog: dict[str, dict[str, Any]]) -> None:
    """One identical unscored case, so no arm pays for first-use costs."""
    lab.run(compile_case(plain_genome("C04"), catalog)).features()


def is_candidate(outcome: Outcome, fault: str) -> bool:
    """The labelled fault was active and the predicted rule failed."""
    if not any(r[3] == "mutant.active" for r in outcome.rows):
        return False
    return bool(_predicted(outcome, fault))


def _predicted(outcome: Outcome, fault: str) -> set[tuple[str, str]]:
    want = PREDICTIONS[fault]
    fields = [split(s) for s in outcome.signatures]
    return {(f["clause"], f["trigger"]) for f in fields if f["rule"] == want["rule"] and f["clause"] in want["clauses"]}


def kills(outcome: Outcome, control: Outcome, fault: str) -> bool:
    """A kill needs a violation that the unmodified bridge does not show on the same case."""
    return control.valid and bool(_predicted(outcome, fault) - _predicted(control, fault))


def run_cell(
    lab: Lab,
    catalog: dict[str, dict[str, Any]],
    plan: dict[str, Any],
    block: int,
    arm: str,
    cell: dict[str, Any],
    coverage: Coverage,
) -> dict[str, Any]:
    """Spend one budget slice. The case that crosses the line is logged and not credited."""
    budget = plan["cpu_ms_per_cell"] * 1_000_000
    wall_cap = int(budget * plan["wall_factor"] + plan["wall_extra_s"] * 1e9)
    fault = cell["lane"].removeprefix("mutant:") if cell["lane"] != "upstream" else None
    ledger = Ledger(lab)
    policy = POLICIES[arm](cell["templates"], catalog, plan["seed"], block, cell["lane"], cell["stratum"])
    warm = startup(cell["templates"], catalog, plan["seed"], block, cell["lane"], cell["stratum"])
    own = Coverage()
    table: dict[str, int] = {}
    first: dict[str, dict[str, Any]] = {}
    runs: dict[str, list[Any]] = {"scenario": [], "cost_us": [], "signatures": [], "fresh": [], "mask": []}
    traces: list[str] = []
    invalid: list[dict[str, Any]] = []
    bounded: list[int] = []
    checkpoints: dict[str, dict[str, int]] = {}
    goals = valid = rejected = shared = 0
    kill: dict[str, Any] | None = None
    policy_ns = 0
    ended = "budget"
    before = 0
    attempt = 0
    while True:
        # Proposing.
        mark = time.process_time_ns()
        genome: Genome = warm[attempt] if attempt < len(warm) else policy.propose(ledger.cpu_ns())
        policy_ns += time.process_time_ns() - mark
        try:
            case = compile_case(genome, catalog)
        except CompileError:
            rejected += 1
            if ledger.cpu_ns() > budget:
                break
            continue
        # Running and scoring.
        outcome = lab.run(case, cell["lane"])
        features = share = None
        confirmed = False
        if outcome.valid:
            features = outcome.features()
            share = progress([event_from_row(r) for r in outcome.rows], case)
            if fault is not None and is_candidate(outcome, fault):
                confirmed = kills(outcome, lab.run(case), fault)
                shared += not confirmed
        done_ns, wall_ns = ledger.cpu_ns(), ledger.wall_ns()
        for percent in CHECKPOINTS:
            if done_ns * 100 > budget * percent and str(percent) not in checkpoints:
                checkpoints[str(percent)] = own.counts()
        if done_ns > budget:
            break
        # Everything below was finished within the budget.
        if outcome.valid and features is not None and share is not None:
            new = sum(len(features[f] - own.features[f]) for f in ("transition", "order"))
            for family in FAMILIES:
                own.features[family] |= features[family]
            own.timelines.add(timeline_digest(features))
            goals += share == 1
            if outcome.termination == "bound":
                bounded.append(attempt)
            for signature in outcome.signatures:
                table.setdefault(signature, len(table))
                if signature not in first:
                    first[signature] = _witness(outcome, genome, attempt, valid, done_ns, wall_ns)
            runs["scenario"].append(cell["templates"].index(genome["scenario"]))
            runs["signatures"].append([table[s] for s in outcome.signatures])
            runs["fresh"].append(new)
            runs["mask"].append(policy._current if isinstance(policy, SwarmPolicy) and attempt >= len(warm) else -1)
            traces.append(outcome.digest[:8])
            valid += 1
            if confirmed:
                kill = _witness(outcome, genome, attempt, valid - 1, done_ns, wall_ns)
            mark = time.process_time_ns()
            if attempt >= len(warm) or not isinstance(policy, SwarmPolicy):
                ties = [c["raw_draw"] for c in outcome.choices]
                policy.learn(genome, ties, features, share, done_ns - before)
            policy_ns += time.process_time_ns() - mark
        else:
            invalid.append({"attempt": attempt, "reason": (outcome.invalid or {}).get("class", "unknown")})
        after = ledger.cpu_ns()
        runs["cost_us"].append((after - before) // 1000)
        before = after
        attempt += 1
        if kill is not None:
            ended = "killed"
            break
        if wall_ns > wall_cap:
            ended = "wall"
            break
    total = ledger.cpu_ns()
    final = own.counts()
    for percent in CHECKPOINTS:
        checkpoints.setdefault(str(percent), final)
    coverage.merge(own)
    row = {
        "experiment_id": plan["id"],
        "block": block,
        "policy": arm,
        "lane": cell["lane"],
        "stratum": cell["stratum"],
        "templates": list(cell["templates"]),
        "budget_ns": budget,
        "spent_ns": min(total, budget) if ended == "budget" else total,
        "overrun_ns": max(0, total - budget),
        "wall_ns": ledger.wall_ns(),
        "policy_ns": policy_ns,
        "ended": ended,
        "attempts": attempt,
        "valid": valid,
        "invalid": invalid,
        "bounded": bounded,
        "rejected_proposals": rejected,
        "goals": goals,
        "coverage": final,
        "coverage_at": checkpoints,
        "signatures": list(table),
        "first": first,
        "kill": kill,
        "shared_candidates": shared,
        "masks": [sorted(m) for m in policy.masks] if isinstance(policy, SwarmPolicy) else [],
        "mask_ns": list(policy.spent) if isinstance(policy, SwarmPolicy) else [],
        "runs": runs,
        "traces": "".join(traces),
    }
    CampaignCell.model_validate(row)
    return row


def _witness(outcome: Outcome, genome: Genome, attempt: int, ordinal: int, cpu_ns: int, wall_ns: int) -> dict[str, Any]:
    """Enough to rebuild the exact run later: the generating choices and every tie drawn."""
    return {
        "attempt": attempt,
        "ordinal": ordinal,
        "cpu_ns": cpu_ns,
        "wall_ns": wall_ns,
        "genome": {**genome, "ties": [c["raw_draw"] for c in outcome.choices]},
        "trace_digest": outcome.digest,
    }


# -- blocks and campaigns -----------------------------------------------------------------------------------


def run_arm(
    paths: Paths, plan: dict[str, Any], block: int, arm: str, catalog: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """All cells of one arm, in one fresh worker process, with a summary row at the end."""
    coverage = Coverage()
    rows = []
    started = time.perf_counter_ns()
    with Lab(paths) as lab:
        cold_ns = time.perf_counter_ns() - started if lab.worker else 0
        warm_up(lab, catalog)
        for cell in cell_order(plan["cells"], block):
            rows.append(run_cell(lab, catalog, plan, block, arm, cell, coverage))
    rows.append(
        {
            "experiment_id": plan["id"],
            "block": block,
            "policy": arm,
            "union": coverage.counts(),
            "cold_start_ns": cold_ns,
        }
    )
    return rows


def run_block(
    paths: Paths,
    plan: dict[str, Any],
    block: int,
    catalog: dict[str, dict[str, Any]],
    progress_line: Callable[[str], None],
) -> list[dict[str, Any]]:
    rows = []
    for arm in arm_order(plan["arms"], block, plan["seed"]):
        started = time.perf_counter()
        part = run_arm(paths, plan, block, arm, catalog)
        cells = part[:-1]
        progress_line(
            f"block {block} {arm}: {sum(c['valid'] for c in cells)} cases,"
            f" {sum(c['spent_ns'] for c in cells) / 1e9:.1f} CPU s, {time.perf_counter() - started:.1f} s elapsed"
        )
        rows += part
    return rows


def identity(paths: Paths, plan: dict[str, Any]) -> dict[str, Any]:
    """What must stay the same for a stopped campaign to be continued."""
    lock = paths.lock()
    return {
        "plan": plan,
        "engine_digest": engine_digest(),
        "oracle_digest": oracle_digest(),
        "search_digest": search_digest(),
        "bridge_sha": lock["commit"],
        "agentsim": __version__,
    }


def _write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.partial")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def pack(rows: list[dict[str, Any]]) -> bytes:
    """Rows as canonical JSON lines under gzip, with no timestamp in the header."""
    return gzip.compress(b"".join(canonical(r) + b"\n" for r in rows), compresslevel=9, mtime=0)


def unpack(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in gzip.decompress(data).splitlines()]


def run_campaign(
    paths: Paths, plan: dict[str, Any], out: Path, progress_line: Callable[[str], None] = lambda s: None
) -> dict[str, Any]:
    """Run every block that is not finished yet. Only whole blocks are ever resumed."""
    paths.require_target()
    catalog = paths.catalog()
    who = identity(paths, plan)
    note = out / "campaign.json"
    if note.exists():
        have = json.loads(note.read_text(encoding="utf-8"))
        if have != who:
            changed = sorted(k for k in who if have.get(k) != who[k])
            raise CampaignError(f"{out.name} was started with a different {', '.join(changed)}; use a new directory")
    elif out.exists() and any(out.iterdir()):
        raise CampaignError(f"{out} is not empty and holds no campaign")
    else:
        (out / "blocks").mkdir(parents=True)
        _write(note, canonical(who) + b"\n")
        _write(out / "environment.json", canonical(environment(paths)) + b"\n")
    status = {"finished": 0, "interrupted": False}
    try:
        for block in range(plan["blocks"]):
            target = out / "blocks" / f"{block:04d}.jsonl.gz"
            if not target.exists():
                load = os.getloadavg()[0]
                rows = run_block(paths, plan, block, catalog, progress_line)
                rows.append({"experiment_id": plan["id"], "block": block, "load_before": round(load, 2)})
                _write(target, pack(rows))
            status["finished"] = block + 1
    except KeyboardInterrupt:
        status["interrupted"] = True
        raise
    finally:
        _write(out / "status.json", canonical(status) + b"\n")
    return status


def read_campaign(out: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Identity and all rows of a finished or partial campaign, in block order."""
    note = out / "campaign.json"
    if not note.exists():
        raise CampaignError(f"{out} holds no campaign")
    who = json.loads(note.read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    for path in sorted((out / "blocks").glob("*.jsonl.gz")):
        rows += unpack(path.read_bytes())
    return who, rows


def rebuild(paths: Paths, lab: Lab, witness: dict[str, Any], lane: str) -> Outcome:
    """Run a stored witness again. Its genome and ties must give the recorded trace."""
    outcome = lab.run(compile_case(witness["genome"], paths.catalog()), lane)
    if outcome.digest != witness["trace_digest"]:
        raise CampaignError(f"a stored case on {lane} no longer gives the recorded trace")
    return outcome


def pooled(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """One witness per lane and signature over all arms: the one with the smallest digest.

    The choice uses nothing about the arm, the block or the time of discovery.
    """
    chosen: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        for signature, witness in row.get("first", {}).items():
            key = (row["lane"], signature)
            if key not in chosen or witness["trace_digest"] < chosen[key]["trace_digest"]:
                chosen[key] = witness
    return dict(sorted(chosen.items()))


def witnesses(paths: Paths, out: Path, lab: Lab) -> Iterator[tuple[str, Outcome]]:
    """Rebuild one full run for every distinct failure of a campaign."""
    _, rows = read_campaign(out)
    for (lane, signature), witness in pooled(rows).items():
        yield f"{digest([lane, signature])[:12]}", rebuild(paths, lab, witness, lane)


# -- the machine ----------------------------------------------------------------------------------------------------


def _first(path: str, key: str) -> str:
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.lower().startswith(key):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


def environment(paths: Paths) -> dict[str, Any]:
    """Hardware and software facts that affect processor time. No host names, no user names."""
    with Lab(paths) as lab:
        print_ = lab.fingerprint()
    hypervisor = "yes" if "hypervisor" in _first("/proc/cpuinfo", "flags") else "not reported"
    try:
        affinity = len(os.sched_getaffinity(0))
    except AttributeError:
        affinity = os.cpu_count() or 0
    return {
        "cpu_model": _first("/proc/cpuinfo", "model name"),
        "cpu_mhz": _first("/proc/cpuinfo", "cpu mhz"),
        "cpu_count": os.cpu_count(),
        "cpu_affinity": affinity,
        "memory": _first("/proc/meminfo", "memtotal"),
        "virtual_machine": hypervisor,
        "power_mode": "not reported",
        "temperature": "not reported",
        "kernel": platform.release(),
        "system": platform.system(),
        "libc": " ".join(platform.libc_ver()),
        "controller_python": sys.version.split()[0],
        "controller_build": " ".join(platform.python_build()),
        "locale": os.environ.get("LC_ALL") or os.environ.get("LANG") or "C",
        "fingerprint": print_,
        "controller_lock": digest_bytes((paths.root / "uv.lock").read_bytes())
        if (paths.root / "uv.lock").exists()
        else "not packaged",
        "active_workers": 1,
    }
