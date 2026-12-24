"""The command line: exit codes, separate output streams, sealed evidence and resumable campaigns."""

from __future__ import annotations

import dataclasses
import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agentsim import cli
from agentsim.config import Paths
from agentsim.evidence.replay import Lab, load_bundle
from agentsim.evidence.signatures import Registry
from agentsim.wire import digest, digest_bytes, trace_digest

ROOT = Path(__file__).resolve().parents[1]


def run(capsys: pytest.CaptureFixture[str], *argv: object) -> tuple[int, str, str]:
    code = cli.main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lab: Lab) -> None:
    """Commands write below the working directory, so give each test its own."""
    monkeypatch.chdir(tmp_path)


def test_help_lists_every_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.main(["--help"])
    assert stop.value.code == 0
    text = capsys.readouterr().out
    for name in ("doctor", "setup", "demo", "run", "search", "replay", "rescore", "compare", "shrink", "regress",
                 "bench", "analyze", "export-demo"):  # fmt: skip
        assert name in text


def test_only_the_analysis_needs_numpy_and_scipy(tmp_path: Path) -> None:
    """The wheel installs without them, so everything that runs or replays a case has to work."""
    for name in ("numpy", "scipy"):
        (tmp_path / f"{name}.py").write_text(f"raise ModuleNotFoundError('No module named {name}', name='{name}')\n")

    def agentsim(*args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ | {"PYTHONPATH": str(tmp_path)}
        return subprocess.run(
            [sys.executable, "-m", "agentsim", *args], cwd=ROOT, env=env, capture_output=True, text=True
        )

    assert agentsim("--help").returncode == cli.OK
    assert agentsim("replay", "examples/negative", "--strict").returncode == cli.OK
    refused = agentsim("analyze", "experiments/results/pacing")
    assert refused.returncode == cli.MISSING and "needs numpy" in refused.stderr and "Traceback" not in refused.stderr


def test_the_printed_command_fits_the_installation(monkeypatch: pytest.MonkeyPatch, paths: Paths) -> None:
    assert cli.bundle_command(Path("runs/x")) == "uv run --no-sync agentsim replay runs/x --strict"
    monkeypatch.setattr(cli.Paths, "discover", lambda: dataclasses.replace(paths, checkout=False))
    assert cli.bundle_command(Path("my runs/x")) == "agentsim replay 'my runs/x' --strict"


def test_doctor(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "doctor", "--json")
    report = json.loads(out)
    assert code == cli.OK and report["ready"] and report["isolation"]["connect"]
    code, out, _ = run(capsys, "doctor")
    assert code == cli.OK and "Ready." in out


def test_missing_target_is_code_three(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSIM_CACHE", str(tmp_path / "empty"))
    code, out, err = run(capsys, "run", "--scenario", "C04")
    assert (code, out) == (cli.MISSING, "")
    assert "agentsim setup" in err
    assert run(capsys, "doctor")[0] == cli.MISSING


def test_setup_checks_without_fetching(capsys: pytest.CaptureFixture[str], paths: Paths, tmp_path: Path) -> None:
    assert run(capsys, "setup")[0] == cli.OK, "no option means: verify what is there"
    fake = tmp_path / "fake"
    fake.mkdir()
    code, _, err = run(capsys, "setup", "--upstream", fake)
    assert code == cli.BAD_INPUT and "not the pinned revision" in err


def test_run_prints_verdicts_and_seals_once(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, err = run(capsys, "run", "--scenario", "S04", "--seed", 42, "--out", "runs/check", "--json")
    document = json.loads(out)
    assert code == cli.OK and document["valid"] and document["bundle"] == "runs/check" and err == ""
    assert load_bundle(tmp_path / "runs/check").manifest["trace_digest"] == document["trace_digest"]
    code, out, _ = run(capsys, "run", "--scenario", "S04", "--seed", 42, "--out", "runs/check")
    assert code == cli.OK and "already recorded, identical" in out
    code, _, err = run(capsys, "run", "--scenario", "S04", "--seed", 43, "--out", "runs/check")
    assert code == cli.BAD_INPUT and "never overwritten" in err


def test_run_options(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(
        capsys, "run", "--scenario", "S01", "--platform", "zoom", "--chunk-ms", 80, "--set", "cut_us=0", "--json"
    )
    assert code == cli.OK
    failed = {v["rule"] for v in json.loads(out)["verdicts"] if v["status"] == "FAIL"}
    assert "L3-recover" in failed, "the documented hold on Zoom"
    for bad in (["--scenario", "S99"], ["--scenario", "S01", "--set", "nope=1"], ["--scenario", "S01", "--set", "x"],
                ["--scenario", "C01", "--feature", "pacing"], ["--scenario", "S01", "--fault", "M99"]):  # fmt: skip
        assert run(capsys, "run", *bad)[0] == cli.BAD_INPUT, bad


def test_a_labelled_fault_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "run", "--scenario", "S01", "--fault", "M01", "--out", "runs/m01")
    assert code == cli.OK and "mutant:M01" in out and "R3-clear" in out
    text = Path("runs/m01/explain.md").read_text(encoding="utf-8")
    assert "Synthetic fault M01" in text and "not behaviour of the upstream bridge" in text
    code, out, _ = run(capsys, "replay", "runs/m01", "--strict")
    assert code == cli.OK and "synthetic fault M01" in out


def test_an_unreviewed_violation_is_code_one(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "registry_of", lambda paths: Registry({"families": []}))
    code, out, _ = run(capsys, "run", "--scenario", "S13")
    assert code == cli.VIOLATION and "not reviewed: R3-stage" in out


def test_an_invalid_run_is_code_five(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    (tmp_path / "tight.toml").write_text("[settings.limits]\nrecords = 25\n")
    code, out, _ = run(capsys, "run", "--scenario", "S01", "--config", "tight.toml", "--out", "runs/x")
    assert code == cli.INVALID and "TraceFull" in out
    assert not Path("runs/x").exists(), "an invalid run is never sealed"
    (tmp_path / "typo.toml").write_text("[settings]\nchunk = 25\n")
    assert run(capsys, "run", "--scenario", "S01", "--config", "typo.toml")[0] == cli.BAD_INPUT


def test_demo_runs_the_matched_pair(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "demo", "--json")
    first, second = json.loads(out)["pair"]
    assert code == cli.OK and (first["duty"], second["duty"]) == ("yield", "hold")
    assert first["moments"]["old_reply_silent"] == 100.0
    assert first["moments"]["old_reply_audible_from"] < 0
    assert second["moments"]["old_reply_audible_from"] is None
    for entry in (first, second):
        assert load_bundle(Path(entry["bundle"])).manifest["lane"] == "upstream"
    code, out, _ = run(capsys, "demo")
    assert code == cli.OK and "already recorded, identical" in out and "agentsim replay" in out


# -- replaying ----------------------------------------------------------------------------------


@pytest.fixture
def bundle(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Path:
    assert run(capsys, "run", "--scenario", "S23", "--out", "runs/case")[0] == cli.OK
    return tmp_path / "runs/case"


def rewrite(bundle: Path, change: Any) -> None:
    """Alter the recorded events and make every checksum consistent again."""
    rows = load_bundle(bundle).rows
    documents = [json.loads(x) for x in (bundle / "events.jsonl").read_text().splitlines()]
    change(documents)
    manifest = json.loads((bundle / "manifest.json").read_text())
    (bundle / "events.jsonl").write_text("".join(json.dumps(d, sort_keys=True) + "\n" for d in documents))
    for row, document in zip(rows, documents):
        row[1] = document["t_us"]
    manifest["trace_digest"] = trace_digest(rows)
    manifest["files"]["events.jsonl"] = digest_bytes((bundle / "events.jsonl").read_bytes())
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    names = sorted(p.name for p in bundle.iterdir() if p.name != "SHA256SUMS")
    (bundle / "SHA256SUMS").write_text("".join(f"{digest_bytes((bundle / n).read_bytes())}  {n}\n" for n in names))


def test_replay_and_rescore(capsys: pytest.CaptureFixture[str], bundle: Path) -> None:
    code, out, _ = run(capsys, "replay", bundle, "--strict", "--json")
    result = json.loads(out)
    assert code == cli.OK and result["environment"] == "recorded"
    assert any("session-start-failed" in s for s in result["failures"])
    code, out, _ = run(capsys, "rescore", bundle.parent)
    assert code == cli.OK and "Nothing was executed" in out, "a folder with one bundle is enough"


def test_a_recording_of_something_else_is_code_four(capsys: pytest.CaptureFixture[str], bundle: Path) -> None:
    rewrite(bundle, lambda events: events[-1].__setitem__("t_us", events[-1]["t_us"] + 1))
    code, out, err = run(capsys, "replay", bundle, "--strict")
    assert (code, out) == (cli.MISMATCH, "")
    assert "replay mismatch: record" in err and "after" in err, "the first divergence is named with its context"


def test_a_damaged_bundle_is_code_two(capsys: pytest.CaptureFixture[str], bundle: Path) -> None:
    with (bundle / "events.jsonl").open("a") as f:
        f.write("{}\n")
    code, _, err = run(capsys, "replay", bundle)
    assert code == cli.BAD_INPUT and "checksum" in err
    assert run(capsys, "replay", "nowhere")[0] == cli.BAD_INPUT


def test_strict_replay_refuses_another_environment(capsys: pytest.CaptureFixture[str], bundle: Path) -> None:
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["fingerprint"]["numpy"] = "1.0.0"
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    names = sorted(p.name for p in bundle.iterdir() if p.name != "SHA256SUMS")
    (bundle / "SHA256SUMS").write_text("".join(f"{digest_bytes((bundle / n).read_bytes())}  {n}\n" for n in names))
    code, _, err = run(capsys, "replay", bundle, "--strict")
    assert code == cli.MISSING and "numpy was 1.0.0" in err
    code, out, _ = run(capsys, "replay", bundle)
    assert code == cli.OK and "different: numpy" in out


def test_compare_with_another_checkout(
    capsys: pytest.CaptureFixture[str], bundle: Path, paths: Paths, tmp_path: Path
) -> None:
    code, out, _ = run(capsys, "compare", bundle, "--upstream", paths.upstream, "--json")
    same = json.loads(out)
    assert code == cli.OK and same["identical_trace"] and same["scope"]["changed_files"] == 0
    # A stand-in for a later revision: release the socket when the session cannot start.
    other = tmp_path / "later"
    shutil.copytree(paths.upstream / "app", other / "app", ignore=shutil.ignore_patterns("__pycache__"))
    pipeline = other / "app/realtime/pipeline.py"
    pipeline.write_text(
        pipeline.read_text()
        + "\n_bind = RealtimeMeetingBridge.bind_control\n"
        + "async def _guarded(self, b, ws):\n    try:\n        return await _bind(self, b, ws)\n"
        + "    except Exception:\n        self.control_ws.pop(b, None)\n        raise\n"
        + "RealtimeMeetingBridge.bind_control = _guarded\n"
    )
    code, out, _ = run(capsys, "compare", bundle, "--upstream", other, "--json")
    later = json.loads(out)
    assert code == cli.OK and not later["identical_trace"] and later["scope"]["changed_files"] > 0
    assert any("session-start-failed" in s for s in later["no_longer_failing"])
    # The session now starts, so it also ends, and leaves its pump behind like every other one.
    assert [s.split("@")[0] for s in later["newly_failing"]] == ["L1-task"] and later["unreviewed"] == []


def test_shrink_keeps_the_failure(capsys: pytest.CaptureFixture[str], bundle: Path) -> None:
    code, out, err = run(
        capsys, "shrink", bundle, "--signature", "session-start-failed", "--out", "runs/small", "--json"
    )
    report = json.loads(out)
    assert code == cli.OK and "Reducing" in err
    assert report["one_minimal"] and report["minimal_events"] < report["original_events"]
    assert load_bundle(Path("runs/small/original")).case["case_id"] == load_bundle(bundle).case["case_id"]
    assert run(capsys, "replay", "runs/small/minimal", "--strict")[0] == cli.OK
    assert run(capsys, "shrink", bundle, "--signature", "no such thing", "--out", "runs/y")[0] == cli.BAD_INPUT


# -- campaigns ---------------------------------------------------------------------------------------

TINY = """
schema_version = 1
[campaign]
id = "tiny"
kind = "{kind}"
arms = ["random", "adaptive"]
blocks = 2
seed = 5
cpu_ms_per_cell = {budget}
[campaign.strata]
A = ["S01", "S02", "S04", "S08", "S11"]
C = ["S14", "S18", "S21", "S23"]
"""


@pytest.fixture
def tiny(tmp_path: Path) -> Path:
    path = tmp_path / "tiny.toml"
    path.write_text(TINY.format(kind="upstream", budget=250))
    return path


def test_bench_resumes_whole_blocks_only(capsys: pytest.CaptureFixture[str], tiny: Path, tmp_path: Path) -> None:
    code, out, err = run(capsys, "bench", "--config", tiny, "--json")
    assert code == cli.OK and json.loads(out)["finished"] == 2
    assert err.count("block") == 4, "one progress line per arm and block, on standard error"
    blocks = sorted((tmp_path / "runs/tiny/blocks").iterdir())
    kept = blocks[0].read_bytes()
    blocks[1].unlink()
    code, _, err = run(capsys, "bench", "--config", tiny)
    assert code == cli.OK and "block 0" not in err and "block 1" in err
    assert blocks[0].read_bytes() == kept
    tiny.write_text(TINY.format(kind="upstream", budget=251))
    code, _, err = run(capsys, "bench", "--config", tiny)
    assert code == cli.BAD_INPUT and "different plan" in err


def test_same_start_and_equal_budgets(capsys: pytest.CaptureFixture[str], tiny: Path, tmp_path: Path) -> None:
    run(capsys, "bench", "--config", tiny)
    rows = [
        json.loads(line)
        for path in sorted((tmp_path / "runs/tiny/blocks").iterdir())
        for line in gzip.decompress(path.read_bytes()).splitlines()
    ]
    cells = {(r["block"], r["policy"], r["stratum"]): r for r in rows if "stratum" in r}
    assert len(cells) == 8
    for (block, arm, stratum), row in cells.items():
        other = cells[(block, "adaptive" if arm == "random" else "random", stratum)]
        warm = 8 * min(len(row["templates"]), row["valid"], other["valid"])
        assert row["traces"][:warm] == other["traces"][:warm], "identical first cases for every arm"
        assert row["budget_ns"] == 250_000_000
        assert row["spent_ns"] <= row["budget_ns"] < row["spent_ns"] + row["overrun_ns"]
        # A case counts if it was run and scored within the budget. What the policy learns from the
        # last one belongs to that case's cost and may end a moment later.
        costs = [1000 * c for c in row["runs"]["cost_us"]]
        assert sum(costs[:-1]) < row["budget_ns"] and sum(costs) <= row["spent_ns"] + row["overrun_ns"]
        assert all(w["cpu_ns"] <= row["budget_ns"] for w in row["first"].values())


def test_analyze_rebuilds_and_sealed_results_are_checked(
    capsys: pytest.CaptureFixture[str], tiny: Path, paths: Paths, tmp_path: Path
) -> None:
    from agentsim.search.report import seal

    run(capsys, "bench", "--config", tiny)
    index = paths.root / "cases/index.json"
    code, out, _ = run(capsys, "analyze", "runs/tiny", "--index", index)
    assert code == cli.OK and "Families found within" in out and "pump-outlives-session" in out
    sealed = tmp_path / "sealed"
    seal(tmp_path / "runs/tiny", sealed, index)
    assert run(capsys, "analyze", sealed, "--index", index)[0] == cli.OK
    summary = json.loads((sealed / "summary.json").read_text())
    summary["tables"]["counts"]["end"]["adaptive"][0] += 1
    (sealed / "summary.json").write_text(json.dumps(summary))
    code, _, err = run(capsys, "analyze", sealed, "--index", index)
    assert code == cli.BAD_INPUT and "does not follow from the shipped rows" in err


def test_search_keeps_a_bundle_per_failure(capsys: pytest.CaptureFixture[str], tiny: Path) -> None:
    code, out, _ = run(capsys, "search", "--policy", "swarm", "--config", tiny, "--out", "runs/s", "--json")
    kept = json.loads(out)["candidates"]
    found = sorted(Path("runs/s/candidates").iterdir())
    assert code == cli.OK and kept == len(found) > 3
    assert run(capsys, "replay", found[0], "--strict")[0] == cli.OK


def test_fault_campaign_stops_at_the_first_confirmed_kill(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, paths: Paths
) -> None:
    text = TINY.format(kind="faults", budget=1500).replace('"tiny"', '"faulty"').replace("blocks = 2", "blocks = 1")
    text = text.replace("[campaign.strata]", 'faults = ["M01", "M06"]\n[campaign.strata]')
    (tmp_path / "faulty.toml").write_text(text)
    assert run(capsys, "bench", "--config", "faulty.toml")[0] == cli.OK
    code, out, _ = run(capsys, "analyze", "runs/faulty", "--index", paths.root / "cases/index.json", "--json")
    tables = json.loads(out)["tables"]
    assert code == cli.OK and set(tables["faults"]) == {"M01", "M06"}
    assert tables["faults"]["M01"]["random"]["by_end"] == 1


def test_an_invalid_case_is_charged_and_the_campaign_goes_on(
    capsys: pytest.CaptureFixture[str], tiny: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every fifth case is made to overflow its record limit."""
    from agentsim.search import campaign

    original, seen = campaign.compile_case, {"n": 0}

    def sometimes(genome: Any, catalog: Any) -> Any:
        case = original(genome, catalog)
        seen["n"] += 1
        if seen["n"] % 5 == 0:
            case["settings"]["limits"]["records"] = 30
        return case

    monkeypatch.setattr(campaign, "compile_case", sometimes)
    tiny.write_text(TINY.format(kind="upstream", budget=3000).replace("blocks = 2", "blocks = 1"))
    assert run(capsys, "bench", "--config", tiny)[0] == cli.OK
    rows = [
        json.loads(x) for x in gzip.decompress((tmp_path / "runs/tiny/blocks/0000.jsonl.gz").read_bytes()).splitlines()
    ]
    cells = [r for r in rows if "stratum" in r]
    assert sum(len(c["invalid"]) for c in cells) > 0
    assert all(i["reason"] == "TraceFull" for c in cells for i in c["invalid"])
    assert all(c["attempts"] == c["valid"] + len(c["invalid"]) == len(c["runs"]["cost_us"]) for c in cells)


def test_digests_do_not_depend_on_dictionary_order() -> None:
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
