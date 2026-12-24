"""Make a failing case smaller while it keeps failing for the same reason.

Only stimuli are edited: whole turns, faults, chunk groups, single events, then waits,
sizes and settings. Outputs are never touched. A candidate counts as failing only if the
*same* signature appears in two runs with identical traces; anything invalid, ambiguous
or irreproducible is unresolved and is not accepted.

The result is called 1-minimal only when removing each remaining optional event, together
with whatever depends on it, was tried and resolved without the failure.
"""

from __future__ import annotations

import copy
import itertools
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentsim.contracts import Case
from agentsim.evidence.replay import BundleError, Lab, Outcome, close_ties, write_bundle
from agentsim.world.compiler import CompileError, case_id, check_graph, default_settings

MAX_TESTS = 500
MAX_CPU_S = 900.0
MAX_CHUNK = 12_000  # samples: half a second of model audio

FAIL, PASS, UNRESOLVED = "FAIL", "PASS", "UNRESOLVED"

Node = dict[str, Any]
Case_ = dict[str, Any]


def _tidy(case: Case_) -> Case_:
    """Drop media nothing refers to any more, and restate the case's identity."""
    graph = case["graph"]
    items = {n["payload"]["item"] for n in graph if n["kind"] in ("model.audio", "model.done", "model.interrupt")}
    utts = {n["payload"]["utt"] for n in graph if "utt" in n["payload"]}
    media = case["media"]
    media["items"] = {k: v for k, v in media["items"].items() if k in items}
    for name, info in media["items"].items():
        total = sum(
            n["payload"]["samples"] for n in graph if n["kind"] == "model.audio" and n["payload"]["item"] == name
        )
        info["samples"] = max(1, total)
    media["utterances"] = {k: v for k, v in media["utterances"].items() if k in utts}
    speakers = {u["speaker"] for u in media["utterances"].values()}
    media["speakers"] = {k: v for k, v in media["speakers"].items() if k in speakers}
    case["genome"] = None
    case["notes"] = []
    case["case_id"] = case_id(case)
    return case


def without(case: Case_, keys: set[str]) -> Case_:
    """Remove events, and every event that could only follow a removed one."""
    gone = set(keys)
    changed = True
    while changed:
        changed = False
        for n in case["graph"]:
            if n["key"] in gone:
                continue
            if any(a.startswith("node:") and a[5:] in gone for a, _ in n["parents"]):
                gone.add(n["key"])
                changed = True
    out = copy.deepcopy(case)
    out["graph"] = [n for n in out["graph"] if n["key"] not in gone]
    return _tidy(out)


def rebased(case: Case_, key: str) -> Case_:
    """Remove one event but keep what followed it, re-anchored to the event's own anchors."""
    out = copy.deepcopy(case)
    node = next(n for n in out["graph"] if n["key"] == key)
    out["graph"] = [n for n in out["graph"] if n["key"] != key]
    for n in out["graph"]:
        moved: list[list[Any]] = []
        for anchor, offset in n["parents"]:
            if anchor == f"node:{key}":
                moved += [[a, o + offset] for a, o in node["parents"]] or []
                n["earliest_us"] = max(n["earliest_us"], node["earliest_us"] + offset)
            else:
                moved.append([anchor, offset])
        merged: dict[str, int] = {}
        for anchor, offset in moved:
            merged[anchor] = max(merged.get(anchor, 0), offset)
        n["parents"] = [[a, o] for a, o in merged.items()]
    return _tidy(out)


def cost(case: Case_) -> tuple[Any, ...]:
    """Lexicographic size: events, disturbances, audio, waiting, unusual ties, odd settings."""
    graph = case["graph"]
    base = default_settings()
    disturb = sum(n["kind"].startswith("fault.") or n["kind"] == "socket.drop" for n in graph)
    samples = sum(n["payload"].get("samples", 0) for n in graph)
    waits = sum(o for n in graph for _, o in n["parents"]) + sum(n["earliest_us"] for n in graph)
    odd = sum(case["settings"][k] != base[k] for k in ("chunk_ms", "pace_ms", "platform", "peer", "link"))
    ties = sum(t != 0 for t in case["ties"])
    return (len(graph), disturb, samples, waits, odd, ties, len(repr(graph)))


