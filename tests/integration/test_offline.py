"""V0: the code under test is the pinned code, it runs offline, and nothing gets out."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from agentsim.config import ConfigError, Paths
from agentsim.doctor import report, verify_checkout
from agentsim.evidence.replay import Lab
from agentsim.worker import WorkerClient, WorkerFailure
from agentsim.world.compiler import compile_case, plain_genome


def test_checkout_matches_every_pinned_digest(paths: Paths, lab: Lab) -> None:
    lock = paths.lock()
    assert verify_checkout(paths.upstream, lock) == []
    assert len(lock["files"]) == 29
    status = subprocess.run(
        ["git", "-C", str(paths.upstream), "status", "--porcelain"], capture_output=True, text=True, check=False
    )
    if status.returncode == 0:
        assert status.stdout.strip() == "", "the upstream tree must stay untouched"
        head = subprocess.run(
            ["git", "-C", str(paths.upstream), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        )
        assert head.stdout.strip() == lock["commit"]


def test_isolation_is_proved_before_any_case_runs(lab: Lab) -> None:
    hello = lab.worker.hello
    assert hello["isolation"] == {"connect": True, "dns": True, "subprocess": True, "thread": True}
    assert hello["hash_seed"] == "0"
    assert hello["backend"]["resampler"] == "numpy.interp", "SciPy would silently change the audio path"


def test_real_functions_are_under_test(lab: Lab) -> None:
    identity = lab.worker.hello["identity"]
    assert {"pump", "buffer", "flush", "ensure", "close", "control_loop", "audio_loop", "resample", "sdk_iter"} <= set(
        identity
    )
    assert len(set(identity.values())) == len(identity)


def test_a_routine_case_attempts_nothing_outside(lab: Lab, catalog: dict) -> None:
    for scenario in ("S01", "S15", "S21", "S23"):
        outcome = lab.run(compile_case(plain_genome(scenario), catalog))
        assert outcome.valid, outcome.invalid
        assert outcome.result["isolation_attempts"] == []


def test_a_changed_upstream_file_is_refused(paths: Paths, lab: Lab, tmp_path: Path) -> None:
    copy = tmp_path / "upstream"
    for name in paths.lock()["files"]:
        target = copy / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((paths.upstream / name).read_bytes())
    with WorkerClient(paths.target_python, copy, paths.lock_file) as worker:
        assert worker.hello["ready"]
    pipeline = copy / "app" / "realtime" / "pipeline.py"
    pipeline.write_text(pipeline.read_text() + "\n# drift\n")
    with pytest.raises(WorkerFailure, match="differ from the pin"):
        WorkerClient(paths.target_python, copy, paths.lock_file)


def test_a_dotenv_file_beside_upstream_is_ignored(paths: Paths, lab: Lab, tmp_path: Path) -> None:
    """A stray .env must not reach the target, or a credential could, too."""
    copy = tmp_path / "upstream"
    for name in paths.lock()["files"]:
        target = copy / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((paths.upstream / name).read_bytes())
    (copy / ".env").write_text("AGENT_SPEAKER_KEYWORDS=meera\nMEETSTREAM_OUT_AUDIO_CHUNK_MS=40\n")
    (tmp_path / ".env").write_text("AGENT_SPEAKER_KEYWORDS=meera\n")
    case = compile_case(plain_genome("S01"), paths.catalog())
    with WorkerClient(paths.target_python, copy, paths.lock_file) as worker:
        assert worker.run(case)["digest"] == lab.run(case).digest


def test_a_trace_cannot_name_code(paths: Paths) -> None:
    for lane in ("mutant:../../evil", "mutant:M1", "evil.py", "mutant:"):
        with pytest.raises(ConfigError):
            paths.transform(lane)


def test_an_unknown_fault_is_refused(lab: Lab, catalog: dict) -> None:
    case = compile_case(plain_genome("S01"), catalog)
    case["graph"].append(
        {"key": "evil", "kind": "fault.exec", "parents": [], "stream": None, "epoch": None, "earliest_us": 0,
         "latest_us": None, "payload": {"code": "import os"}, "unit": "x", "required": False}
    )  # fmt: skip
    outcome = lab.run(case)
    assert not outcome.valid and "unsupported fault" in outcome.invalid["text"]


def test_doctor_report_is_redacted(paths: Paths, lab: Lab) -> None:
    from agentsim.evidence.redact import findings

    text = json.dumps(report(paths))
    assert findings(text) == []
    assert '"ready": true' in text


def test_upstreams_own_tests_pass_unchanged(paths: Paths, lab: Lab, tmp_path: Path) -> None:
    """The auth suite that ships with the bridge, in the bridge's own environment.

    That environment has no pytest, so it borrows ours: links to pure Python packages, put
    last on the path, where they cannot replace anything the bridge uses.
    """
    lent = tmp_path / "lent"
    lent.mkdir()
    for name in ("pytest", "_pytest", "py", "pluggy", "iniconfig", "packaging", "pygments"):
        spec = importlib.util.find_spec(name)
        assert spec is not None and spec.origin is not None
        source = Path(spec.origin).parent if spec.submodule_search_locations else Path(spec.origin)
        (lent / source.name).symlink_to(source)
    start = "import sys; sys.path.append(sys.argv[1]); import pytest; sys.exit(pytest.main(sys.argv[2:]))"
    done = subprocess.run(
        [str(paths.target_python), "-B", "-c", start, str(lent), "-q", "-p", "no:cacheprovider"],
        cwd=paths.upstream,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout[-800:] + done.stderr[-800:]
    assert "14 passed" in done.stdout
