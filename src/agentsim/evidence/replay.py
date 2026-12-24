"""Run cases, seal their evidence, and check that a sealed case still does what it did.

Three operations stay separate: *strict replay* executes the real code again under the
recorded choices and compares every record; *rescore* re-reads the recorded events only;
*compare* runs the stimulus against something else and reports the difference.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from agentsim import __version__
from agentsim.config import MissingEnvironment, Paths, engine_digest, oracle_digest
from agentsim.contracts import Case, Choice, EventRecord, Manifest, VerdictRecord
from agentsim.doctor import fingerprint
from agentsim.evidence.ledger import LedgerError, View
from agentsim.evidence.oracles import REVISION, RULES, failures, judge
from agentsim.evidence.redact import assert_clean, safe_relative
from agentsim.search.features import Features, extract, progress, timeline_digest
from agentsim.wire import (
    Event,
    canonical,
    digest,
    digest_bytes,
    event_from_dict,
    event_from_row,
    event_to_dict,
    loads,
    trace_digest,
)
from agentsim.worker import WorkerClient

MAX_BUNDLE_FILE = 32 * 1024 * 1024
PAYLOAD_FILES = (
    "case.json",
    "choices.jsonl",
    "events.jsonl",
    "verdicts.json",
    "coverage.json",
    "media.json",
    "explain.md",
)


class BundleError(ValueError):
    """A bundle is incomplete, altered or outside the contract."""


class ReplayMismatch(RuntimeError):
    """The code did something other than what was recorded."""

    def __init__(self, message: str, detail: dict[str, Any]) -> None:
        super().__init__(message)
        self.detail = detail


class Outcome(NamedTuple):
    """One executed and scored case."""

    case: dict[str, Any]
    lane: str
    rows: list[list[Any]]
    choices: list[dict[str, Any]]
    digest: str
    invalid: dict[str, Any] | None
    termination: str
    verdicts: list[dict[str, Any]]
    signatures: list[str]
    result: dict[str, Any]

    @property
    def valid(self) -> bool:
        return self.invalid is None

    def view(self) -> View:
        return View(self.rows, self.case)

    def features(self) -> Features:
        return extract((event_from_row(r) for r in self.rows), self.case)


def score(case: dict[str, Any], rows: list[list[Any]]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Verdicts for a trace, and why it is invalid when it contradicts itself."""
    try:
        view = View(rows, case)
    except LedgerError as error:
        return [], {"class": "LedgerError", "text": str(error)}
    verdicts = judge(view)
    if view.problems:
        return verdicts, {"class": "LedgerError", "text": view.problems[0]}
    return verdicts, None


class Lab:
    """A worker plus the scoring that goes with it. ``fresh()`` restarts the process."""

    def __init__(self, paths: Paths, start: Callable[[], WorkerClient] | None = None) -> None:
        self.paths = paths
        self._start = start or paths.worker
        self._worker: WorkerClient | None = None
        self._retired_ns = 0

    @property
    def worker(self) -> WorkerClient:
        if self._worker is None:
            self._worker = self._start()
        return self._worker

    def fresh(self) -> Lab:
        self.close()
        return self

    def worker_cpu_ns(self) -> int:
        """Processor time of every worker this lab has used, as of the last answer."""
        return self._retired_ns + (self._worker.cpu_ns if self._worker is not None else 0)

    def close(self) -> None:
        if self._worker is not None:
            self._retired_ns += self._worker.cpu_ns
            self._worker.close()
            self._worker = None

    def __enter__(self) -> Lab:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def fingerprint(self) -> dict[str, Any]:
        return fingerprint(self.worker.hello, self.paths.lock())

    def run(
        self,
        case: dict[str, Any],
        lane: str = "upstream",
        *,
        recorded: list[dict[str, Any]] | None = None,
        observe: bool = True,
        timeout: float = 30.0,
    ) -> Outcome:
        result = self.worker.run(
            case, recorded=recorded, observe=observe, mutant=self.paths.transform(lane), timeout=timeout
        )
        rows, invalid = result["rows"], result["invalid"]
        verdicts: list[dict[str, Any]] = []
        if invalid is None and observe:
            verdicts, invalid = score(case, rows)
        if result["isolation_attempts"]:
            invalid = {"class": "IsolationError", "text": ", ".join(result["isolation_attempts"])}
        if result["invalid"] is not None or result["isolation_attempts"]:
            self.close()  # an aborted run may leave anything behind; the next case gets a new process
        return Outcome(
            case,
            lane,
            rows,
            result["choices"],
            result["digest"],
            invalid,
            result["termination"],
            verdicts,
            failures(verdicts) if invalid is None else [],
            result,
        )