class Unstable(ValueError):
    """The failure does not come back the same way every time, so nothing can be concluded."""


class Reducer:
    def __init__(
        self,
        lab: Lab,
        lane: str,
        signature: str,
        *,
        max_tests: int = MAX_TESTS,
        max_cpu_s: float = MAX_CPU_S,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.lab = lab
        self.lane = lane
        self.signature = signature
        self.max_tests = max_tests
        self.max_cpu_s = max_cpu_s
        self._start_s = self._cpu_s()
        self.tests = 0
        self.unresolved = 0
        self.log = log or (lambda line: None)
        self.steps: list[dict[str, Any]] = []
        self._cache: dict[str, str] = {}

    def _cpu_s(self) -> float:
        """Processor time of this process and of the workers it has used."""
        workers = getattr(self.lab, "worker_cpu_ns", lambda: 0)
        return time.process_time() + float(workers()) / 1e9

    def cpu_used(self) -> float:
        return self._cpu_s() - self._start_s

    @property
    def exhausted(self) -> bool:
        return self.tests >= self.max_tests or self.cpu_used() > self.max_cpu_s

    def test(self, case: Case_) -> str:
        """FAIL when the same failure appears twice, identically."""
        known = self._cache.get(case["case_id"])
        if known is not None:
            return known
        try:
            check_graph(case)
            Case.model_validate(case)
        except (CompileError, ValueError):
            return UNRESOLVED
        if not case["graph"]:
            return UNRESOLVED
        self.tests += 1
        first = self.lab.run(case, self.lane)
        if not first.valid or first.termination != "complete":
            self.unresolved += 1
            return UNRESOLVED
        second = self.lab.run(case, self.lane)
        if second.digest != first.digest:
            self.unresolved += 1
            return UNRESOLVED
        verdict = FAIL if self.signature in first.signatures else PASS
        self._cache[case["case_id"]] = verdict
        return verdict

    def accept(self, current: Case_, candidate: Case_, what: str) -> bool:
        if self.exhausted or cost(candidate) >= cost(current) or self.test(candidate) != FAIL:
            return False
        self.steps.append(
            {
                "step": len(self.steps) + 1,
                "what": what,
                "events": len(candidate["graph"]),
                "case_id": candidate["case_id"],
            }
        )
        self.log(f"{what}: {len(candidate['graph'])} events")
        return True

    # -- removing events --------------------------------------------------------------

    def _delete_groups(self, case: Case_, groups: list[set[str]], label: str) -> Case_:
        """Delta debugging over groups: try pieces, then complements, at growing granularity."""
        size = 2
        while len(groups) >= 1 and not self.exhausted:
            size = min(size, len(groups))
            width = -(-len(groups) // size)
            chunks = [groups[i : i + width] for i in range(0, len(groups), width)]
            progressed = False
            for chunk in chunks:
                keys = set().union(*chunk)
                candidate = without(case, keys)
                if self.accept(case, candidate, f"removed {label}"):
                    case, progressed = candidate, True
                    break
            if progressed:
                present = {n["key"] for n in case["graph"]}
                groups = [g for g in groups if g & present]
                size = max(size - 1, 2)
                continue
            if size >= len(groups):
                break
            size = min(len(groups), size * 2)
        return case

    @staticmethod
    def _groups(case: Case_, key: Callable[[Node], str]) -> list[set[str]]:
        groups: dict[str, set[str]] = {}
        for n in case["graph"]:
            if not n["required"]:
                groups.setdefault(key(n), set()).add(n["key"])
        return list(groups.values())

    def _single_deletions(self, case: Case_) -> Case_:
        """One pass over the optional events, removing or bypassing each where possible."""
        for key in [n["key"] for n in case["graph"] if not n["required"]]:
            if not any(n["key"] == key for n in case["graph"]):
                continue
            candidate = without(case, {key})
            if self.accept(case, candidate, f"dropped {key}"):
                case = candidate
                continue
            if any(a == f"node:{key}" for m in case["graph"] for a, _ in m["parents"]):
                candidate = rebased(case, key)
                if self.accept(case, candidate, f"bypassed {key}"):
                    case = candidate
        return case

    # -- simplifying what is left -------------------------------------------------------

    def _joined(self, case: Case_) -> Case_:
        """Merge neighbouring chunks of one reply: fewer events, the same audio."""
        for item in list(case["media"]["items"]):
            while not self.exhausted:
                chunks = [
                    n
                    for n in case["graph"]
                    if n["kind"] == "model.audio" and n["payload"]["item"] == item and not n["payload"]["late"]
                ]
                for left, right in itertools.pairwise(chunks):
                    total = left["payload"]["samples"] + right["payload"]["samples"]
                    if total > MAX_CHUNK:
                        continue
                    out = rebased(case, right["key"])
                    kept = next(n for n in out["graph"] if n["key"] == left["key"])
                    kept["payload"]["samples"] = total
                    out = _tidy(out)
                    if self.accept(case, out, f"joined {right['key']} to {left['key']}"):
                        case = out
                        break
                else:
                    break
        return case

    def _settings(self, case: Case_) -> Case_:
        base = default_settings()
        for name in ("pace_ms", "chunk_ms", "platform", "peer", "link"):
            if case["settings"][name] != base[name]:
                out = copy.deepcopy(case)
                out["settings"][name] = copy.deepcopy(base[name])
                if self.accept(case, _tidy(out), f"{name} back to default"):
                    case = _tidy(out)
        while case["settings"]["pace_ms"] > 10:
            out = copy.deepcopy(case)
            out["settings"]["pace_ms"] //= 2
            if not self.accept(case, _tidy(out), "halved pacing"):
                break
            case = _tidy(out)
        if any(case["ties"]):
            out = copy.deepcopy(case)
            out["ties"] = [0] * len(case["ties"])
            if self.accept(case, _tidy(out), "first legal order at every tie"):
                return _tidy(out)
            for position, draw in enumerate(case["ties"]):
                if draw:
                    out = copy.deepcopy(case)
                    out["ties"][position] = 0
                    if self.accept(case, _tidy(out), f"first legal order at tie {position + 1}"):
                        case = _tidy(out)
        return case

    def _numbers(self, case: Case_) -> Case_:
        """Shorten waits and sizes in place, one field at a time."""

        def slots(n: Node) -> list[tuple[str, Any]]:
            found: list[tuple[str, Any]] = [("wait", k) for k in range(len(n["parents"]))]
            found.append(("start", None))
            found += [("payload", f) for f in ("samples", "delay_us", "done_after_us") if f in n["payload"]]
            return found

        def read(n: Node, slot: tuple[str, Any]) -> int:
            kind, name = slot
            return int(
                n["parents"][name][1] if kind == "wait" else n["earliest_us"] if kind == "start" else n["payload"][name]
            )

        for key in [n["key"] for n in case["graph"]]:
            index = next(k for k, n in enumerate(case["graph"]) if n["key"] == key)
            for slot in slots(case["graph"][index]):
                value = read(case["graph"][index], slot)
                floor = 1 if slot[1] == "samples" else 0
                for smaller in _smaller(value, floor):
                    if case["graph"][index]["kind"] == "pcm.capture" and slot[1] == "samples" and smaller % 2:
                        continue
                    out = copy.deepcopy(case)
                    node = out["graph"][index]
                    if slot[0] == "wait":
                        node["parents"][slot[1]][1] = smaller
                    elif slot[0] == "start":
                        node["earliest_us"] = smaller
                    else:
                        node["payload"][slot[1]] = smaller
                    out = _tidy(out)
                    if self.accept(case, out, f"smaller {slot[1] if slot[0] == 'payload' else slot[0]} in {key}"):
                        case = out
                        break
        return case

    def reduce(self, case: Case_) -> tuple[Case_, dict[str, Any]]:
        case = _tidy(copy.deepcopy(case))
        original = len(case["graph"])
        # Write every tie down first, so that editing an event cannot reshuffle the rest.
        case = _tidy(close_ties(case, self.lab.run(case, self.lane)))
        if self.test(case) != FAIL:
            raise Unstable("the starting case does not reproduce this failure twice")
        levels: list[tuple[str, Callable[[Node], str]]] = [
            ("turns and faults", lambda n: n["unit"].split("/")[0]),
            ("parts of a turn", lambda n: n["unit"]),
            ("single events", lambda n: n["key"]),
        ]
        changed = True
        while changed and not self.exhausted:
            before = cost(case)
            for label, key in levels:
                case = self._delete_groups(case, self._groups(case, key), label)
            for simplify in (self._single_deletions, self._joined, self._settings, self._numbers):
                case = simplify(case)
            changed = cost(case) < before
        minimal, unresolved = self._check_minimal(case)
        report = {
            "original_events": original,
            "minimal_events": len(case["graph"]),
            "removable_left": sum(not n["required"] for n in case["graph"]),
            "tests": self.tests,
            "unresolved_tests": self.unresolved,
            "cpu_seconds": round(self.cpu_used(), 2),
            "one_minimal": minimal,
            "unresolved_deletions": unresolved,
            "stopped_early": self.exhausted,
            "signature": self.signature,
        }
        return case, report

    def _check_minimal(self, case: Case_) -> tuple[bool, list[str]]:
        """Try each remaining legal single deletion once more."""
        unresolved: list[str] = []
        for n in case["graph"]:
            if n["required"]:
                continue
            candidate = without(case, {n["key"]})
            verdict = self._cache.get(candidate["case_id"]) or self.test(candidate)
            if verdict == FAIL:
                return False, unresolved
            if verdict == UNRESOLVED:
                unresolved.append(n["key"])
        return not unresolved, unresolved


def _smaller(value: int, floor: int = 0) -> list[int]:
    """Candidate replacements for a number: the floor, round values below it, then halves."""
    out = []
    for candidate in (floor, 1_000, 10_000, 20_000, value // 2, value - value % 1_000):
        if floor <= candidate < value and candidate not in out:
            out.append(candidate)
    return out


def confirm(lab: Lab, case: Case_, lane: str, signature: str, times: int = 3) -> list[Outcome]:
    """Cold replays in fresh processes. Raises unless every one is identical and still fails."""
    outcomes = []
    for _ in range(times):
        lab.fresh()
        outcomes.append(lab.run(case, lane))
    digests = {o.digest for o in outcomes}
    if len(digests) != 1 or not all(o.valid and signature in o.signatures for o in outcomes):
        raise Unstable("the case did not repeat identically in fresh processes")
    return outcomes


def reduce_into(
    out: Path,
    lab: Lab,
    case: Case_,
    lane: str,
    signature: str,
    command: Callable[[Path], str],
    say: Callable[[str], None] = lambda line: None,
) -> dict[str, Any]:
    """Confirm, reduce, confirm again, then write ``original``, ``minimal`` and the transcript."""
    if out.exists():
        raise BundleError(f"{out} already exists; evidence is never overwritten")
    say("Checking the original three times in fresh processes.")
    original = confirm(lab, case, lane, signature)
    say("Reducing.")
    reducer = Reducer(lab, lane, signature, log=say)
    small, report = reducer.reduce(original[0].case)
    final = confirm(lab, small, lane, signature)
    report["cold_confirmations"] = {"original": len(original), "minimal": len(final)}
    out.mkdir(parents=True)
    for name, outcome in (("original", original[0]), ("minimal", final[0])):
        write_bundle(out / name, outcome, lab.fingerprint(), command=command(out / name))
    lines = [*reducer.steps, {"report": report}]
    (out / "reduction.jsonl").write_text(
        "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines), encoding="utf-8"
    )
    return report


__all__ = ["Reducer", "Unstable", "close_ties", "confirm", "cost", "rebased", "reduce_into", "without"]
