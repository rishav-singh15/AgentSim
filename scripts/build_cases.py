"""Build the shipped evidence from the choices that first produced it.

build_cases.py cases [FAMILY ...]   reduce one witness per counted family into cases/
build_cases.py examples             record the demo pair, its variations and the planted fault

The genomes below came from random cases run with development seeds. No campaign that is
reported anywhere used those seeds. Nothing is ever overwritten: delete a directory to
build it again.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

from agentsim.cli import PAIR, bundle_command
from agentsim.config import Paths
from agentsim.contracts import CaseReview
from agentsim.evidence.replay import Lab, load_bundle, write_bundle
from agentsim.evidence.shrink import rebased, reduce_into
from agentsim.evidence.signatures import Registry
from agentsim.world.compiler import case_id, compile_case, plain_genome

ORIGIN = "random cases with development seeds, before any reported campaign"
OUTAGE = ["drop.c1", "open.c2", "ready.c2"]

#: Per family: the failure to keep, the choices that gave it, and its clean twin. The twin is
#: the reduced case without its suspected trigger; everything else keeps its time.
WITNESSES: dict[str, dict[str, Any]] = {
    "staged-audio-survives-gap": {
        "signature": "interrupt-while-disconnected",
        "genome": {
            "scenario": "S13",
            "params": {
                "stage_samples": 4800,
                "drop_after_us": 19979,
                "ending": "interrupted",
                "notice_after_us": 81454,
                "reconnect_us": 20000,
                "tail_samples": 480,
                "jit_us": 10000,
                "stall_us": 200000,
                "jit_seed": 1,
                "pace_ms": 200,
            },
            "features": ["extra_tail", "jitter", "pacing"],
            "ties": [],
            "tie_seed": "4a6992eed5d70c3dcee3b90f35146a2a",
        },
        "remove": OUTAGE,
        "means": "the control socket never disconnects",
    },
    "tool-gap-mutes-agent": {
        "signature": "tool-depth-stuck",
        "genome": {
            "scenario": "S04",
            "params": {
                "threshold": 1,
                "gap_us": 530000,
                "chunk_ms": 40,
                "gap_at_us": 352000,
                "gap_in_flight": "lose",
                "tail_samples": 1,
                "tool_at_us": 293000,
                "tool_hold_us": 600000,
            },
            "features": ["disconnect", "extra_tail", "extra_tool"],
            "ties": [],
            "tie_seed": "f442f342a194e0f77ed8fdae1545bcca",
        },
        "remove": OUTAGE,
        "means": "the control socket never disconnects",
    },
    "failed-start-locks-channel": {
        "signature": "control-registry",
        "genome": {
            "scenario": "S23",
            "params": {"error": "timeout", "connect_us": 50000, "retry_us": 150000, "open_order": "tie"},
            "features": [],
            "ties": [],
            "tie_seed": "bb6569b198b1914407c6076686433c6a",
        },
        "remove": ["start_fault"],
        "means": "the provider answers the first connection",
    },
    "closed-session-not-recognised": {
        "signature": "hang-up-not-recognised-away",
        "genome": {
            "scenario": "S21",
            "params": {
                "failure": "lost_away",
                "fail_us": 495000,
                "chunk_ms": 240,
                "delta_samples": 480,
                "close_us": 200000,
                "pace_ms": 50,
            },
            "features": ["pacing"],
            "ties": [],
            "tie_seed": "f5bdfe34555121e199d24af130a9da72",
        },
        "change": {"lost": {"mode": "ok"}},
        "means": "the provider hangs up with close code 1000 instead of 1001",
    },
    "old-pump-speaks-after-close": {
        "signature": "old-pump-still-sending",
        "genome": {
            "scenario": "S21",
            "params": {
                "failure": "lost_ok",
                "fail_us": 578000,
                "chunk_ms": 40,
                "delta_samples": 6000,
                "close_us": 1000,
                "es_at_us": 311000,
                "es_dur_us": 120000,
                "tail_samples": 479,
                "pace_ms": 200,
            },
            "features": ["extra_speaker", "extra_tail", "pacing"],
            "ties": [],
            "tie_seed": "a14f04f0c3dbb2e9980f78b5665ecae9",
        },
        "remove": ["lost"],
        "means": "the provider does not hang up",
    },
    "next-session-inherits-audio": {
        "signature": "buffer-inherited-by-next-session",
        "genome": {
            "scenario": "S14",
            "params": {
                "end_at_us": 365000,
                "end_order": "control_first",
                "end_gap_us": 10000,
                "close_us": 200000,
                "provider_end": "none",
                "reopen_us": 0,
                "pace_ms": 50,
            },
            "features": ["pacing"],
            "ties": [],
            "tie_seed": "146816086fd1172e46d1e63a77171f48",
        },
        "remove": ["slow_close"],
        "means": "the provider connection closes at once",
    },
    "pump-outlives-session": {
        "signature": "last-channel-gone",
        "genome": {
            "scenario": "S16",
            "params": {
                "who": "person",
                "cut_us": 309998,
                "jit_us": 10000,
                "stall_us": 0,
                "jit_seed": 6,
                "pace_ms": 10,
            },
            "features": ["jitter", "pacing"],
            "ties": [],
            "tie_seed": "85bb6a89e9de71b9c545bf8051a4f8ce",
        },
        "means": "There is none: every session that ends does this. The comparison is the repair.",
    },
}

LINK = "The link takes 20 ms each way and the provider notices speech 40 ms after hearing it. Both are settings."

#: One reply, one speaker. Each entry differs from the first in one or two settings.
RACE: list[dict[str, Any]] = [
    {"id": "agent-first", "title": "Agent first", "shown_in": "pair", "note": LINK},
    {"id": "participant-first", "title": "Participant first", "shown_in": "pair", "note": LINK},
    {"id": "cut-early", "title": "Cut in after 100 ms", "params": {"cut_us": 100_000}},
    {"id": "cut-late", "title": "Cut in after 700 ms", "params": {"cut_us": 700_000}},
    {"id": "blocks-40", "title": "40 ms blocks", "params": {"chunk_ms": 40}},
    {"id": "blocks-480", "title": "480 ms blocks", "params": {"chunk_ms": 480}},
    {"id": "paced", "title": "50 ms pause after each block", "params": {"pace_ms": 50}},
    {
        "id": "paced-blocks-40",
        "title": "40 ms blocks, 50 ms pause after each",
        "params": {"chunk_ms": 40, "pace_ms": 50},
        "fails": ["R3-clear", "R3-yield"],
        "note": "The notice of the interruption waits in the same queue as the audio. 800 ms of the old reply are ahead"
        " of it, and the bridge sends 40 ms of audio every 50 ms, so the clear goes out a second later.",
    },
    {
        "id": "zoom",
        "title": "Zoom rules",
        "platform": "zoom",
        "fails": ["L3-recover"],
        "note": "After the clear nothing more is heard. By MeetStream's documentation, Zoom then holds all audio back"
        " until it gets the command `resume_audio`, and the bridge never sends that. Not checked on a real platform.",
    },
]
HOLDS = ["R3-clear", "R3-hold", "R3-restart", "R3-stage", "R3-yield"]


def shown(path: Path, root: Path) -> str:
    return bundle_command(path.resolve().relative_to(root.resolve()))


def twin_of(spec: dict[str, Any], small: dict[str, Any]) -> dict[str, Any] | None:
    if not spec.get("remove") and not spec.get("change"):
        return None
    present = {n["key"] for n in small["graph"]}
    if missing := {*spec.get("remove", []), *spec.get("change", {})} - present:
        raise SystemExit(f"the reduced case has no {', '.join(sorted(missing))}")
    twin = copy.deepcopy(small)
    for key in spec.get("remove", []):
        twin = rebased(twin, key)
    for node in twin["graph"]:
        node["payload"].update(spec.get("change", {}).get(node["key"], {}))
    twin["case_id"] = case_id(twin)
    return twin


def build_family(paths: Paths, lab: Lab, registry: Registry, family: str, out: Path) -> dict[str, Any]:
    spec, known = WITNESSES[family], registry.families[family]
    case = compile_case(spec["genome"], paths.catalog())
    outcome = lab.run(case)
    mine = [s for s in outcome.signatures if registry.family(s) == family and spec["signature"] in s]
    if len(mine) != 1:
        raise SystemExit(f"{family}: expected one matching failure, found {outcome.signatures}")
    target = out / family / case["case_id"][:12]
    report = reduce_into(target, lab, case, "upstream", mine[0], lambda p: shown(p, paths.root))
    small = load_bundle(target / "minimal").case
    twin = twin_of(spec, small)
    if twin is not None:
        result = lab.run(twin)
        if not result.valid or family in {registry.family(s) for s in result.signatures}:
            raise SystemExit(f"{family}: the twin still fails: {result.invalid or result.signatures}")
    before = set(lab.run(small).signatures)
    fixed = lab.run(small, f"repair:{known['repair']}")
    if not fixed.valid or family in {registry.family(s) for s in fixed.signatures}:
        raise SystemExit(f"{family}: repair {known['repair']} does not remove it")
    review = {
        "schema_version": 1,
        "family": family,
        "signature": mine[0],
        "lane": "upstream",
        "reviewer": registry.document["reviewer"],
        "origin": ORIGIN,
        "genome": spec["genome"],
        "located": known["where"],
        "cold_replays": report["cold_confirmations"],
        "reduction": {k: v for k, v in report.items() if k not in ("cold_confirmations", "cpu_seconds", "signature")},
        "clean_twin": spec["means"]
        if twin is None
        else {
            "removed": spec.get("remove", []),
            "changed": spec.get("change", {}),
            "means": spec["means"],
            "family_still_seen": False,
        },
        "repair": known["repair"],
        "repair_removes_it": True,
        "repair_adds": sorted(set(fixed.signatures) - before),
        "conclusion": known["stage"],
        "doubts": known["limits"],
    }
    CaseReview.model_validate(review)
    (target / "review.json").write_text(json.dumps(review, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return review


def write_index(path: Path, document: dict[str, Any]) -> None:
    path.write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def build_cases(paths: Paths, lab: Lab, families: list[str]) -> None:
    index = paths.root / "cases" / "index.json"
    registry = Registry.load(index)
    for family in families or list(WITNESSES):
        review = build_family(paths, lab, registry, family, paths.root / "cases")
        r = review["reduction"]
        print(f"{family}: {r['original_events']} -> {r['minimal_events']} events in {r['tests']} tests")
        known = registry.families[family]
        known["cases"] = [
            {"path": p.parent.relative_to(index.parent).as_posix()}
            for p in sorted((index.parent / family).glob("*/review.json"))
        ]
    write_index(index, registry.document)


def build_examples(paths: Paths, lab: Lab) -> None:
    root, catalog = paths.root / "examples", paths.catalog()
    cuts = {name: cut for name, cut, _ in PAIR}
    entries = []

    def record(where: str, case: dict[str, Any], lane: str = "upstream") -> dict[str, Any]:
        outcome = lab.run(case, lane)
        write_bundle(root / where, outcome, lab.fingerprint(), command=shown(root / where, paths.root))
        failed = {s.split("@")[0] for s in outcome.signatures}
        return {"path": where, "synthetic": lane != "upstream", "failed": failed}

    def add(entry: dict[str, Any], result: dict[str, Any], fails: list[str], **more: Any) -> None:
        holds = [r for r in HOLDS if r not in fails]
        if set(fails) - result["failed"] or set(holds) & result["failed"]:
            raise SystemExit(f"{entry['id']}: unexpected verdicts {sorted(result['failed'])}")
        entries.append(
            {"id": entry["id"], "path": result["path"], "title": entry["title"], "note": entry.get("note", "")}
            | {"synthetic": result["synthetic"], "fails": fails, "holds": holds}
            | more
        )

    for entry in RACE:
        params = {"cut_us": cuts.get(entry["id"], cuts["agent-first"])} | entry.get("params", {})
        case = compile_case(plain_genome("S24", params), catalog)
        if "platform" in entry:
            case["settings"]["platform"] = entry["platform"]
            case["genome"] = None
            case["case_id"] = case_id(case)
        more = {"shown_in": entry.get("shown_in", "grid"), "params": {"cut_ms": params["cut_us"] // 1000}}
        add(entry, record(f"race/{entry['id']}", case), entry.get("fails", []), **more)

    edge = {
        "id": "negative",
        "title": "One sample short of a block",
        "note": "A real, passing case at the batching threshold: nothing of the old reply is sent.",
    }
    add(edge, record("negative", compile_case(plain_genome("S04", {"threshold": -1}), catalog)), [], shown_in=None)

    fault = {
        "id": "planted-fault",
        "title": "A cleared block is sent again",
        "note": "The planted fault M04 sends the last block of the old reply once more, right after the clear. The"
        " same stimulus on the unmodified bridge is the recording 'Agent first'.",
    }
    case = compile_case(plain_genome("S24", {"cut_us": cuts["agent-first"]}), catalog)
    result = record("mutant", case, "mutant:M04")
    add(fault, result, ["R3-restart", "R3-yield"], shown_in="fault", params={"cut_ms": 400})
    write_index(root / "index.json", {"schema_version": 1, "examples": entries})
    print(f"{len(entries)} examples")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="what", required=True)
    sub.add_parser("cases").add_argument("families", nargs="*", metavar="FAMILY")
    sub.add_parser("examples")
    args = parser.parse_args()
    paths = Paths.discover()
    with Lab(paths) as lab:
        if args.what == "cases":
            build_cases(paths, lab, args.families)
        else:
            build_examples(paths, lab)
    return 0


if __name__ == "__main__":
    sys.exit(main())
