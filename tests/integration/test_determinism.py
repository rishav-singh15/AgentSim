"""V5 and D1: identical records in fresh processes, and probes that change nothing."""

from __future__ import annotations

import os
from typing import Any

import pytest

from agentsim.config import Paths
from agentsim.evidence.replay import Lab, close_ties
from agentsim.runtime import guards
from agentsim.runtime.randomness import Stream
from agentsim.search.policies import sample_genome
from agentsim.world.compiler import compile_case, plain_genome

SAMPLE = ("S02", "S04", "S07", "S11", "S13", "S14", "S15", "S18", "S21", "S23")
#: 100 cold starts take about three minutes; the default keeps every change quick.
COLD = int(os.environ.get("AGENTSIM_COLD_REPLAYS", "10"))


def mixed_cases(catalog: dict, count: int, seed: int) -> list[dict[str, Any]]:
    draw = Stream(seed, "determinism")
    return [compile_case(sample_genome(catalog[SAMPLE[k % len(SAMPLE)]], draw), catalog) for k in range(count)]


def test_warm_worker_carries_nothing_between_cases(lab: Lab, cold: Lab, catalog: dict) -> None:
    """Running other cases first, in another order, leaves every digest unchanged."""
    cases = mixed_cases(catalog, 40, 11)
    forward = [lab.run(c).digest for c in cases]
    backward = [cold.run(c).digest for c in reversed(cases)][::-1]
    assert forward == backward


def test_an_aborted_run_leaves_nothing_for_the_next_one(lab: Lab, paths: Paths, catalog: dict) -> None:
    """Found by this suite: unread task exceptions used to surface in whichever run came next.

    The worker is used directly because ``Lab`` also replaces the process after an invalid run,
    which would hide a leak.
    """
    probe = [compile_case(plain_genome(s), catalog) for s in ("S01", "S15", "S23")]
    want = [lab.run(c).digest for c in probe]
    with paths.worker() as worker:
        for scenario in ("S01", "S15", "S21"):
            for limit in range(10, 200, 23):
                broken = compile_case(plain_genome(scenario), catalog)
                broken["settings"]["limits"]["records"] = limit
                assert worker.run(broken)["invalid"]["class"] == "TraceFull"
                assert [worker.run(c)["digest"] for c in probe] == want


def test_an_invalid_run_retires_its_process(cold: Lab, catalog: dict) -> None:
    case = compile_case(plain_genome("S01"), catalog)
    case["settings"]["limits"]["records"] = 20
    first = cold.worker.pid
    assert not cold.run(case).valid
    assert cold.worker.pid != first


def test_cold_processes_repeat_every_record(lab: Lab, paths: Paths, catalog: dict) -> None:
    cases = mixed_cases(catalog, 5, 12)
    warm = [lab.run(c) for c in cases]
    seen = 0
    for k in range(COLD):
        with Lab(paths) as fresh:
            order = cases[k % 5 :] + cases[: k % 5]
            got = {c["case_id"]: fresh.run(c) for c in order}
        for want in warm:
            again = got[want.case["case_id"]]
            assert again.rows == want.rows
            assert again.verdicts == want.verdicts and again.choices == want.choices
            seen += 1
    assert seen == 5 * COLD


def test_recorded_choices_reproduce_the_run(lab: Lab, catalog: dict) -> None:
    for case in mixed_cases(catalog, 20, 13):
        first = lab.run(case)
        by_record = lab.run(case, recorded=first.choices)
        by_tape = lab.run(close_ties(case, first))
        assert by_record.digest == first.digest == by_tape.digest


def test_hash_seed_does_not_matter(lab: Lab, paths: Paths, catalog: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = mixed_cases(catalog, 10, 14)
    want = [lab.run(c).digest for c in cases]
    original = guards.clean_environment
    for seed in ("1", "4242"):
        monkeypatch.setattr(
            "agentsim.worker.clean_environment", lambda home, seed=seed: original(home) | {"PYTHONHASHSEED": seed}
        )
        with Lab(paths) as other:
            assert other.worker.hello["hash_seed"] == seed
            assert [other.run(c).digest for c in cases] == want


def test_probes_do_not_change_what_the_bridge_does(lab: Lab, catalog: dict) -> None:
    """Same messages, same audio, same times, same choices with the probes removed."""
    for case in mixed_cases(catalog, 60, 15):
        seen, unseen = lab.run(case), lab.run(case, observe=False)
        assert unseen.valid, unseen.invalid
        assert seen.result["commands"] == unseen.result["commands"]
        assert seen.choices == unseen.choices
        assert seen.result["stats"]["virtual_us"] == unseen.result["stats"]["virtual_us"]
        kinds = {r[3] for r in unseen.rows}
        assert "bridge.consume" not in kinds, "the probes really were off"


def test_shifting_the_whole_call_changes_only_the_clock(lab: Lab, catalog: dict) -> None:
    """V4: no hidden dependence on absolute time."""
    case = compile_case(plain_genome("S07"), catalog)
    shifted = compile_case(plain_genome("S07"), catalog)
    for node in shifted["graph"]:
        if not node["parents"]:
            node["earliest_us"] += 777_000
    a, b = lab.run(case), lab.run(shifted)
    assert [r[1] + 777_000 for r in a.rows] == [r[1] for r in b.rows]
    assert [r[3] for r in a.rows] == [r[3] for r in b.rows]
    assert [v["measured"] for v in a.verdicts] == [v["measured"] for v in b.verdicts]
    assert a.signatures == b.signatures


def test_splitting_a_chunk_does_not_change_the_audio_sent(lab: Lab, catalog: dict) -> None:
    """V4: two chunks at one instant carry the same audio as one."""
    whole = compile_case(plain_genome("C04", {"x_samples": 2400}), catalog)
    split = compile_case(plain_genome("C04", {"x_samples": 2400}), catalog)
    index = next(k for k, n in enumerate(split["graph"]) if n["key"] == "Y.2")
    node = split["graph"][index]
    half = {
        **node,
        "key": "Y.2b",
        "payload": {**node["payload"], "start": node["payload"]["start"] + 240, "samples": 240},
    }
    node["payload"] = {**node["payload"], "samples": 240}
    split["graph"].insert(index + 1, half)
    a, b = lab.run(whole), lab.run(split)
    assert a.valid and b.valid
    assert a.result["commands"] == b.result["commands"]


def test_time_is_virtual_and_bounded(lab: Lab, catalog: dict) -> None:
    case = compile_case(plain_genome("S01"), catalog)
    case["settings"] = {**case["settings"], "limits": {**case["settings"]["limits"], "virtual_us": 300_000}}
    outcome = lab.run(case)
    assert outcome.valid and outcome.termination == "bound"
    assert "PASS" not in {v["status"] for v in outcome.verdicts if v["rule"] == "R3-yield"}
    case["settings"]["limits"]["records"] = 40
    assert lab.run(case).invalid["class"] == "TraceFull"
