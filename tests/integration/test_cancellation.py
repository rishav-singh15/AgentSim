"""Teardown and cancellation on the unmodified bridge."""

from __future__ import annotations

import pytest

from agentsim.evidence.replay import Lab
from agentsim.world.compiler import compile_case, plain_genome


@pytest.mark.parametrize("order", ["control_first", "audio_first"])
@pytest.mark.parametrize("close_us", [0, 200_000])
def test_hanging_up_leaves_the_context_but_strands_the_pump(lab: Lab, catalog: dict, order: str, close_us: int) -> None:
    outcome = lab.run(
        compile_case(plain_genome("S14", {"end_order": order, "close_us": close_us, "reopen_us": -1}), catalog)
    )
    assert outcome.valid, outcome.invalid
    by_rule = {v["rule"]: v for v in outcome.verdicts}
    assert by_rule["L1-context"]["status"] == "PASS"
    assert by_rule["L1-task"]["clause"] == "stranded-pump"
    left = outcome.view().of("task.residual")
    assert [e.payload["waiting_on"] for e in left] == ["sdk.queue:1"]
    assert outcome.result["stats"]["rescued"] == ["pump-1"], "the harness cancelled it, and says so"


def test_rescue_is_never_part_of_the_evidence(lab: Lab, catalog: dict) -> None:
    outcome = lab.run(compile_case(plain_genome("C03"), catalog))
    kinds = [r[3] for r in outcome.rows]
    assert kinds[-1] == "run.end" and "rescue" not in kinds


@pytest.mark.parametrize(
    ("where", "waiting"),
    [
        ("bind", "model.connect:1"),
        ("send", "send:control:1"),
        ("pace", "timer"),
        ("receive_control", "peer.receive:control:1"),
        ("receive_audio", "peer.receive:audio:1"),
        ("exit", "model.close:1"),
        ("queue", "sdk.queue:1"),
    ],
)
def test_cancellation_lands_on_the_named_wait(lab: Lab, catalog: dict, where: str, waiting: str) -> None:
    outcome = lab.run(compile_case(plain_genome("S18", {"where": where}), catalog))
    assert outcome.valid, outcome.invalid
    cancelled = outcome.view().of("task.cancel")
    assert [e.payload["waiting_on"] for e in cancelled] == [waiting]


def test_cancelling_a_bind_leaves_a_dead_registration(lab: Lab, catalog: dict) -> None:
    outcome = lab.run(compile_case(plain_genome("S18", {"where": "bind"}), catalog))
    triggers = [
        v["signature"].split("|")[2] for v in outcome.verdicts if v["rule"] == "L2-registry" and v["status"] == "FAIL"
    ]
    assert triggers == ["cancelled-while-binding"]


def test_next_session_can_inherit_the_old_ones_audio(lab: Lab, catalog: dict) -> None:
    """Pacing, a slow provider close and a quick reconnect together leak audio across sessions."""
    params = {"end_at_us": 250_000, "close_us": 50_000, "reopen_us": 0, "pace_ms": 50}
    outcome = lab.run(compile_case(plain_genome("S14", params, ("pacing",)), catalog))
    failed = [v for v in outcome.verdicts if v["rule"] == "L2-stale-send" and v["status"] == "FAIL"]
    assert [v["signature"].split("|")[2] for v in failed] == ["buffer-inherited-by-next-session"]
    view = outcome.view()
    leak = view.event(failed[0]["witness_ids"][0])
    assert leak.task == "pump-2" and {r[0] for r in leak.payload["content"]} >= {"X", "Y"}
