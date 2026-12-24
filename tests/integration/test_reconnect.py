"""Reconnects, admission, frame formats and platform holds on the unmodified bridge."""

from __future__ import annotations

from typing import Any

import pytest

from agentsim.evidence.replay import Lab
from agentsim.world.compiler import compile_case, plain_genome


def run(
    lab: Lab, catalog: dict, scenario: str, params: dict[str, Any] | None = None, features: tuple[str, ...] = ()
) -> Any:
    outcome = lab.run(compile_case(plain_genome(scenario, params, features), catalog))
    assert outcome.valid, outcome.invalid
    return outcome


def verdicts(outcome: Any, rule: str) -> list[tuple[str, str]]:
    return [
        (v["status"], v["signature"].split("|")[2] if v["signature"] else "")
        for v in outcome.verdicts
        if v["rule"] == rule
    ]


@pytest.mark.parametrize("lead_us", [-20_000, 20_000])
def test_both_race_orders_reach_the_bridge(lab: Lab, catalog: dict, lead_us: int) -> None:
    outcome = run(lab, catalog, "S02", {"lead_us": lead_us})
    view = outcome.view()
    speech = view.of("speech.begin")[0].t_us
    first_audio = next(e.t_us for e in view.of("model.emit") if e.payload["type"] == "audio")
    assert (speech < first_audio) == (lead_us < 0)
    assert view.notices and view.notices[0].clear is not None


def test_healthy_reconnect_is_clean(lab: Lab, catalog: dict) -> None:
    outcome = run(lab, catalog, "C07")
    assert ("PASS", "") in verdicts(outcome, "L3-recover")
    assert {s for s, _ in verdicts(outcome, "R3-stage")} <= {"PASS", "NA"}


@pytest.mark.parametrize("ending", ["interrupted", "finished"])
def test_staged_audio_survives_a_control_gap(lab: Lab, catalog: dict, ending: str) -> None:
    outcome = run(lab, catalog, "S13", {"ending": ending})
    want = "interrupt-while-disconnected" if ending == "interrupted" else "end-while-disconnected"
    assert ("FAIL", want) in verdicts(outcome, "R3-stage")
    leak = next(m for m in outcome.view().audio_messages() if len({s.item for s in m.spans}) == 2)
    assert [r[0] for r in leak.attempt.payload["content"] if r[0] != "?"] == ["X", "Y"], "heard in the audio itself"


def test_the_same_story_without_a_gap_is_clean(lab: Lab, catalog: dict) -> None:
    """The control: only the disconnect is taken away."""
    case = compile_case(plain_genome("S13"), catalog)
    case["graph"] = [n for n in case["graph"] if not n["key"].endswith((".c2", "drop.c1"))]
    for node in case["graph"]:
        node["parents"] = [p for p in node["parents"] if p[0] != "node:ready.c2"]
    outcome = lab.run(case)
    assert outcome.valid and ("PASS", "") in verdicts(outcome, "R3-stage")
    assert not [s for s, _ in verdicts(outcome, "R3-stage") if s == "FAIL"]


def test_failed_start_locks_the_channel(lab: Lab, catalog: dict) -> None:
    outcome = run(lab, catalog, "S23")
    failed = next(v for v in outcome.verdicts if v["rule"] == "L2-registry" and v["status"] == "FAIL")
    assert failed["detail"]["refused_reconnects"] == 1
    closes = [e.payload["code"] for e in outcome.view().of("socket.close")]
    assert closes == [1008], "the retry is refused as a policy violation"


def test_without_the_failure_the_same_retry_works(lab: Lab, catalog: dict) -> None:
    case = compile_case(plain_genome("S23"), catalog)
    case["graph"] = [n for n in case["graph"] if n["key"] != "start_fault"]
    outcome = lab.run(case)
    assert outcome.valid and ("PASS", "") in verdicts(outcome, "L3-recover")
    assert not [s for s, _ in verdicts(outcome, "L2-registry") if s == "FAIL"]


def test_tool_result_lost_in_a_gap_mutes_the_agent(lab: Lab, catalog: dict) -> None:
    """A control gap that covers the end of a tool call leaves the depth counter up for good."""
    params = {"tool_after": 3, "hold_us": 600_000, "gap_at_us": 528_000, "gap_us": 400_000, "gap_in_flight": "lose"}
    outcome = lab.run(compile_case(plain_genome("S15", params, ("disconnect",)), catalog))
    assert outcome.valid, outcome.invalid
    ended = [e for e in outcome.view().consumes if e.payload["type"] == "tool_end"]
    assert ended and not ended[0].payload["control_open"]
    assert ("FAIL", "tool-depth-stuck") in verdicts(outcome, "L3-recover")
    assert {e.payload["depth"] for e in outcome.view().consumes if e.item == "Y"} == {1}

    without_gap = lab.run(compile_case(plain_genome("S15", {"tool_after": 3, "hold_us": 600_000}), catalog))
    assert ("PASS", "") in verdicts(without_gap, "L3-recover")
    assert {e.payload["depth"] for e in without_gap.view().consumes if e.item == "Y"} == {0}


