"""Profile T: the SDK's own estimate of what was heard, against modelled playback."""

from __future__ import annotations

import pytest

from agentsim.evidence.replay import Lab
from agentsim.world.compiler import compile_case, plain_genome


def history(lab: Lab, catalog: dict, **params: int) -> dict:
    outcome = lab.run(compile_case(plain_genome("S22", params), catalog))
    assert outcome.valid, outcome.invalid
    found = [v for v in outcome.verdicts if v["rule"] == "R3-history"]
    return found[0] if found else {}


@pytest.mark.parametrize(("speedup", "over_ms"), [(1, 220), (4, 55)])
def test_the_estimate_ignores_batching_and_delivery(lab: Lab, catalog: dict, speedup: int, over_ms: int) -> None:
    """Time to fill the first block, plus delivery, minus delivery of the clear."""
    verdict = history(lab, catalog, speedup=speedup, interrupt_us=600_000)
    fill_ms = 11 * 20 / speedup
    assert verdict["status"] == "FAIL"
    assert verdict["measured"] == over_ms * 1000 == fill_ms * 1000 + 20_000 - 20_000


def test_zero_elapsed_sends_no_request(lab: Lab, catalog: dict) -> None:
    assert history(lab, catalog, interrupt_us=0) == {}


def test_profile_b_never_claims_to_know(lab: Lab, catalog: dict) -> None:
    outcome = lab.run(compile_case(plain_genome("S01"), catalog))
    assert {v["status"] for v in outcome.verdicts if v["rule"] == "R3-history"} == {"UNKNOWN"}


def test_the_sdk_clock_is_restored(lab: Lab, catalog: dict) -> None:
    case = compile_case(plain_genome("S01"), catalog)
    before = lab.run(case).digest
    history(lab, catalog, interrupt_us=600_000)
    assert lab.run(case).digest == before
