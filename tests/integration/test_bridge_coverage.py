"""The cases run the bridge's own sockets, pump and buffer, not a stand-in for them."""

from __future__ import annotations

from pathlib import Path

from agentsim import worker
from agentsim.config import Paths
from agentsim.evidence.replay import Lab
from scripts import bridge_coverage

#: Share of lines that a small sample has to reach. A larger one is in docs/source-audit.md.
LEAST = {
    "app/meetstream/outbound.py": 0.95,
    "app/meetstream/audio.py": 0.8,
    "app/meetstream/ws_handlers.py": 0.7,
    "app/realtime/pipeline.py": 0.7,
}


def test_the_critical_files_are_executed(paths: Paths, lab: Lab) -> None:
    boot = worker._BOOT
    seen, ran, invalid = bridge_coverage.executed(paths, each=2, seed=1)
    assert ran == 3 * len(paths.catalog()) and invalid == 0
    assert boot == worker._BOOT, "the worker starts normally again"
    for name, least in LEAST.items():
        known = bridge_coverage.executable(paths.upstream / name)
        assert seen[name] <= known, "only lines that hold code can be reported"
        assert len(seen[name]) / len(known) >= least, name


def test_lines_are_listed_as_ranges(tmp_path: Path) -> None:
    source = tmp_path / "sample.py"
    source.write_text("def f(x):\n    # a remark\n    y = 1\n\n    if x:\n        y = 2\n    return y\n")
    known = bridge_coverage.executable(source)
    assert known == {1, 3, 5, 6, 7}
    assert bridge_coverage.spans({3, 5, 7}, known) == "3–5, 7"
    assert bridge_coverage.spans(set(), known) == ""