@contextlib.contextmanager
def other_lab(paths: Paths, upstream: Path) -> Iterator[tuple[Lab, dict[str, Any]]]:
    """A lab for a different checkout, in the pinned environment. What differs is stated."""
    paths.require_target()
    root = upstream.resolve()
    if not (root / "app").is_dir():
        raise MissingEnvironment(f"{upstream} does not look like a checkout of the bridge")
    lock = paths.lock()
    files = {name: digest_bytes((root / name).read_bytes()) for name in lock["files"] if (root / name).is_file()}
    changed = sum(files.get(name) != want for name, want in lock["files"].items())
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    commit = head.stdout.strip() if head.returncode == 0 else "an unknown revision"
    scope = {"commit": commit, "changed_files": changed, "environment": "the pinned interpreter and packages"}
    with tempfile.TemporaryDirectory(prefix="agentsim-") as scratch:
        note = Path(scratch) / "lock.json"
        note.write_bytes(canonical({**lock, "files": files}))
        with Lab(paths, lambda: WorkerClient(paths.target_python, root, note)) as lab:
            yield lab, scope


def close_ties(case: dict[str, Any], outcome: Outcome) -> dict[str, Any]:
    """The same case with every tie draw written down, so it no longer needs its stream."""
    return {**case, "ties": [c["raw_draw"] for c in outcome.choices]}


# -- explanations -------------------------------------------------------------------------------


