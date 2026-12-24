"""The world keeps to its script: every scheduled action happens at the instant the graph implies.

The expected instant is worked out here from the case and the recorded anchors, without the
scheduler's own arithmetic. A late action would mean that the harness, not the bridge, added
the delay.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from agentsim.evidence.replay import Lab
from agentsim.runtime.randomness import Stream
from agentsim.search.policies import sample_genome
from agentsim.wire import event_from_row
from agentsim.world.compiler import compile_case

SCRIPTED = ("model.", "socket.open", "socket.drop")


def anchors(rows: list[Any]) -> dict[str, int]:
    """First time of every event that a scripted action may wait for."""
    seen: dict[str, int] = {}
    for row in map(event_from_row, rows):
        kind, payload = row.kind, row.payload
        names = []
        if row.decision:
            names.append(f"node:{row.decision}")
        if kind == "model.connect" and payload["outcome"] == "ok":
            names.append(f"model.connected:{row.generation}")
        elif kind == "model.input" and payload.get("utt"):
            names += [f"model.input.first:{payload['utt']}", f"model.input.first:{payload['utt']}:{row.generation}"]
        elif kind == "tool.begin":
            names.append(f"tool.begin:{payload['call']}")
        elif kind == "model.command" and payload["type"] == "tool_output":
            names.append(f"tool.output:{payload['call']}")
        elif kind in ("speech.begin", "speech.end"):
            names.append(f"node:{payload['utt']}.{kind.partition('.')[2]}")
        for name in names:
            seen.setdefault(name, row.t_us)
    return seen


def test_every_scripted_action_is_on_time(lab: Lab, catalog: dict) -> None:
    scenarios = sorted(s for s, entry in catalog.items() if entry["stratum"] != "control")
    draw = Stream(99, "on-time")
    checked: Counter[str] = Counter()
    wrong = []
    for k in range(20 * len(scenarios)):
        case = compile_case(sample_genome(catalog[scenarios[k % len(scenarios)]], draw), catalog)
        result = lab.run(case)
        assert result.valid
        seen = anchors(result.rows)
        for node in case["graph"]:
            happened = seen.get(f"node:{node['key']}")
            waits = [(seen.get(anchor), offset) for anchor, offset in node["parents"]]
            if not node["kind"].startswith(SCRIPTED) or happened is None or any(at is None for at, _ in waits):
                continue
            due = max([node["earliest_us"], *(at + offset for at, offset in waits)])
            due += int(node["payload"].get("link_us", 0) or 0)
            checked[node["kind"]] += 1
            if happened != due:
                wrong.append((case["genome"]["scenario"], node["key"], due, happened))
    assert not wrong[:5]
    assert sum(checked.values()) > 10_000 and len(checked) >= 6, checked
