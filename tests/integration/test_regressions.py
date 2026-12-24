"""Every shipped case still behaves as written down, on the real bridge and from its files."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agentsim.config import Paths
from agentsim.contracts import CaseReview
from agentsim.evidence.oracles import RULES
from agentsim.evidence.regress import regress
from agentsim.evidence.replay import BundleError, Lab, load_bundle, replay, rescore
from agentsim.evidence.signatures import Registry
from agentsim.wire import loads

ROOT = Path(__file__).resolve().parents[2]
CASES, EXAMPLES = ROOT / "cases" / "index.json", ROOT / "examples" / "index.json"


@pytest.fixture(scope="module")
def registry() -> Registry:
    return Registry.load(CASES)


def bundles() -> list[Path]:
    return sorted(p.parent for root in (CASES.parent, EXAMPLES.parent) for p in root.rglob("manifest.json"))


def reviews() -> list[Path]:
    return sorted(CASES.parent.glob("*/*/review.json"))


def test_reviewed_failures_still_fail_and_their_repairs_still_help(paths: Paths, lab: Lab) -> None:
    result = regress(paths, CASES)
    assert [r for r in result["rows"] if not r["ok"]] == []
    assert len(result["rows"]) == 2 * len(reviews()) >= 14


def test_examples_still_behave(paths: Paths, lab: Lab) -> None:
    result = regress(paths, EXAMPLES)
    assert [r for r in result["rows"] if not r["ok"]] == []
    listed = {e["path"] for e in loads(EXAMPLES.read_bytes())["examples"]}
    present = {p.parent.relative_to(EXAMPLES.parent).as_posix() for p in EXAMPLES.parent.rglob("manifest.json")}
    assert present == listed


@pytest.mark.parametrize("path", bundles(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_shipped_verdicts_follow_from_the_shipped_events(path: Path) -> None:
    """Needs no bridge: the rules read the recorded events and must say the same thing."""
    bundle = load_bundle(path)
    assert rescore(bundle)["same"]
    assert bundle.manifest["lane"] == "upstream" or path == EXAMPLES.parent / "mutant"
    assert f"agentsim replay {path.relative_to(ROOT).as_posix()} --strict" in (path / "explain.md").read_text()


@pytest.mark.parametrize("path", reviews(), ids=lambda p: p.parent.parent.name)
def test_reviews_match_their_bundles(path: Path, registry: Registry) -> None:
    review = CaseReview.model_validate_json(path.read_bytes())
    known = registry.families[review.family]
    assert path.parent.parent.name == review.family and known["counted"]
    assert review.conclusion == known["stage"] and review.repair == known["repair"] and review.located == known["where"]
    small, large = load_bundle(path.parent / "minimal"), load_bundle(path.parent / "original")
    for bundle in (small, large):
        assert review.signature in {v["signature"] for v in bundle.verdicts}
    assert len(small.case["graph"]) == review.reduction.minimal_events < review.reduction.original_events
    assert len(large.case["graph"]) == review.reduction.original_events
    assert sum(not n["required"] for n in small.case["graph"]) == review.reduction.removable_left
    assert review.reduction.one_minimal and not review.reduction.stopped_early
    log = [json.loads(line) for line in (path.parent / "reduction.jsonl").read_text().splitlines()]
    assert log[-1]["report"]["minimal_events"] == review.reduction.minimal_events
    sizes = [review.reduction.original_events, *(step["events"] for step in log[:-1])]
    assert sizes == sorted(sizes, reverse=True)


def test_every_counted_family_ships_a_case(registry: Registry) -> None:
    for fid, family in registry.families.items():
        assert bool(family.get("cases")) == family["counted"], fid
        for pattern in family["patterns"]:
            assert pattern["rule"] in RULES


def test_the_planted_fault_differs_from_the_pair_only_in_its_lane(lab: Lab) -> None:
    fault, real = load_bundle(EXAMPLES.parent / "mutant"), load_bundle(EXAMPLES.parent / "race" / "agent-first")
    assert fault.manifest["lane"] == "mutant:M04" and real.manifest["lane"] == "upstream"
    assert fault.manifest["case_id"] == real.manifest["case_id"]
    failed = {v["rule"] for v in fault.verdicts if v["status"] == "FAIL"}
    assert {"R3-restart", "R3-yield"} <= failed
    assert replay(fault, lab, strict=False)["records"] == len(fault.rows)


def test_a_changed_file_is_refused(tmp_path: Path) -> None:
    copy = tmp_path / "case"
    shutil.copytree(EXAMPLES.parent / "negative", copy)
    (copy / "case.json").write_bytes((copy / "case.json").read_bytes().replace(b'"samples":480', b'"samples":481', 1))
    with pytest.raises(BundleError):
        load_bundle(copy)