@pytest.mark.parametrize(
    ("wire", "status"),
    [("01", {"PASS"}), ("legacy", {"PASS"}), ("04-24", {"FAIL"}), ("04-32", {"FAIL"}), ("switch", {"PASS", "FAIL"})],
)
def test_documented_frame_formats(lab: Lab, catalog: dict, wire: str, status: set[str]) -> None:
    assert {s for s, _ in verdicts(run(lab, catalog, "S19", {"wire": wire}), "C-format")} == status


@pytest.mark.parametrize("platform", ["meet", "zoom", "teams"])
def test_what_an_interruption_costs_on_each_platform(lab: Lab, catalog: dict, platform: str) -> None:
    outcome = run(lab, catalog, "S01", {"platform": platform})
    recover = verdicts(outcome, "L3-recover")
    if platform == "meet":
        assert recover == [("PASS", "")]
    else:
        assert recover == [("FAIL", "held-without-resume")]
        assert not [m for m in outcome.view().messages.values() if m.command == "resume_audio"]


def test_a_tool_call_alone_mutes_gated_platforms(lab: Lab, catalog: dict) -> None:
    """The bridge clears the queue when a tool starts, so no interruption is needed."""
    case = compile_case(plain_genome("C06"), catalog)
    case["settings"]["platform"] = "zoom"
    done = next(n for n in case["graph"] if n["key"] == "X.done")
    case["graph"].append(
        {**done, "key": "call", "kind": "model.tool", "parents": [["node:X.done", 10_000]], "unit": "tool:call",
         "payload": {"gen": 1, "call": "call", "name": "sim_lookup", "after_item": None, "tool_decision": "d",
                     "arguments": '{"decision":"d","hold_us":0}'}}
    )  # fmt: skip
    outcome = lab.run(case)
    assert outcome.valid
    assert ("FAIL", "held-without-resume") in verdicts(outcome, "L3-recover")


def test_audio_before_admission_is_lost(lab: Lab, catalog: dict) -> None:
    early = run(lab, catalog, "S20", {"offset_us": -100_000})
    assert verdicts(early, "C-admission") == [("FAIL", "early-reply")]
    assert verdicts(run(lab, catalog, "S20", {"offset_us": 100_000}), "C-admission") == []


@pytest.mark.parametrize(
    ("who", "status"), [("person", "PASS"), ("self", "PASS"), ("configured", "PASS"), ("substring", "FAIL")]
)
def test_who_is_ignored(lab: Lab, catalog: dict, who: str, status: str) -> None:
    assert [s for s, _ in verdicts(run(lab, catalog, "S16", {"who": who}), "C-identity")] == [status]


@pytest.mark.parametrize(
    ("failure", "status"),
    [("lost_ok", "PASS"), ("lost_error", "PASS"), ("no_close_frame", "PASS"), ("lost_away", "FAIL")],
)
def test_only_a_1001_hang_up_leaves_the_agent_deaf(lab: Lab, catalog: dict, failure: str, status: str) -> None:
    outcome = run(lab, catalog, "S21", {"failure": failure})
    assert [s for s, _ in verdicts(outcome, "L3-listen")] == [status]
    sessions = len(outcome.view().of("session.start"))
    assert sessions == (1 if status == "FAIL" else 2)


def test_a_ready_that_outlives_its_connection_is_not_a_connection(lab: Lab, catalog: dict) -> None:
    """Found in a random sweep: a stalled ``ready`` arrived after the drop and looked like a live socket."""
    params = {
        "chunk_ms": 80, "delta_samples": 6000, "threshold": -1, "blocks": 2, "extra_notice_us": 100_000,
        "gap_at_us": 259_000, "gap_us": 910_000, "gap_in_flight": "deliver",
        "jit_us": 50_000, "stall_us": 500_000, "jit_seed": 0,
    }  # fmt: skip
    outcome = run(lab, catalog, "S08", params, ("delayed_model", "disconnect", "jitter"))
    drop = next(e for e in outcome.view().of("socket.drop") if e.channel == "control")
    late = [e for e in outcome.view().of("socket.text") if e.channel == "control" and e.epoch == 1 and e.i > drop.i]
    assert late, "the case still contains the late message"
    assert verdicts(outcome, "L3-recover") == [("NA", "")]
