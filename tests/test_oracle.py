"""V7: every monitor against histories scored by hand."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agentsim.contracts import VerdictRecord
from agentsim.evidence.ledger import LedgerError, View
from agentsim.evidence.oracles import RULES, failures, judge
from tests.support.reference import Script, case

GOLDENS: dict[str, Any] = json.loads((Path(__file__).parent / "support" / "goldens.json").read_text())
Rows = list[list[Any]]
SCRIPTS: dict[str, Callable[[], tuple[Rows, dict[str, Any]]]] = {}


def golden(
    name: str,
) -> Callable[[Callable[[], tuple[Rows, dict[str, Any]]]], Callable[[], tuple[Rows, dict[str, Any]]]]:
    def register(fn: Callable[[], tuple[Rows, dict[str, Any]]]) -> Callable[[], tuple[Rows, dict[str, Any]]]:
        SCRIPTS[name] = fn
        return fn

    return register


def interruption(clear_after_us: int | None, *, control: bool = True) -> Script:
    """One 100 ms chunk staged, then an interruption at 200 ms."""
    s = Script().call().at(100)
    s.chunk("X", 2400)
    s.at(200)
    q = s.noticed("u1", "X")
    if clear_after_us is not None:
        s.t += clear_after_us
        h = s.consume("audio_interrupted", "X", q, control=control)
        s.discard(h)
        if control:
            s.command(h, "interrupt")
    return s


@golden("clear in time")
def _() -> tuple[Rows, dict[str, Any]]:
    return interruption(30_000).at(400).end(), case()


@golden("clear exactly on the deadline")
def _() -> tuple[Rows, dict[str, Any]]:
    return interruption(100_000).at(400).end(), case()


@golden("clear one microsecond late")
def _() -> tuple[Rows, dict[str, Any]]:
    return interruption(100_001).at(400).end(), case()


@golden("clear held by a scripted send delay")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(100)
    s.chunk("X", 5760)
    h = s.consume("audio", "X", 0)
    s.buffers[s.buf] = 11520
    helper = s.add("helper.call", {"command": "sendaudio"}, parents=[h], channel="control", epoch=1, task="pump-1")
    s.add("buffer.remove", {"buf": 1, "bytes": 11520, "before": 11520, "after": 0}, parents=[h], task="pump-1")
    s.msg += 1
    attempt = s.add(
        "send.attempt",
        {"msg": 1, "command": "sendaudio", "samples": 11520, "sample_rate": 48000, "content": [["X", 11520, 0]]},
        parents=[helper], channel="control", epoch=1, task="pump-1",
    )  # fmt: skip
    s.add("send.block", {"msg": 1, "delay_us": 200_000, "fault": "slow"}, parents=[attempt], origin="peer")
    s.at(150)
    q = s.noticed("u1", "X")
    s.at(300)
    s.add("send.return", {"msg": 1}, parents=[attempt], origin="peer")
    h = s.consume("audio_interrupted", "X", q)
    s.command(h, "interrupt")
    return s.at(400).end(), case()


@golden("no clear at all")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(100)
    s.chunk("X", 2400)
    s.at(200)
    h = s.consume("audio_interrupted", "X", s.noticed("u1", "X"))
    s.discard(h)
    return s.at(400).end(), case()


@golden("interruption never handled")
def _() -> tuple[Rows, dict[str, Any]]:
    return interruption(None).at(400).end(), case()


@golden("session closed first")
def _() -> tuple[Rows, dict[str, Any]]:
    s = interruption(None)
    s.add("session.exit_begin", origin="sdk")
    s.add("session.exit", origin="sdk")
    return s.at(400).end(), case()


@golden("no control connection")
def _() -> tuple[Rows, dict[str, Any]]:
    return interruption(1000, control=False).at(400).end(), case()


@golden("clear still blocked at the end")
def _() -> tuple[Rows, dict[str, Any]]:
    s = interruption(1000)
    assert s.rows[-1][3] == "send.return"
    s.rows.pop()
    return s.at(400).end("bound"), case()


@golden("staged tail discarded")
def _() -> tuple[Rows, dict[str, Any]]:
    s = interruption(1000)
    s.at(500)
    h = 0
    for k in range(3):
        h = s.chunk("Y", 1920, start=1920 * k)
    s.send(h, [("Y", 11520)])
    return s.at(900).end(), case()


@golden("staged tail leaks into the next reply")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(100)
    s.chunk("X", 2400)
    s.at(200)
    h = s.consume("audio_interrupted", "X", s.noticed("u1", "X"))
    s.command(h, "interrupt")
    s.at(500)
    h = s.chunk("Y", 3360)
    s.send(h, [("X", 4800), ("Y", 6720)])
    return s.at(900).end(), case()


@golden("staged tail survives a disconnect")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(100)
    s.chunk("X", 2400)
    s.at(200)
    s.consume("audio_interrupted", "X", s.noticed("u1", "X"), control=False)
    s.at(500)
    h = s.chunk("Y", 3360)
    s.send(h, [("X", 4800), ("Y", 6720)])
    return s.at(900).end(), case()


@golden("nothing staged")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(100)
    h = s.chunk("X", 5760)
    s.send(h, [("X", 11520)])
    s.at(200)
    h = s.consume("audio_interrupted", "X", s.noticed("u1", "X"))
    s.command(h, "interrupt")
    return s.at(400).end(), case()


@golden("tail flushed at the normal end")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(100)
    s.chunk("X", 2400)
    q = s.add("sdk.enqueue", {"type": "audio_end"}, item="X", origin="sdk")
    h = s.consume("audio_end", "X", q)
    s.send(h, [("X", 4800)], how="flush")
    return s.at(400).end(), case()


def playing(cut_ms: float | None, onset_ms: float = 200, *, utt: str = "u1", intent: str = "interrupt") -> Script:
    """A 480 ms block that starts playing at 100 ms and is cleared at ``cut_ms``."""
    s = Script().call().at(80)
    h = s.chunk("X", 11520)
    m = s.send(h, [("X", 23040)])
    s.at(100)
    s.deliver(m)
    s.queued(m, 23040, 100)
    s.at(onset_ms)
    s.speak(utt, intent)
    s.heard(utt)
    if cut_ms is None:
        s.at(580)
        s.played(m, 100, 23040, 23040)
        return s
    s.at(cut_ms - 1)
    h = s.consume("audio_interrupted", "X", s.noticed(utt, "X"))
    c = s.command(h, "interrupt")
    s.at(cut_ms)
    s.deliver(c, "interrupt")
    s.cleared(c)
    # A sample counts as played when it started before the cut: 250 ticks each, from 100 ms.
    s.played(m, 100, -(-(s.t * 12 - 100_000 * 12) // 250), 23040)
    return s


@golden("yields in 90 ms")
def _() -> tuple[Rows, dict[str, Any]]:
    return playing(290).at(900).end(), case()


@golden("yields exactly on the budget")
def _() -> tuple[Rows, dict[str, Any]]:
    return playing(450).at(900).end(), case()


@golden("yields one sample late")
def _() -> tuple[Rows, dict[str, Any]]:
    # One microsecond past the budget lets exactly one more sample start.
    return playing(450.001).at(900).end(), case()


@golden("old audio comes back after the clear")
def _() -> tuple[Rows, dict[str, Any]]:
    s = playing(290)
    stale = next(r[0] for r in s.rows if r[3] == "bridge.consume" and r[15]["type"] == "audio_interrupted")
    s.buffers[s.buf] = 0
    s.at(400)
    s.msg += 1
    helper = s.add("helper.call", {"command": "sendaudio"}, parents=[stale], channel="control", epoch=1, task="pump-1")
    s.add(
        "send.attempt",
        {"msg": s.msg, "command": "sendaudio", "samples": 7200, "sample_rate": 48000, "content": [["X", 7200, 0]]},
        parents=[helper], channel="control", epoch=1, task="pump-1",
    )  # fmt: skip
    s.at(420)
    s.deliver(s.msg)
    s.queued(s.msg, 7200, 420)
    s.at(570)
    s.played(s.msg, 420, 7200, 7200)
    return s.at(900).end(), case()


@golden("late chunk plays after the clear")
def _() -> tuple[Rows, dict[str, Any]]:
    s = playing(290)
    s.at(400)
    h = s.chunk("X", 2400, start=11520, late=True)
    m = s.send(h, [("X", 4800)], how="flush")
    s.at(420)
    s.deliver(m)
    s.queued(m, 4800, 420)
    s.at(520)
    s.played(m, 420, 4800, 4800)
    return s.at(900).end(), case()


@golden("nothing was playing")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(200)
    s.speak("u1")
    s.heard("u1")
    return s.at(500).end(), case()


@golden("a backchannel is not an interruption")
def _() -> tuple[Rows, dict[str, Any]]:
    return playing(None, utt="back", intent="backchannel").at(900).end(), case()


@golden("an echo is not an interruption")
def _() -> tuple[Rows, dict[str, Any]]:
    return playing(None, utt="echo", intent="echo").at(900).end(), case()


@golden("second speaker joins the same interruption")
def _() -> tuple[Rows, dict[str, Any]]:
    s = playing(290)
    index = next(k for k, r in enumerate(s.rows) if r[3] == "speech.begin")
    rows = [list(r) for r in s.at(900).end()]
    joined = list(rows[index])
    joined[15] = {**joined[15], "utt": "u1b", "speaker": "h2"}
    joined[1] += 20_000
    # Insert after the first speaker's records and renumber.
    at = next(k for k, r in enumerate(rows) if r[1] > joined[1])
    rows.insert(at, joined)
    for k, r in enumerate(rows, 1):
        r[11] = [p + 1 if p > at else p for p in r[11]]
        r[0] = k
    return rows, case()


@golden("the run was cut short")
def _() -> tuple[Rows, dict[str, Any]]:
    return playing(290).at(900).end("bound"), case()


@golden("reply starts under speech, bridge not told")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(50)
    s.speak("u1")
    s.at(80)
    h = s.chunk("X", 5760)
    m = s.send(h, [("X", 11520)])
    s.at(100)
    s.deliver(m)
    s.queued(m, 11520, 100)
    s.at(340)
    s.played(m, 100, 11520, 11520)
    s.at(400)
    s.hush("u1")
    return s.at(900).end(), case()


@golden("reply held until the participant finished")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(50)
    s.speak("u1")
    s.at(400)
    s.hush("u1")
    s.at(480)
    h = s.chunk("X", 5760)
    m = s.send(h, [("X", 11520)])
    s.at(500)
    s.deliver(m)
    s.queued(m, 11520, 500)
    s.at(740)
    s.played(m, 500, 11520, 11520)
    return s.at(900).end(), case()


def hung_up(frames: int, *, mode: str = "away", reaches: int | None = None) -> Script:
    """Healthy speech at 100 ms, a hang-up at 200 ms, then more speech from 300 ms."""
    s = Script().call().at(100)
    s.speak("back", "turn")
    s.heard("back")
    s.at(200)
    s.hang_up(mode)
    s.at(300)
    s.speak("u1", "turn")
    for k in range(frames):
        s.at(320 + 20 * k)
        if k == reaches:
            s.replaced()
        s.heard("u1", reaches_model=reaches is not None and k >= reaches)
    return s


@golden("speech reaches a new session after a hang-up")
def _() -> tuple[Rows, dict[str, Any]]:
    return hung_up(5, mode="ok", reaches=1).at(900).end(), case()


@golden("speech is lost after a hang-up")
def _() -> tuple[Rows, dict[str, Any]]:
    return hung_up(5).at(900).end(), case()


@golden("one frame after a hang-up")
def _() -> tuple[Rows, dict[str, Any]]:
    return hung_up(1).at(900).end(), case()


@golden("speech lost, but the run was cut short")
def _() -> tuple[Rows, dict[str, Any]]:
    return hung_up(5).at(900).end("bound"), case()


@golden("nobody hung up")
def _() -> tuple[Rows, dict[str, Any]]:
    s = Script().call().at(300)
    s.speak("u1", "turn")
    for k in range(5):
        s.at(320 + 20 * k)
        s.heard("u1", reaches_model=False)
    return s.at(900).end(), case()


@pytest.mark.parametrize("name", [n for n in GOLDENS if n != "note"])
def test_hand_scored_history(name: str) -> None:
    rows, config = SCRIPTS[name]()
    view = View(rows, config)
    assert view.problems == [], view.problems
    verdicts = judge(view)
    for verdict in verdicts:
        VerdictRecord.model_validate(verdict)
    for rule, want in GOLDENS[name].items():
        found = [v for v in verdicts if v["rule"] == rule]
        if want is None:
            assert found == [], f"{rule} should not apply"
            continue
        status, clause, trigger, category = want
        decided = [v for v in found if v["status"] == status]
        assert decided, f"{rule}: wanted {status}, got {[(v['status'], v['reason']) for v in found]}"
        if status == "FAIL":
            verdict = decided[0]
            assert (verdict["clause"], verdict["signature"].split("|")[2], verdict["category"]) == (
                clause,
                trigger,
                category,
            )
            assert verdict["witness_ids"], "a failure needs a witness"
        else:
            assert not [v for v in found if v["status"] == "FAIL"]


def test_every_golden_has_a_script_and_the_reverse() -> None:
    assert set(SCRIPTS) == set(GOLDENS) - {"note"}


def test_measurements_are_exact() -> None:
    rows, config = SCRIPTS["yields in 90 ms"]()
    verdict = next(v for v in judge(View(rows, config)) if v["rule"] == "R3-yield")
    assert (verdict["measured"], verdict["threshold"]) == (90_000, 250_000)
    rows, config = SCRIPTS["yields one sample late"]()
    verdict = next(v for v in judge(View(rows, config)) if v["rule"] == "R3-yield")
    assert verdict["measured"] == pytest.approx(250_000 + 1_000_000 / 48_000)


def test_the_blueprint_arithmetic_example() -> None:
    """§13.2: reaction 30 ms, yield 90 ms, and a restart at 410-430 ms turns 90 into 280."""
    s = Script().call().at(80)
    h = s.chunk("X", 5760)
    m = s.send(h, [("X", 11520)])
    s.at(100)
    s.deliver(m)
    s.queued(m, 11520, 100)
    s.at(150)
    s.speak("u1")
    s.heard("u1")
    s.at(175)
    q = s.noticed("u1", "X")
    s.at(200)
    h = s.consume("audio_interrupted", "X", q)
    s.at(205)
    c = s.command(h, "interrupt")
    s.at(230)
    s.deliver(c, "interrupt")
    s.cleared(c)
    s.at(240)
    s.played(m, 100, 140 * 48, 11520)
    base = case(commit_us=10_000)
    verdicts = judge(View([list(r) for r in s.at(900).end()], base))
    clear = next(v for v in verdicts if v["rule"] == "R3-clear")
    assert clear["measured"] == 30_000
    assert next(v for v in verdicts if v["rule"] == "R3-yield")["measured"] == 90_000

    del s.rows[-2:]
    s.at(400)
    late = s.chunk("X", 480, start=5760, late=True)
    n = s.send(late, [("X", 960)], how="flush")
    s.at(410)
    s.deliver(n)
    s.queued(n, 960, 410)
    s.at(430)
    s.played(n, 410, 960, 960)
    verdict = next(v for v in judge(View(s.at(900).end(), base)) if v["rule"] == "R3-yield")
    assert (verdict["status"], verdict["measured"]) == ("FAIL", 280_000)


# -- a corrupted trace must never produce a verdict -------------------------------------------


def corrupt(change: Callable[[Rows], None]) -> list[dict[str, Any]]:
    rows, config = SCRIPTS["staged tail discarded"]()
    rows = [list(r) for r in rows]
    for r in rows:
        r[15] = json.loads(json.dumps(r[15]))
    change(rows)
    return judge(View(rows, config))


def first(rows: Rows, kind: str, **payload: Any) -> list[Any]:
    return next(r for r in rows if r[3] == kind and all(r[15].get(k) == v for k, v in payload.items()))


def audio(rows: Rows) -> dict[str, Any]:
    payload: dict[str, Any] = first(rows, "send.attempt", command="sendaudio")[15]
    return payload


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: audio(rows)["content"].__setitem__(0, ["X", 11520, 0]),
        lambda rows: audio(rows).__setitem__("samples", 11518),
        lambda rows: first(rows, "buffer.append")[15].__setitem__("bytes", 2),
        lambda rows: first(rows, "buffer.remove")[15].__setitem__("bytes", 999_998),
    ],
    ids=["wrong reply in the audio", "missing samples", "wrong append size", "removes more than was staged"],
)
def test_contradictions_are_invalid_not_judged(change: Callable[[Rows], None]) -> None:
    verdicts = corrupt(change)
    assert verdicts and all(v["status"] == "INVALID" for v in verdicts)
    assert failures(verdicts) == []


def test_playback_that_disagrees_with_the_rules_is_invalid() -> None:
    rows, config = SCRIPTS["yields in 90 ms"]()
    first(rows, "render.span")[15]["end_ticks"] += 250
    verdicts = judge(View(rows, config))
    assert {v["status"] for v in verdicts} == {"INVALID"}
    assert "differ" in verdicts[0]["reason"]


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: rows[3].__setitem__(0, 9),
        lambda rows: rows[5].__setitem__(1, 10**6),
        lambda rows: rows[4].__setitem__(11, [40]),
    ],
    ids=["ids out of order", "time runs backwards", "parent from the future"],
)
def test_impossible_traces_are_refused(change: Callable[[Rows], None]) -> None:
    rows, config = SCRIPTS["clear in time"]()
    change(rows)
    with pytest.raises(LedgerError):
        View(rows, config)


def test_monitors_cannot_see_labels() -> None:
    """Neither the policy, the scenario's name nor a transform's name reaches a verdict."""
    rows, config = SCRIPTS["old audio comes back after the clear"]()
    plain = judge(View(rows, config))
    labelled = {**config, "scenario": "S99", "stratum": "Z", "genome": {"features": ["x"]}, "lane": "mutant:M04"}
    marked = [list(r) for r in rows]
    extra = ["mutant.active", "world", {"what": "transform"}]
    marked.append(
        [
            len(rows) + 1,
            marked[-1][1],
            1,
            extra[0],
            extra[1],
            "b1",
            None,
            None,
            None,
            None,
            None,
            [],
            None,
            None,
            None,
            extra[2],
        ]
    )
    assert judge(View(marked, labelled)) == plain


def test_rule_table_is_documented() -> None:
    assert all(text and scope for text, scope in RULES.values())
