"""Which lines of the pinned bridge do the cases really execute?

Switches on Python's own line monitoring before the worker imports anything, runs every
scenario once in its plain form and a number of random cases of each, and compares the
lines that ran with the lines that could. The worker's files stay as they are.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from types import CodeType
from typing import Any

from agentsim import worker
from agentsim.config import Paths
from agentsim.evidence.replay import score
from agentsim.runtime.randomness import Stream
from agentsim.search.policies import sample_genome
from agentsim.wire import write_frame
from agentsim.world.compiler import compile_case, plain_genome

#: Runs in the worker first. Every line is reported once and then switched off, so it costs little.
PRELUDE = (
    "import atexit,json,sys;mon=sys.monitoring;seen=set();below=sys.argv[2];"
    "note=lambda c,n:(seen.add((c.co_filename,n)) if c.co_filename.startswith(below) else 0,mon.DISABLE)[1];"
    "mon.use_tool_id(mon.COVERAGE_ID,'agentsim');mon.register_callback(mon.COVERAGE_ID,mon.events.LINE,note);"
    "mon.set_events(mon.COVERAGE_ID,mon.events.LINE);"
    "atexit.register(lambda:print('LINES'+json.dumps(sorted(seen)),file=sys.stderr,flush=True));"
)


def code_objects(code: CodeType) -> Iterator[CodeType]:
    yield code
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            yield from code_objects(constant)


def executable(path: Path) -> set[int]:
    """Lines that have code, which is what the monitoring can report."""
    top = compile(path.read_text(encoding="utf-8"), str(path), "exec")
    return {line for code in code_objects(top) for _, _, line in code.co_lines() if line}


def spans(lines: set[int], known: set[int]) -> str:
    """Missed lines as ranges, joined across lines that hold no code."""
    order = sorted(known)
    groups: list[list[int]] = []
    follows = dict(pairwise(order))
    for line in sorted(lines):
        if groups and follows.get(groups[-1][-1]) == line:
            groups[-1].append(line)
        else:
            groups.append([line])
    return ", ".join(str(g[0]) if len(g) == 1 else f"{g[0]}–{g[-1]}" for g in groups)


def cases(catalog: dict[str, Any], each: int, seed: int) -> Iterator[dict[str, Any]]:
    for scenario in sorted(catalog):
        yield compile_case(plain_genome(scenario), catalog)
        for k in range(each):
            yield compile_case(sample_genome(catalog[scenario], Stream(seed, "coverage", scenario, k)), catalog)


def executed(paths: Paths, each: int, seed: int) -> tuple[dict[str, set[int]], int, int]:
    """Lines that ran, per file of the bridge, with the number of cases and of invalid ones."""
    root, boot = paths.upstream.resolve(), worker._BOOT
    ran = invalid = 0
    worker._BOOT = PRELUDE + boot  # the only change: monitoring starts first
    try:
        with worker.WorkerClient(paths.target_python, root, paths.lock_file) as client:
            for case in cases(paths.catalog(), each, seed):
                result = client.run(case)
                invalid += bool(result["invalid"] or result["isolation_attempts"] or score(case, result["rows"])[1])
                ran += 1
            told = farewell(client)
    finally:
        worker._BOOT = boot
    seen: dict[str, set[int]] = defaultdict(set)
    for name, line in json.loads(told.rpartition("LINES")[2]):
        seen[Path(name).relative_to(root).as_posix()].add(line)
    return seen, ran, invalid


def farewell(client: worker.WorkerClient) -> str:
    """Let the worker end by itself and return what it said on the way out."""
    child = client._child
    assert child.stdin is not None
    write_frame(child.stdin, {"op": "stop"})  # type: ignore[arg-type]
    child.stdin.close()
    child.wait(timeout=20)
    client._stderr.seek(0)
    return client._stderr.read().decode("utf-8", "replace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--each", type=int, default=100, help="random cases per scenario, beside the plain one")
    parser.add_argument("--seed", type=int, default=20261224)
    args = parser.parse_args()
    paths = Paths.discover()
    seen, ran, invalid = executed(paths, args.each, args.seed)
    print(
        f"{ran} cases, {invalid} invalid\n\n| File | Lines with code | Executed | Not executed |\n|---|---:|---:|---|"
    )
    for name in sorted(n for n in paths.lock()["files"] if n.startswith("app/") and n.endswith(".py")):
        known = executable(paths.upstream / name)
        if not known:
            continue
        hit = seen.get(name, set()) & known
        print(f"| `{name}` | {len(known)} | {100 * len(hit) / len(known):.0f}% | {spans(known - hit, known) or '–'} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