def causal_chain(view: View, witness: int, limit: int = 14) -> list[Event]:
    """Ancestors of a record, oldest first. When the chain is long its middle is dropped."""
    found: dict[int, Event] = {}
    stack = [witness]
    while stack:
        i = stack.pop()
        if i in found:
            continue
        event = view.event(i)
        found[i] = event
        stack += event.parents
    chain = [found[i] for i in sorted(found)]
    if len(chain) > limit:
        chain = chain[: limit // 2] + chain[-(limit - limit // 2) :]
    return chain


def _detail(event: Event) -> str:
    """The part of a record a reader needs, in a few words."""
    p, kind = event.payload, event.kind
    if kind == "send.attempt":
        carried = f" with {', '.join(str(r[0]) for r in p['content'])}" if "content" in p else ""
        return f"{p['command']} #{p['msg']}{carried}"
    if kind == "bridge.consume":
        control = "open" if p["control_open"] else "absent"
        return f"{p['type']}, control {control}, {p['staged'] // 2} samples staged"
    if kind in ("buffer.append", "buffer.remove"):
        return f"{p['before'] // 2} → {p['after'] // 2} samples"
    if kind == "buffer.drop":
        return f"{p['bytes'] // 2} samples discarded"
    if kind == "buffer.flush":
        return f"{p['bytes'] // 2} samples"
    if kind == "handler.exit":
        return f"{p['outcome']}, still registered: {'yes' if p['still_registered'] else 'no'}"
    if kind == "speech.begin":
        return f"{p['utt']} ({p['intent']})"
    if kind == "peer.reject":
        return f"{p['command']} #{p['msg']}: {p['reason']}"
    if kind == "queue.clear":
        return f"{p['samples_dropped']} samples dropped"
    if kind == "render.span":
        return f"#{p['msg']}: {p['samples']} of {p['of']} samples"
    if kind == "task.residual":
        return f"{p['role']} waiting on {p['waiting_on']}"
    if kind == "log":
        return f"{p['level']}: {p['template']}"
    if kind == "socket.drop":
        return f"code {p['code']}"
    if kind == "socket.bind":
        return str(p["result"])
    if kind == "socket.text":
        return str(p["command"])
    if kind in ("sdk.enqueue", "model.emit"):
        return str(p["type"])
    if kind in ("peer.deliver", "queue.add", "render.start", "send.return"):
        return f"#{p['msg']}"
    return ""


def describe(event: Event) -> str:
    where = f"{event.channel} {event.epoch}" if event.channel else ""
    return " · ".join(x for x in (event.kind, where, event.item or "", _detail(event)) if x)


def explain(case: dict[str, Any], lane: str, view: View, verdicts: list[dict[str, Any]], command: str) -> str:
    """Plain-language account of a case. States its limits and ends with one command."""
    synthetic = lane != "upstream"
    lines = [f"# {case['scenario']}: what this case shows", ""]
    if synthetic:
        lines += [
            f"**Synthetic fault {lane.removeprefix('mutant:')}.** This is not behaviour of the upstream bridge.",
            "",
        ]
    lines += [
        f"- Code under test: the pinned bridge{' with one labelled fault' if synthetic else ', unmodified'},"
        f" profile {case['profile']}",
        "- Model events are scripted. Playback is a model of the platform, not a recording.",
        f"- Stimulus: {len(case['graph'])} scripted events, platform rule set `{case['settings']['platform']}`,"
        f" {case['settings']['chunk_ms']} ms blocks, {case['settings']['pace_ms']} ms pacing",
        "",
    ]
    failed = [v for v in verdicts if v["status"] == "FAIL"]
    if failed:
        lines.append("## What failed")
        for v in failed:
            bound = (
                f" (measured {v['measured'] / 1000:g} ms, limit {v['threshold'] / 1000:g} ms)"
                if v["measured"] is not None and v["threshold"] is not None
                else ""
            )
            lines += [
                "",
                f"**{v['rule']}** — {RULES[v['rule']][0]}.",
                f"{v['reason'][:1].upper()}{v['reason'][1:]}{bound}. Category: {v['category']}. Scope: {v['scope']}.",
                "",
                "| ms | record |",
                "|---:|---|",
            ]
            for event in causal_chain(view, v["witness_ids"][0]):
                lines.append(f"| {event.t_us / 1000:g} | {describe(event)} |")
        lines.append("")
    else:
        lines += ["No rule failed in this case.", ""]
    unknown = sorted({v["rule"] for v in verdicts if v["status"] == "UNKNOWN"})
    lines.append("## What it cannot say")
    lines += [
        "",
        "- Whether a real provider produces this event order, or how often it happens in calls.",
        "- What a participant actually heard: playback here is modelled.",
    ]
    if unknown:
        lines.append(f"- Undecided here: {', '.join(unknown)}.")
    lines += ["", "## Run it again", "", "```", command, "```", ""]
    return "\n".join(lines)


# -- bundles -----------------------------------------------------------------------------------------


def _json(obj: Any) -> bytes:
    return canonical(obj) + b"\n"


def _lines(items: Iterable[Any]) -> bytes:
    return b"".join(canonical(x) + b"\n" for x in items)


def coverage(case: dict[str, Any], rows: list[list[Any]]) -> dict[str, Any]:
    events = [event_from_row(r) for r in rows]
    features = extract(events, case)
    share = progress(events, case)
    return {
        "counts": {k: len(v) for k, v in features.items()},
        "timeline": timeline_digest(features),
        "progress": [share.numerator, share.denominator],
    }


def write_bundle(
    directory: Path, outcome: Outcome, print_: dict[str, Any], *, command: str, level: str = "D1"
) -> dict[str, Any]:
    """Seal one outcome. The directory appears complete or not at all."""
    if directory.exists():
        raise BundleError(f"{directory} already exists; evidence is never overwritten")
    if not outcome.valid:
        raise BundleError(f"an invalid run cannot be sealed: {outcome.invalid}")
    case = close_ties(outcome.case, outcome)
    view = outcome.view()
    files = {
        "case.json": _json(case),
        "choices.jsonl": _lines(outcome.choices),
        "events.jsonl": _lines(event_to_dict(event_from_row(r)) for r in outcome.rows),
        "verdicts.json": _json(outcome.verdicts),
        "coverage.json": _json(coverage(case, outcome.rows)),
        "media.json": _json({**case["media"], "source": "generated from integers; no recording is involved"}),
        "explain.md": explain(case, outcome.lane, view, outcome.verdicts, command).encode("utf-8"),
    }
    manifest = {
        "schema_version": 1,
        "run_id": digest([case["case_id"], outcome.lane, outcome.digest]),
        "case_id": case["case_id"],
        "lane": outcome.lane,
        "profile": case["profile"],
        "agentsim_version": __version__,
        "engine_digest": engine_digest(),
        "oracle_revision": REVISION,
        "fingerprint": print_,
        "replay_level": level,
        "termination": outcome.termination,
        "trace_digest": outcome.digest,
        "choices_digest": digest(outcome.choices),
        "verdict_digest": digest(outcome.verdicts),
        "files": {name: digest_bytes(data) for name, data in files.items()},
    }
    Manifest.model_validate(manifest)
    files["manifest.json"] = _json(manifest)
    for name, data in files.items():
        assert_clean(data.decode("utf-8"), name)
    sums = "".join(f"{digest_bytes(data)}  {name}\n" for name, data in sorted(files.items()))
    directory.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(tempfile.mkdtemp(prefix=f".{directory.name}.", dir=directory.parent))
    try:
        for name, data in files.items():
            (partial / name).write_bytes(data)
        (partial / "SHA256SUMS").write_text(sums, encoding="utf-8")
        os.chmod(partial, 0o755)
        os.replace(partial, directory)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return manifest


class Bundle(NamedTuple):
    path: Path
    manifest: dict[str, Any]
    case: dict[str, Any]
    choices: list[dict[str, Any]]
    rows: list[list[Any]]
    verdicts: list[dict[str, Any]]


def verify_sums(directory: Path) -> dict[str, bytes]:
    """Read every listed file, checking digests, sizes and names. Unlisted files are refused."""
    sums = directory / "SHA256SUMS"
    if not sums.is_file():
        raise BundleError(f"{directory.name} has no SHA256SUMS")
    wanted: dict[str, str] = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        want, _, name = line.partition("  ")
        wanted[name] = want
    present = {p.name for p in directory.iterdir()} - {"SHA256SUMS"}
    if present != set(wanted):
        raise BundleError(f"unexpected or missing files: {', '.join(sorted(present ^ set(wanted)))}")
    data: dict[str, bytes] = {}
    for name, want in wanted.items():
        path = safe_relative(directory, name)
        if path.stat().st_size > MAX_BUNDLE_FILE:
            raise BundleError(f"{name} is larger than the contract allows")
        data[name] = path.read_bytes()
        if digest_bytes(data[name]) != want:
            raise BundleError(f"{name} does not match its checksum")
    return data


def load_bundle(directory: Path) -> Bundle:
    """Verify, parse and validate a bundle. Nothing in it can name code or paths to load."""
    data = verify_sums(directory)
    missing = [n for n in (*PAYLOAD_FILES, "manifest.json") if n not in data]
    if missing:
        raise BundleError(f"bundle lacks {', '.join(missing)}")
    manifest = loads(data["manifest.json"])
    Manifest.model_validate(manifest)
    for name, want in manifest["files"].items():
        if digest_bytes(data[name]) != want:
            raise BundleError(f"{name} does not match the manifest")
    case = loads(data["case.json"])
    Case.model_validate(case)
    choices = [loads(line) for line in data["choices.jsonl"].splitlines()]
    for choice in choices:
        Choice.model_validate(choice)
    rows = []
    for line in data["events.jsonl"].splitlines():
        document = loads(line)
        EventRecord.model_validate(document)
        rows.append(list(event_from_dict(document)))
    verdicts = loads(data["verdicts.json"])
    for verdict in verdicts:
        VerdictRecord.model_validate(verdict)
    if trace_digest(rows) != manifest["trace_digest"]:
        raise BundleError("the events do not match the recorded trace digest")
    return Bundle(directory, manifest, case, choices, rows, verdicts)


# -- replaying ------------------------------------------------------------------------------------------


def first_difference(want: list[list[Any]], got: list[list[Any]]) -> dict[str, Any]:
    """The first record that differs, with the two before it."""
    for index in range(max(len(want), len(got))):
        a = want[index] if index < len(want) else None
        b = got[index] if index < len(got) else None
        if a != b:
            before = [describe(event_from_row(r)) for r in want[max(0, index - 2) : index]]
            return {
                "record": index + 1,
                "recorded": describe(event_from_row(a)) if a else "nothing",
                "observed": describe(event_from_row(b)) if b else "nothing",
                "recorded_ms": a[1] / 1000 if a else None,
                "observed_ms": b[1] / 1000 if b else None,
                "after": before,
            }
    return {}


def environment_differences(bundle: Bundle, lab: Lab) -> dict[str, tuple[Any, Any]]:
    here = lab.fingerprint()
    there = bundle.manifest["fingerprint"]
    return {k: (there[k], here[k]) for k in there if there[k] != here.get(k)}


def replay(bundle: Bundle, lab: Lab, *, strict: bool) -> dict[str, Any]:
    """Execute the real code again under the recorded choices and compare everything."""
    different = environment_differences(bundle, lab)
    if strict and different:
        name, (there, here) = next(iter(different.items()))
        raise MissingEnvironment(
            f"strict replay needs the recorded environment: {name} was {there}, here it is {here}."
            " Run without --strict to try it on this one."
        )
    outcome = lab.run(bundle.case, bundle.manifest["lane"], recorded=bundle.choices)
    if not outcome.valid:
        raise ReplayMismatch(
            f"the replay did not complete: {outcome.invalid}",
            first_difference(bundle.rows, outcome.rows) | {"invalid": outcome.invalid},
        )
    if outcome.digest != bundle.manifest["trace_digest"]:
        detail = first_difference(bundle.rows, outcome.rows)
        raise ReplayMismatch(
            f"record {detail['record']} differs: recorded {detail['recorded']!r}, observed {detail['observed']!r}",
            detail,
        )
    if digest(outcome.verdicts) != bundle.manifest["verdict_digest"]:
        raise ReplayMismatch("the events match but the verdicts differ: the monitors have changed", {})
    return {
        "records": len(outcome.rows),
        "choices": len(outcome.choices),
        "trace_digest": outcome.digest,
        "failures": outcome.signatures,
        "environment": "recorded" if not different else "different: " + ", ".join(different),
        "engine_changed": bundle.manifest["engine_digest"] != engine_digest(),
    }


def rescore(bundle: Bundle) -> dict[str, Any]:
    """Apply today's monitors to the recorded events. Says nothing about execution."""
    verdicts, invalid = score(bundle.case, bundle.rows)
    return {
        "same": digest(verdicts) == bundle.manifest["verdict_digest"],
        "invalid": invalid,
        "failures": failures(verdicts),
        "recorded_failures": failures(bundle.verdicts),
        "verdicts": verdicts,
        "oracle_digest": oracle_digest(),
    }


def compare(bundle: Bundle, other: Lab) -> dict[str, Any]:
    """Run the same stimulus against another checkout. The original stays untouched."""
    outcome = other.run(bundle.case, "upstream")
    before, after = set(failures(bundle.verdicts)), set(outcome.signatures)
    return {
        "valid": outcome.valid,
        "invalid": outcome.invalid,
        "identical_trace": outcome.digest == bundle.manifest["trace_digest"],
        "first_difference": first_difference(bundle.rows, outcome.rows),
        "still_failing": sorted(before & after),
        "no_longer_failing": sorted(before - after),
        "newly_failing": sorted(after - before),
    }


def summary(outcome: Outcome) -> str:
    """A few lines for a terminal."""
    if not outcome.valid:
        return f"invalid run: {outcome.invalid}"
    lines = []
    for v in outcome.verdicts:
        if v["status"] in ("FAIL", "UNKNOWN"):
            measured = f"  {v['measured'] / 1000:g} ms" if v["measured"] is not None else ""
            lines.append(f"  {v['status']:<7} {v['rule']:<14} {v['reason']}{measured}")
    counts: dict[str, int] = {}
    for v in outcome.verdicts:
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    head = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    return "\n".join([f"  {head}", *lines])


def dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False)
