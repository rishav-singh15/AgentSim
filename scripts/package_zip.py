"""Build ``AgentSim-vX.Y.Z.zip`` and its checksum from the committed files.

The archive depends only on the revision: files in name order, plain permissions, the
commit's own time as every timestamp, one compression setting. Nothing that is not tracked
can get in, except the generated ``RELEASE.json``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

from agentsim import __version__
from agentsim.config import engine_digest, oracle_digest
from agentsim.evidence.redact import scan_files
from agentsim.search.campaign import search_digest

ROOT = Path(__file__).resolve().parent.parent
#: The protocol was frozen in this commit, and study, mutants, ablation and deep ran from it.
STUDY_COMMIT = "c5ba2400d40b60dfac421a762d9bf2b2f3bcd131"
FORBIDDEN = re.compile(
    r"(^|/)(\.git|\.cache|\.venv|private|runs|dist|build|node_modules|__pycache__)(/|$)|\.env$|\.pem$|\.key$|\.whl$"
)


class PackagingError(RuntimeError):
    """The archive would not match what was reviewed."""


def git(*args: str) -> str:
    done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise PackagingError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def inventory(allow_dirty: bool) -> tuple[list[str], str, int]:
    """Names, revision and time. Without Git the archive's own release note is the inventory."""
    if (ROOT / ".git").exists():
        changed = git("status", "--porcelain").strip()
        if changed and not allow_dirty:
            raise PackagingError("there are uncommitted changes; commit them first")
        names = [n for n in git("ls-files", "-z").split("\0") if n]
        return names, git("rev-parse", "HEAD").strip(), int(git("log", "-1", "--format=%ct"))
    note = json.loads((ROOT / "RELEASE.json").read_text(encoding="utf-8"))
    return sorted(note["files"]), note["project_commit"], note["timestamp"]


def check(names: list[str]) -> None:
    lowered: dict[str, str] = {}
    for name in names:
        path = ROOT / name
        if name.startswith("/") or ".." in Path(name).parts or "\\" in name:
            raise PackagingError(f"unsafe name {name!r}")
        if FORBIDDEN.search(name):
            raise PackagingError(f"{name} must not be released")
        if path.is_symlink() or not stat.S_ISREG(os.stat(path).st_mode):
            raise PackagingError(f"{name} is not a plain file")
        if lowered.setdefault(name.lower(), name) != name:
            raise PackagingError(f"{name} and {lowered[name.lower()]} differ only in case")
    if leaks := scan_files([ROOT / n for n in names], ROOT):
        raise PackagingError(f"private material in {leaks[0][0]}: {leaks[0][1]}")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def experiments() -> dict[str, Any]:
    """What each shipped experiment ran on. Later changes to the documents do not alter it."""
    out = {}
    for path in sorted((ROOT / "experiments" / "results").glob("*/protocol.json")):
        who = json.loads(path.read_text(encoding="utf-8"))
        out[path.parent.name] = {k: who[k] for k in ("engine_digest", "oracle_digest", "search_digest", "bridge_sha")}
    return out


def release_note(names: list[str], commit: str, timestamp: int) -> bytes:
    lock = json.loads((ROOT / "upstream.lock.json").read_text(encoding="utf-8"))
    note = {
        "name": "AgentSim",
        "version": __version__,
        "project_commit": commit,
        "study_commit": STUDY_COMMIT,
        "timestamp": timestamp,
        "timestamp_policy": "every entry carries the commit time in UTC",
        "licence": "see LICENSE" if "LICENSE" in names else "not decided; all rights reserved until the owner adds one",
        "bridge": {"repository": lock["repository"], "commit": lock["commit"], "included": False},
        "digests": {"engine": engine_digest(), "rules": oracle_digest(), "search": search_digest()},
        "experiments": experiments(),
        "dependencies": {
            n: digest((ROOT / n).read_bytes()) for n in ("uv.lock", "demo/requirements.txt") if n in names
        },
        "tested_on": "Linux x86-64, Python 3.12",
        "excluded": "Git history, environments, caches, the bridge's source, runs, private drafts",
        "published": {"repository": None, "demo": None},
        "files": {n: digest((ROOT / n).read_bytes()) for n in names},
    }
    return (json.dumps(note, indent=1, sort_keys=True) + "\n").encode("utf-8")


def build(out: Path, allow_dirty: bool = False) -> Path:
    names, commit, timestamp = inventory(allow_dirty)
    names = sorted(n for n in names if n != "RELEASE.json")
    check(names)
    top = f"AgentSim-v{__version__}"
    moment = dt.datetime.fromtimestamp(timestamp, dt.UTC)
    when = (moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second // 2 * 2)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{top}.zip"
    content = {n: (ROOT / n).read_bytes() for n in names} | {"RELEASE.json": release_note(names, commit, timestamp)}
    partial = target.with_suffix(".partial")
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(content):
            info = zipfile.ZipInfo(f"{top}/{name}", when)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content[name])
    os.replace(partial, target)
    sums = out / f"{target.name}.sha256"
    sums.write_text(f"{digest(target.read_bytes())}  {target.name}\n", encoding="utf-8")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the release archive.")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--allow-dirty", action="store_true", help="for trying things out; never for a release")
    args = parser.parse_args()
    try:
        target = build(args.out, args.allow_dirty)
    except PackagingError as error:
        print(f"not packaged: {error}", file=sys.stderr)
        return 1
    with zipfile.ZipFile(target) as archive:
        count = len(archive.namelist())
    print(f"{target.name}  {target.stat().st_size / 1e6:.2f} MB, {count} files")
    print((args.out / f"{target.name}.sha256").read_text().strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
