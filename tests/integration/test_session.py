"""The SDK path: exact byte counts, V6 against the lite session, tools, and mutants."""

from __future__ import annotations

from typing import Any

import pytest

from agentsim.evidence.replay import Lab
from agentsim.world.compiler import compile_case, plain_genome


def sent(outcome: Any) -> list[tuple[str, list[Any]]]:
    return [(c[3]["command"], c[3].get("content", [])) for c in outcome.result["commands"] if c[3]["command"] != "ack"]


@pytest.mark.parametrize(
    ("samples", "blocks"),
    [(1, [2]), (5759, [11518]), (5760, [11520]), (5761, [11520, 2]), (11520, [11520, 11520])],
)
def test_block_and_tail_sizes_at_the_defaults(lab: Lab, catalog: dict, samples: int, blocks: list[int]) -> None:
    """V2: 240 ms is 5,760 samples in, 11,520 samples out, and the tail goes at the end."""
    genome = plain_genome("C04")
    genome["params"]["x_samples"] = samples
    outcome = lab.run(compile_case(genome, catalog))
    audio = list(outcome.view().audio_messages())
    assert [m.samples for m in audio] == blocks
    assert all(m.sample_rate == 48000 and m.attempt.payload["encoding"] == "pcm16" for m in audio)
    view = outcome.view()
    assert view.unstaged == [] and view.problems == []
    assert sum(s.right - s.left for s in view.played) == sum(blocks) * 250


def test_every_sample_is_accounted_for(lab: Lab, catalog: dict) -> None:
    """Accepted = sent + discarded + still staged, at the model's rate."""
    for scenario in ("S01", "S04", "S08", "S13", "S15"):
        view = lab.run(compile_case(plain_genome(scenario), catalog)).view()
        staged = sum(e.payload["bytes"] for e in view.of("buffer.append"))
        left = sum(e.payload["bytes"] for e in view.of("buffer.remove", "buffer.flush"))
        dropped = sum(e.payload["bytes"] for e in view.of("buffer.drop"))
        assert staged == left + dropped + 2 * view.of("registry")[-1].payload["staged"]
        assert sum(m.samples for m in view.audio_messages()) * 2 == left * 2


@pytest.mark.parametrize("scenario", ["S01", "S02", "S04", "S07", "S08", "S11", "S13", "S14", "S15", "S21"])
def test_lite_session_agrees_with_the_real_one(lab: Lab, catalog: dict, scenario: str) -> None:
    """V6: the same provider script gives the same outbound messages without the SDK's session."""
    case = compile_case(plain_genome(scenario), catalog)
    real = lab.run(case)
    lite = lab.run({**case, "profile": "B-lite"})
    assert lite.valid, lite.invalid
    assert sent(real) == sent(lite)
    assert [c[0] for c in real.result["commands"]] == [c[0] for c in lite.result["commands"]]


def test_tool_calls_run_through_the_sdk(lab: Lab, catalog: dict) -> None:
    outcome = lab.run(compile_case(plain_genome("S15", {"calls": 2}), catalog))
    view = outcome.view()
    kinds = [e.payload["type"] for e in view.consumes if e.payload["type"].startswith("tool")]
    assert kinds == ["tool_start", "tool_end", "tool_start", "tool_end"]
    assert len(view.of("tool.commit")) == 2
    assert view.of("registry")[-1].payload["depth"] == 0
    chats = [m for m in view.messages.values() if m.command == "sendmsg"]
    assert len(chats) == 2, "the bridge posts each tool result to the meeting chat"


