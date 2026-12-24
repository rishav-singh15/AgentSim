"""Check every shipped case against what was written down about it.

A reviewed failure must still fail, in the same way, on the unmodified bridge, and must
stop failing when its cause is removed. A failure that has disappeared is reported as
loudly as a new one: either the bridge changed or the harness did.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentsim.config import ConfigError, Paths
from agentsim.evidence.redact import safe_relative
from agentsim.evidence.replay import Lab, ReplayMismatch, environment_differences, load_bundle, replay
from agentsim.evidence.signatures import Registry
from agentsim.wire import loads


def _row(path: str, ok: bool, text: str, status: str = "") -> dict[str, Any]:
    return {"path": path, "ok": ok, "status": status or ("ok" if ok else "CHANGED"), "text": text}


def _again(lab: Lab, directory: Path) -> tuple[Any, str]:
    bundle = load_bundle(directory)
    strict = not environment_differences(bundle, lab)
    replay(bundle, lab, strict=strict)
    return bundle, "identical trace" if strict else "identical trace in a different environment"


def check_family(lab: Lab, root: Path, registry: Registry, family: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for entry in family.get("cases", []):
        for part in ("original", "minimal"):
            name = f"{entry['path']}/{part}"
            try:
                bundle, how = _again(lab, safe_relative(root, name))
            except ReplayMismatch as error:
                rows.append(_row(name, False, str(error), "DIVERGED"))
                continue
            found = {v["signature"] for v in bundle.verdicts if v["status"] == "FAIL"}
            hit = {s for s in found if registry.family(s) == family["id"]}
            if not hit:
                rows.append(_row(name, False, f"{family['id']} no longer fails here", "GONE"))
                continue
            text = how
            if family.get("repair"):
                fixed = lab.run(bundle.case, f"repair:{family['repair']}")
                left = [s for s in fixed.signatures if registry.family(s) == family["id"]]
                if not fixed.valid or left:
                    rows.append(_row(name, False, f"repair {family['repair']} no longer removes it"))
                    continue
                text += f"; gone with repair {family['repair']}"
            rows.append(_row(name, True, text))
    return rows


def check_example(lab: Lab, root: Path, entry: dict[str, Any]) -> dict[str, Any]:
    name = entry["path"]
    try:
        bundle, how = _again(lab, safe_relative(root, name))
    except ReplayMismatch as error:
        return _row(name, False, str(error), "DIVERGED")
    failed = {v["rule"] for v in bundle.verdicts if v["status"] == "FAIL"}
    if missing := set(entry["fails"]) - failed:
        return _row(name, False, f"{', '.join(sorted(missing))} no longer fails", "GONE")
    if extra := failed & set(entry["holds"]):
        return _row(name, False, f"{', '.join(sorted(extra))} fails now")
    return _row(name, True, how)


def regress(paths: Paths, index: Path, say: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """Works on ``cases/index.json`` and on ``examples/index.json``."""
    document = loads(index.read_bytes())
    root = index.parent
    rows: list[dict[str, Any]] = []
    with Lab(paths) as lab:
        if "families" in document:
            registry = Registry(document)
            for family in document["families"]:
                if family.get("cases"):
                    say(family["title"])
                    rows += check_family(lab, root, registry, family)
        elif "examples" in document:
            rows += [check_example(lab, root, entry) for entry in document["examples"]]
        else:
            raise ConfigError(f"{index.name} lists neither families nor examples")
    return {"rows": rows, "passed": sum(r["ok"] for r in rows)}
