"""Set up the pinned target on request, and report what this machine can support.

``setup`` is the only place AgentSim fetches anything, and only when asked to.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from agentsim import __version__
from agentsim.config import ConfigError, MissingEnvironment, Paths, engine_digest, oracle_digest
from agentsim.runtime.guards import network_namespace_prefix
from agentsim.wire import digest, digest_bytes
from agentsim.worker import WorkerFailure


def _run(command: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-4:]
        raise MissingEnvironment(f"{command[0]} failed: " + " / ".join(tail))
    return done.stdout


def verify_checkout(root: Path, lock: dict[str, Any]) -> list[str]:
    """Every tracked upstream file must match its pinned digest. Returns the differences."""
    problems = []
    for name, want in lock["files"].items():
        path = root / name
        if not path.is_file():
            problems.append(f"missing {name}")
        elif digest_bytes(path.read_bytes()) != want:
            problems.append(f"changed {name}")
    return problems


def acquire(paths: Paths, lock: dict[str, Any]) -> Path:
    """Clone the canonical repository at the pinned commit into the ignored cache."""
    destination = paths.cache / "upstream"
    if destination.exists():
        origin = _run(["git", "-C", str(destination), "remote", "get-url", "origin"]).strip()
        if origin.removesuffix(".git") != lock["repository"]:
            raise ConfigError(f"{destination} is a clone of {origin}; move it away first")
        if problems := verify_checkout(destination, lock):
            raise ConfigError(f"{destination} differs from the pin ({problems[0]}); move it away first")
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run(["git", "clone", "--quiet", "--no-checkout", lock["repository"], str(destination)])
    _run(["git", "-C", str(destination), "checkout", "--quiet", "--detach", lock["commit"]])
    return destination


def provision(paths: Paths, upstream: Path, lock: dict[str, Any]) -> None:
    """Install upstream's own lock into an environment outside its tree."""
    uv = shutil.which("uv")
    if uv is None:
        raise MissingEnvironment("uv is needed once, to install the target's locked environment")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI", "MEETSTREAM", "BRIDGE"))}
    env.pop("VIRTUAL_ENV", None)
    env["UV_PROJECT_ENVIRONMENT"] = str((paths.cache / "target-venv").resolve())
    _run(
        [uv, "sync", "--quiet", "--locked", "--no-dev", "--python", lock["environment"]["python"]],
        cwd=upstream,
        env=env,
    )


def setup(paths: Paths, *, fetch: bool, upstream: Path | None) -> dict[str, Any]:
    lock = paths.lock()
    if upstream is not None:
        root = upstream.resolve()
        if problems := verify_checkout(root, lock):
            raise ConfigError(f"{root} is not the pinned revision: {problems[0]} (+{len(problems) - 1} more)")
        paths.cache.mkdir(parents=True, exist_ok=True)
        (paths.cache / "location.json").write_text(json.dumps({"upstream": str(root)}) + "\n")
    elif fetch:
        (paths.cache / "location.json").unlink(missing_ok=True)
        root = acquire(paths, lock)
        if problems := verify_checkout(root, lock):
            raise ConfigError(f"the fetched tree does not match the pin: {problems[0]}")
    else:
        paths.require_target()
        root = paths.upstream
        if problems := verify_checkout(root, lock):
            raise ConfigError(f"{root} no longer matches the pin: {problems[0]}")
        return report(paths)
    provision(paths, root, lock)
    if problems := verify_checkout(root, lock):
        raise ConfigError(f"installing changed the checkout: {problems[0]}")
    return report(paths)


def fingerprint(hello: dict[str, Any], lock: dict[str, Any]) -> dict[str, Any]:
    """The facts two runs must share before their traces may be compared byte for byte."""
    return {
        "bridge_sha": lock["commit"],
        "source_digest": digest(lock["files"]),
        "sdk_digest": digest(lock["sdk"]["files"]),
        "target_lock": lock["files"]["uv.lock"],
        "python": hello["python"],
        "implementation": hello["implementation"],
        "system": hello["system"],
        "machine": hello["machine"],
        "libc": " ".join(hello["libc"]).strip() or "unknown",
        "byteorder": hello["backend"]["byteorder"],
        "numpy": hello["backend"]["numpy"],
        "resampler": hello["backend"]["resampler"],
        "loop": hello["loop"],
        "hash_seed": hello["hash_seed"],
    }


def report(paths: Paths) -> dict[str, Any]:
    """A redacted summary: no absolute paths, no environment values."""
    lock = paths.lock()
    result: dict[str, Any] = {
        "agentsim": __version__,
        "controller_python": sys.version.split()[0],
        "layout": "checkout" if paths.checkout else "installed package",
        "target": {
            "repository": lock["repository"],
            "commit": lock["commit"],
            "sdk": f"{lock['sdk']['package']} {lock['sdk']['tag']}",
        },
        "rights": lock["rights"]["note"],
        "engine_digest": engine_digest()[:16],
        "oracle_digest": oracle_digest()[:16],
        "network_namespace": bool(network_namespace_prefix()),
        "ready": False,
        "problems": [],
    }
    try:
        paths.require_target()
        problems = verify_checkout(paths.upstream, lock)
        if problems:
            raise MissingEnvironment(f"the checkout differs from the pin: {problems[0]}")
        with paths.worker() as worker:
            hello = worker.hello
    except (MissingEnvironment, WorkerFailure) as error:
        result["problems"].append(str(error))
        return result
    result["fingerprint"] = fingerprint(hello, lock)
    result["isolation"] = {**hello["isolation"], "network_namespace": worker.namespace}
    result["code_under_test"] = hello["identity"]
    result["replay"] = {
        "strict": "same fingerprint, compared record by record",
        "elsewhere": "runs and compares, reported as an untested environment",
    }
    result["ready"] = all(hello["isolation"].values())
    return result


def report_text(result: dict[str, Any]) -> str:
    lines = [
        f"AgentSim {result['agentsim']} on Python {result['controller_python']} ({result['layout']})",
        f"Target   {result['target']['repository']} @ {result['target']['commit'][:12]}",
        f"SDK      {result['target']['sdk']}",
        f"Rights   {result['rights']}",
    ]
    if "fingerprint" in result:
        f = result["fingerprint"]
        lines += [
            f"Runtime  Python {f['python']}, NumPy {f['numpy']}, resampler {f['resampler']}, {f['libc']}",
            "Isolated " + ", ".join(k for k, ok in result["isolation"].items() if ok),
        ]
    lines += [f"Problem  {p}" for p in result["problems"]]
    lines.append("Ready." if result["ready"] else "Not ready.")
    return "\n".join(lines)


def setup_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Acquire, verify and provision the pinned bridge.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--fetch", action="store_true", help="clone the pinned commit from its public repository")
    group.add_argument("--upstream", type=Path, metavar="PATH", help="use a checkout you are authorised to use")
    group.add_argument("--check", action="store_true", help="verify only")
    args = parser.parse_args(argv)
    try:
        result = setup(Paths.discover(), fetch=args.fetch, upstream=args.upstream)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    except MissingEnvironment as error:
        print(error, file=sys.stderr)
        return 3
    print(report_text(result))
    return 0 if result["ready"] else 3