EXPECTED = {
    "M01": ("S01", {}, (), "R3-clear", "missing-clear"),
    "M02": ("S01", {}, (), "R3-stage", "surviving-tail"),
    "M03": ("S01", {"cut_us": 300_000}, (), "R3-clear", "late-clear"),
    "M04": ("S01", {}, (), "R3-restart", "requeued-after-clear"),
    "M05": ("C07", {}, (), "L2-registry", "live-socket-forgotten"),
    "M06": ("S14", {}, (), "L1-context", "never-exited"),
    "M07": (
        "S21",
        {"chunk_ms": 40, "delta_samples": 6000, "failure": "closed_ok", "fail_us": 100_000},
        ("pacing",),
        "L2-wrong-close",
        "closed-by-old-pump",
    ),
    "M08": ("S21", {"chunk_ms": 240, "fail_us": 100_000}, (), "L2-stale-send", "sent-after-close"),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_each_planted_fault_is_seen_and_its_control_is_clean(lab: Lab, catalog: dict, name: str) -> None:
    scenario, params, features, rule, clause = EXPECTED[name]
    case = compile_case(plain_genome(scenario, params, features), catalog)
    control, broken = lab.run(case), lab.run(case, f"mutant:{name}")
    assert broken.valid, broken.invalid

    def hits(outcome: Any) -> list[str]:
        return [v["clause"] for v in outcome.verdicts if v["rule"] == rule and v["status"] == "FAIL"]

    assert clause in hits(broken)
    assert clause not in hits(control)
    assert any(r[3] == "mutant.active" for r in broken.rows)
    assert not any(r[3] == "mutant.active" for r in control.rows)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_a_planted_fault_stays_quiet_when_not_triggered(lab: Lab, catalog: dict, name: str) -> None:
    """The adjacent negative: one healthy reply, nobody interrupts, nothing reconnects."""
    case = compile_case(plain_genome("C04", {"x_samples": 480}), catalog)
    control, broken = lab.run(case), lab.run(case, f"mutant:{name}")
    assert control.signatures == broken.signatures
    assert not any(r[3] == "mutant.active" for r in broken.rows)


def race(lab: Lab, catalog: dict, **params: Any) -> Any:
    outcome = lab.run(compile_case(plain_genome("S00", params), catalog))
    assert outcome.valid, outcome.invalid
    return outcome


def origin(outcome: Any) -> int:
    """The fixture's time zero: the first of the eleven staged chunks."""
    return int(outcome.view().of("model.connect")[0].t_us) + 150_000


def timeline(outcome: Any) -> list[tuple[str, int, int]]:
    """Every audio or clear message as (command, sent, delivered), in ms after the origin."""
    t0, out = origin(outcome), []
    for message in outcome.view().messages.values():
        if message.command in ("sendaudio", "interrupt"):
            sent, reached = message.attempt.t_us, message.delivered.t_us
            out.append((message.command, (sent - t0) // 1000, (reached - t0) // 1000))
    return out


def played(outcome: Any, item: str) -> list[tuple[int, int]]:
    """Joined half-open spans in which ``item`` was audible, in ms after the origin."""
    t0, joined = origin(outcome) * 12, []
    for span in outcome.view().played:
        if span.item != item or span.left == span.right:
            continue
        if joined and joined[-1][1] == span.left:
            joined[-1][1] = span.right
        else:
            joined.append([span.left, span.right])
    return [((left - t0) // 12_000, (right - t0) // 12_000) for left, right in joined]


def test_race_audio_first_then_interruption(lab: Lab, catalog: dict) -> None:
    """Order A of the worked fixture: the block goes out, then the clear, and nothing is heard."""
    outcome = race(lab, catalog, order="audio_first")
    view = outcome.view()
    first_input = view.of("model.input")[0]
    assert first_input.t_us == origin(outcome) + 200_000, (
        "the first complete frame reaches the model after the eleventh chunk"
    )
    assert timeline(outcome)[:2] == [("sendaudio", 220, 240), ("interrupt", 220, 240)]
    assert view.audio_messages()[0].samples == 11_520
    assert played(outcome, "X") == []
    assert not [v for v in outcome.verdicts if v["status"] == "FAIL" and v["rule"].startswith("R3")]


def test_race_interruption_first_then_a_late_chunk(lab: Lab, catalog: dict) -> None:
    """Order B: the staged part is dropped, and the late chunk becomes a 20 ms tail after the clear."""
    outcome = race(lab, catalog, order="interrupt_first")
    drop = outcome.view().of("buffer.drop")[0]
    assert drop.payload["bytes"] == 10_560
    assert timeline(outcome)[:2] == [("interrupt", 220, 240), ("sendaudio", 240, 260)]
    assert outcome.view().audio_messages()[0].samples == 960
    assert played(outcome, "X") == [(260, 280)]
    failed = [v for v in outcome.verdicts if v["rule"] == "R3-restart" and v["status"] == "FAIL"]
    assert [(v["clause"], v["category"]) for v in failed] == [("requeued-after-clear", "script")]


def test_race_without_the_last_chunk_is_silent(lab: Lab, catalog: dict) -> None:
    """Third control: take the late chunk away and nothing of X is ever sent."""
    outcome = race(lab, catalog, order="interrupt_first", final=0)
    assert timeline(outcome)[0] == ("interrupt", 220, 240)
    assert not [m for m in outcome.view().audio_messages() if any(s.item == "X" for s in m.spans)]
    assert not [v for v in outcome.verdicts if v["status"] == "FAIL" and v["rule"].startswith("R3")]


def test_race_with_pacing_holds_the_clear(lab: Lab, catalog: dict) -> None:
    """Fourth case: the pump sleeps 50 ms after sending, so the clear waits and X is heard meanwhile."""
    outcome = race(lab, catalog, order="audio_first", pace_ms=50)
    assert timeline(outcome)[:2] == [("sendaudio", 220, 240), ("interrupt", 270, 290)]
    assert played(outcome, "X") == [(240, 290)]
    clear = next(v for v in outcome.verdicts if v["rule"] == "R3-clear")
    assert (clear["status"], clear["measured"]) == ("PASS", 50_000)


def test_race_with_audio_already_playing(lab: Lab, catalog: dict) -> None:
    """The pre-roll makes yielding observable: audible at the onset, silent 60 ms later."""
    outcome = race(lab, catalog, order="audio_first", preroll=1)
    assert played(outcome, "X") == [(15, 240)]
    onset = outcome.view().of("speech.begin")[0].t_us
    assert onset == origin(outcome) + 180_000
    verdict = next(v for v in outcome.verdicts if v["rule"] == "R3-yield")
    assert (verdict["status"], verdict["measured"]) == ("PASS", 60_000)


@pytest.mark.parametrize("first_us", [0, 10_000, 60_000])
def test_late_chunks_arrive_when_scripted(lab: Lab, catalog: dict, first_us: int) -> None:
    """The provider's closing marker is sent later, so it may not hold back audio sent before it."""
    outcome = lab.run(compile_case(plain_genome("S03", {"late_first_us": first_us, "late_count": 2}), catalog))
    view = outcome.view()
    noticed = view.of("model.recognize")[0].t_us
    late = [e.t_us - noticed for e in view.of("model.emit") if e.payload.get("late")]
    done = next(e.t_us for e in view.of("model.emit") if e.payload["type"] == "audio_done" and e.item == "X")
    assert late == [first_us, first_us + 20_000]
    assert done - noticed == first_us + 40_000


@pytest.mark.parametrize("order", ["control_first", "audio_first"])
def test_handshake_in_both_orders(lab: Lab, catalog: dict, order: str) -> None:
    healthy = compile_case(plain_genome("S23", {"open_order": order}), catalog)
    healthy["graph"] = [n for n in healthy["graph"] if n["key"] != "start_fault"]
    outcome = lab.run(healthy)
    assert outcome.valid
    bound = [(e.channel, e.payload["result"]) for e in outcome.view().of("socket.bind")][:2]
    first = "control" if order == "control_first" else "audio"
    assert bound[0] == (first, "bound") and {r for _, r in bound} == {"bound"}
