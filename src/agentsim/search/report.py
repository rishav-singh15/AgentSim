"""Turn a finished campaign or sweep into sealed files and readable tables.

Every number in ``docs/report.md`` comes from the functions here, and the release check
rebuilds them from the raw rows and compares.
"""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path
from typing import Any

from agentsim.config import ConfigError, Paths
from agentsim.evidence.signatures import Registry
from agentsim.search import analysis
from agentsim.search.campaign import CampaignError, pack, pooled, read_campaign, unpack
from agentsim.search.sweep import paired_table
from agentsim.wire import canonical, digest_bytes, loads

SEALED = ("protocol.json", "rows.jsonl.gz", "reviews.jsonl", "summary.json", "environment.json")


def load_experiment(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Identity, rows and the digest of the uncompressed rows, sealed or not."""
    sealed = path / "rows.jsonl.gz"
    if sealed.is_file():
        note = path / "protocol.json"
        note = note if note.is_file() else path / "campaign.json"
        who = json.loads(note.read_text(encoding="utf-8"))
        data = sealed.read_bytes()
        return who, unpack(data), digest_bytes(gzip.decompress(data))
    who, rows = read_campaign(path)
    return who, rows, digest_bytes(b"".join(canonical(r) + b"\n" for r in rows))


def summarize(who: dict[str, Any], rows: list[dict[str, Any]], registry: Registry, raw: str) -> dict[str, Any]:
    plan = who["plan"]
    if "parts" in plan:
        return _sweep(plan, rows, registry, raw)
    # The first pilot was planned before there was a primary horizon: its whole budget is the only one it states.
    options = {"primary_cpu_ms_per_cell": plan["cpu_ms_per_cell"], **plan["analysis"]}
    return analysis.bundle({**who, "plan": {**plan, "analysis": options}}, rows, registry, raw)


def _sweep(plan: dict[str, Any], rows: list[dict[str, Any]], registry: Registry, raw: str) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for part in plan["parts"]:
        mine = [r for r in rows if r["part"] == part["name"]]
        if part["kind"] == "paired":
            tables[part["name"]] = {"kind": "paired", "lane": part["lane"], **paired_table(mine, registry)}
            continue
        axes = [
            name for name, values in part["grid"].items() if len(values) > 1 and name not in ("cut_us", "interrupt_us")
        ]
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in mine:
            groups.setdefault(json.dumps({a: row["params"][a] for a in axes}), []).append(row)
        tables[part["name"]] = {
            "kind": "grid",
            "scenario": part["scenario"],
            "axes": axes,
            "settings": [
                {
                    "at": json.loads(key),
                    "runs": len(group),
                    "invalid": sum(not r["valid"] for r in group),
                    "stages": analysis.stage_table([r["stages"] for r in group if r["valid"]]),
                    "within": analysis.within([r["stages"] for r in group if r["valid"]]),
                    "rules": _rule_counts(group),
                }
                for key, group in groups.items()
            ],
        }
    return {"schema_version": 1, "experiment_id": plan["id"], "raw_row_digest": raw, "tables": tables}


def _rule_counts(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        for rule, (status, measured, _) in row.get("rules", {}).items():
            entry = out.setdefault(rule, {"statuses": {}, "max_ms": None})
            entry["statuses"][status] = entry["statuses"].get(status, 0) + 1
            if measured is not None:
                entry["max_ms"] = max(entry["max_ms"] or 0.0, measured / 1000)
    return out


def analyze(paths: Paths, path: Path, index: Path) -> dict[str, Any]:
    """Rebuild the summary. A sealed experiment must give exactly the summary it ships with."""
    who, rows, raw = load_experiment(path)
    if not rows:
        raise CampaignError(f"{path} has no finished rows")
    document = summarize(who, rows, Registry.load(index), raw)
    stored = path / "summary.json"
    if (path / "SHA256SUMS").is_file():
        if loads(stored.read_bytes()) != json.loads(json.dumps(document)):
            raise CampaignError(f"{path.name}: the shipped summary does not follow from the shipped rows")
    else:
        stored.write_bytes(canonical(document) + b"\n")
    return document


def seal(path: Path, destination: Path, index: Path) -> list[str]:
    """Freeze a finished experiment for release: identity, rows, reviews, summary and checksums."""
    if destination.exists():
        raise CampaignError(f"{destination} already exists; evidence is never overwritten")
    registry = Registry.load(index)
    who, rows, _ = load_experiment(path)
    data = pack(rows)
    raw = digest_bytes(gzip.decompress(data))
    document = summarize(who, rows, registry, raw)
    reviews = []
    if "parts" not in who["plan"]:
        for (lane, signature), witness in pooled(rows).items():
            family = registry.family(signature)
            unknown = "unreviewed" if lane == "upstream" else "planted-fault"
            reviews.append(
                {
                    "lane": lane,
                    "signature": signature,
                    "family": family,
                    "stage": registry.families[family]["stage"] if family else unknown,
                    "counted": bool(lane == "upstream" and family and registry.families[family]["counted"]),
                    "witness": {"genome": witness["genome"], "trace_digest": witness["trace_digest"]},
                }
            )
    destination.mkdir(parents=True)
    try:
        files = {
            "protocol.json": canonical(who) + b"\n",
            "rows.jsonl.gz": data,
            "reviews.jsonl": b"".join(canonical(r) + b"\n" for r in reviews),
            "summary.json": canonical(document) + b"\n",
            "environment.json": (path / "environment.json").read_bytes(),
        }
        for name, content in files.items():
            (destination / name).write_bytes(content)
        sums = "".join(f"{digest_bytes(c)}  {n}\n" for n, c in sorted(files.items()))
        (destination / "SHA256SUMS").write_text(sums, encoding="utf-8")
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return sorted(files)


# -- text ------------------------------------------------------------------------------------------------


def _table(head: list[str], rows: list[list[str]]) -> str:
    align = "|".join([":---"] + ["---:"] * (len(head) - 1))
    return "\n".join([f"| {' | '.join(head)} |", f"|{align}|", *(f"| {' | '.join(r)} |" for r in rows)])


def _interval(pair: list[float], digits: int = 2) -> str:
    return f"{pair[0]:.{digits}f} to {pair[1]:.{digits}f}"


def _p(value: float) -> str:
    return "<0.0001" if value < 0.0001 else f"{value:.4f}"


def _arms(tables: dict[str, Any]) -> list[str]:
    """Baselines first. Stored summaries have sorted keys, which is no order to read them in."""
    order = ["random", "swarm", "adaptive"]
    return sorted(tables["arms"], key=lambda a: (order.index(a) if a in order else len(order), a))


def comparison_rows(comparisons: dict[str, dict[str, Any]], adjusted: dict[str, float] | None = None) -> str:
    head = ["Comparison", "Mean of first", "Mean of second", "Difference", "95% interval", "Wins/ties/losses", "p"]
    if adjusted is not None:
        head.append("p, Holm")
    rows = []
    for name, c in comparisons.items():
        row = [
            name,
            f"{c['mean_left']:,.2f}",
            f"{c['mean_right']:,.2f}",
            f"{c['mean_difference']:+,.2f}",
            _interval(c["interval_95"]),
            f"{c['wins']}/{c['ties']}/{c['losses']}",
            _p(c["sign_flip"]["p"]),
        ]
        if adjusted is not None:
            row.append(_p(adjusted[name]))
        rows.append(row)
    return _table(head, rows)


def arms_table(tables: dict[str, Any]) -> str:
    head = [
        "Arm",
        "Attempts",
        "Valid",
        "Invalid",
        "Time-bounded",
        "CPU s",
        "Overrun s",
        "Cases per CPU s",
        "Policy share",
        "Wall s",
    ]
    return _table(
        head,
        [
            [
                arm,
                f"{a['attempts']:,}",
                f"{a['valid']:,}",
                str(sum(a["invalid"].values())),
                str(a["stopped_at_time_bound"]),
                f"{a['cpu_s']:,.0f}",
                f"{a['overrun_cpu_s']:.1f}",
                f"{a['cases_per_cpu_s']:.1f}",
                f"{100 * a['policy_share']:.1f}%",
                f"{a['wall_s']:,.0f}",
            ]
            for arm, a in ((arm, tables["arms"][arm]) for arm in _arms(tables))
        ],
    )


def hits_table(entries: dict[str, dict[str, Any]], arms: list[str], label: str, two_budgets: bool) -> str:
    """Blocks with a find by the primary horizon and by the end, and the mean time to a find.

    With many arms the times are left to ``summary.json``, so that the table stays readable.
    """
    timed = arms if len(arms) <= 3 else []

    def blocks(entry: dict[str, Any]) -> str:
        return f"{entry['by_primary']} → {entry['by_end']}" if two_budgets else str(entry["by_end"])

    head = [label, *(f"{arm}: blocks" for arm in arms), *(f"{arm}: mean CPU s" for arm in timed)]
    return _table(
        head,
        [
            [
                name,
                *(blocks(by[arm]) for arm in arms),
                *(f"{by[arm]['mean_cpu_s']:.2f}" for arm in timed),
            ]
            for name, by in sorted(entries.items(), key=lambda kv: (kv[1][arms[0]]["mean_cpu_s"], kv[0]))
        ],
    )


def upstream_text(document: dict[str, Any]) -> list[str]:
    t = document["tables"]
    arms = _arms(t)
    early, end = t["primary_cpu_s"], t["horizon_cpu_s"]
    c = t["comparisons"]
    two = early < end
    when = f"by {early:g} CPU s → by {end:g} CPU s" if two else f"by {end:g} CPU s"
    out = [
        f"#### Effort: {t['blocks']} blocks, {end:g} CPU s per arm and block",
        arms_table(t),
        f"#### Families found within {early:g} CPU s",
        comparison_rows(c["primary"]) if c["primary"] else "",
        f"#### Each family: blocks out of {t['blocks']} that found it {when}"
        + (f", and mean CPU s to find it (misses count as {end:g})" if len(arms) <= 3 else ""),
        hits_table(t["families"], arms, "Family", two),
        "#### Mean number of families by budget",
        _table(
            ["CPU s per arm and block", *arms],
            [
                [b, *(f"{by[a]:.2f}" for a in arms)]
                for b, by in sorted(t["at_budget"].items(), key=lambda kv: float(kv[0]))
            ],
        ),
        f"#### Behaviour covered at {end:g} CPU s, distinct within a block",
        _table(["Kind of feature", *arms], [[k, *(f"{by[a]:,.0f}" for a in arms)] for k, by in t["coverage"].items()]),
    ]
    if t["sensitivity"]:
        shown = {
            f"{name} ({entry['limit_per_cell']:g}{' s' if 'time' in name else ''} per stratum)": entry[
                "adaptive minus random"
            ]
            for name, entry in t["sensitivity"].items()
            if "adaptive minus random" in entry
        }
        out += ["#### Sensitivity of the primary result, adaptive minus random", comparison_rows(shown)]
    more = {k: v for k, v in c["exploratory"].items() if two or "full budget" not in k}
    if more:
        out += ["#### Exploratory", comparison_rows(more)]
    if t["unresolved_signatures"]:
        listed = "\n".join(f"- `{s}` in {n} cells" for s, n in t["unresolved_signatures"].items())
        out += ["#### Not yet reviewed", listed]
    return [x for x in out if x]


def fault_text(document: dict[str, Any]) -> list[str]:
    t = document["tables"]
    arms = _arms(t)
    early, end = t["primary_cpu_s_per_fault"], t["budget_cpu_s_per_fault"]
    out = [
        f"#### Effort: {t['blocks']} blocks, up to {end:g} CPU s per arm, block and fault",
        arms_table(t),
        f"#### Each planted fault: blocks out of {t['blocks']} that detected it by {early:g} CPU s → by {end:g} CPU s,"
        f" and mean CPU s to detect it (misses count as {end:g})",
        hits_table(t["faults"], arms, "Fault", early < end),
    ]
    if t["comparisons"]["exploratory"]:
        out += ["#### Exploratory", comparison_rows(t["comparisons"]["exploratory"])]
    return out


def secondary_text(*documents: dict[str, Any]) -> str:
    """The predeclared secondary tests of all studies in one table, corrected as one family."""
    merged = dict(sorted((k, v) for d in documents for k, v in d["tables"]["comparisons"]["secondary"].items()))
    adjusted = {k: v["holm"] for k, v in analysis.joint_holm(*documents).items()}
    return comparison_rows(merged, adjusted)


def _ms(value: float | None) -> str:
    return "–" if value is None else f"{value:,.0f}"


def _paired(parts: dict[str, dict[str, Any]]) -> list[str]:
    """All paired parts side by side, as cases that show a family before and after."""
    columns = sorted(parts.values(), key=lambda p: (not p["lane"].endswith(":all"), p["lane"]))
    counted: dict[str, bool] = {}
    for part in columns:
        for name, entry in sorted(part["families"].items(), key=lambda kv: (-kv[1]["before"], kv[0])):
            counted.setdefault(name, entry["counted"])
    head = ["Family", *(f"`{p['lane']}`, {p['cases']:,} cases" for p in columns)]
    out = []
    for title, wanted in (("Counted families", True), ("Other observations", False)):
        rows = []
        for name in (n for n, c in counted.items() if c is wanted):
            entries = [p["families"].get(name) for p in columns]
            rows.append([name, *(f"{e['before']} → {e['after']}" if e else "–" for e in entries)])
        out += [f"#### {title}: cases that show them, unmodified → changed", _table(head, rows)]
    return out


def sweep_text(document: dict[str, Any]) -> list[str]:
    paired = {name: part for name, part in document["tables"].items() if part["kind"] == "paired"}
    out = _paired(paired) if paired else []
    for name, part in document["tables"].items():
        if part["kind"] == "paired":
            continue
        if any((s["rules"].get("R3-history") or {}).get("max_ms") is not None for s in part["settings"]):
            title = (
                f"#### {name}: largest excess of the requested cut over what was played, scenario {part['scenario']}"
            )
            out += [title, _history(part)]
            continue
        head = [
            *part["axes"],
            "Runs",
            "Told to clear sent, p50 ms",
            "p95 ms",
            "max ms",
            "Onset to silence, p50 ms",
            "p95 ms",
            "max ms",
        ]
        rows = []
        for s in part["settings"]:
            told, quiet = s["stages"]["queued_to_sent"], s["stages"]["onset_to_silence"]
            rows.append(
                [
                    *(str(s["at"][a]) for a in part["axes"]),
                    str(s["runs"]),
                    *(_ms(told.get(k)) for k in ("p50_ms", "p95_ms", "max_ms")),
                    *(_ms(quiet.get(k)) for k in ("p50_ms", "p95_ms", "max_ms")),
                ]
            )
        out += [f"#### {name}: scenario {part['scenario']}", _table(head, rows), *_shares(part)]
    return out


def _history(part: dict[str, Any]) -> str:
    """How far the SDK's cut request lay beyond what had been played, at most, in ms."""
    across = "speedup"
    rest = [a for a in part["axes"] if a != across]
    speeds = sorted({s["at"][across] for s in part["settings"]})
    cells: dict[tuple[Any, ...], dict[Any, str]] = {}
    for s in part["settings"]:
        cells.setdefault(tuple(s["at"][a] for a in rest), {})[s["at"][across]] = _ms(s["rules"]["R3-history"]["max_ms"])
    head = [*rest, *(f"speech produced at {x}×, ms" for x in speeds)]
    return _table(head, [[*map(str, key), *(row.get(x, "–") for x in speeds)] for key, row in sorted(cells.items())])


def _shares(part: dict[str, Any]) -> list[str]:
    """Per cent of runs that meet each limit, so that no single limit carries the result."""
    if not any(s["stages"]["queued_to_sent"]["observed"] for s in part["settings"]):
        return []
    told, quiet = analysis.BUDGETS["queued_to_sent"], analysis.BUDGETS["onset_to_silence"]
    head = [*part["axes"], *(f"Clear ≤ {x} ms" for x in told), *(f"Silent ≤ {x} ms" for x in quiet)]
    rows = []
    for s in part["settings"]:
        shares = []
        for stage, limits in analysis.BUDGETS.items():
            seen = s["stages"][stage]["observed"]
            shares += [f"{100 * s['within'][stage][str(x)] / seen:.0f}%" if seen else "–" for x in limits]
        if any(cell not in ("100%", "–") for cell in shares):
            rows.append([*(str(s["at"][a]) for a in part["axes"]), *shares])
    return [
        "Share of the same runs within other limits. Settings that meet all of them are left out:",
        _table(head, rows),
    ]


def section(name: str, results: Path) -> str:
    """The text of one marked block in the report."""

    def summary(experiment: str) -> dict[str, Any]:
        document: dict[str, Any] = loads((results / experiment / "summary.json").read_bytes())
        return document

    if name == "secondary":
        return secondary_text(summary("study"), summary("mutants"))
    if name == "repairs":
        return "\n\n".join(sweep_text(summary(name))[:2])  # the counted families; the command prints the rest
    return tables_text(summary(name))


def tables_text(document: dict[str, Any]) -> str:
    # A summary reads the same fresh from the analysis and from disk, so both take the stored form.
    document = loads(canonical(document))
    tables = document["tables"]
    if "faults" in tables:
        parts = fault_text(document)
    elif "families" in tables:
        parts = upstream_text(document)
    elif all(isinstance(v, dict) and "kind" in v for v in tables.values()):
        parts = sweep_text(document)
    else:
        raise ConfigError("unknown kind of summary")
    return "\n\n".join(parts)
