"""Nothing private leaves, nothing unsafe is loaded, and no upstream source is included."""

from __future__ import annotations

import gzip
import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from agentsim.config import Paths
from agentsim.evidence.redact import assert_clean, findings, safe_relative, scan_files, texts
from agentsim.evidence.replay import BundleError, Lab, load_bundle, write_bundle
from agentsim.wire import digest_bytes
from agentsim.world.compiler import compile_case, plain_genome

ROOT = Path(__file__).parent.parent
#: Assembled at run time, so that this file does not trip the scanner it tests.
SECRETS = {
    "provider key": "sk-" + "a1B2" * 10,
    "GitHub token": "ghp_" + "a1B2" * 9,
    "bearer header": "Authorization: Bearer " + "abcdef123456" * 3,
    "private key": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "session token in a URL": "wss://host.example/bridge/" + "1790000000." + "ab" * 16 + "." + "cd" * 32,
    "home folder": "/ho" + "me/someone/project/file.py",
    "mail address": "someone" + "@" + "mailbox.example.com",
}


def tracked() -> list[Path]:
    done = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=False)
    if done.returncode != 0:  # an extracted ZIP has no history
        skip = {".venv", ".cache", "runs", "private", "dist", "__pycache__", ".git", ".pytest_cache", ".mypy_cache"}
        return [p for p in ROOT.rglob("*") if p.is_file() and not skip & set(p.relative_to(ROOT).parts)]
    return [ROOT / name for name in done.stdout.decode().split("\0") if name and (ROOT / name).is_file()]


@pytest.mark.parametrize("kind", sorted(SECRETS))
def test_the_scanner_sees(kind: str) -> None:
    assert findings(f"before {SECRETS[kind]} after"), kind
    with pytest.raises(ValueError):
        assert_clean(SECRETS[kind], "sample")


def test_ordinary_text_passes() -> None:
    assert findings("The clear was sent 240 ms after onset. See docs/report.md, digest 3cfb117622ceadc2.") == []


@pytest.mark.parametrize("name", ["inner.zip", "rows.jsonl.gz", "picture.png", "plain.txt"])
def test_the_scanner_opens_archives_and_reads_past_binary_data(tmp_path: Path, name: str) -> None:
    secret, path = SECRETS["provider key"].encode(), tmp_path / name
    if name.endswith(".zip"):
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("case/trace.jsonl", secret)
    elif name.endswith(".gz"):
        path.write_bytes(gzip.compress(secret))
    else:
        path.write_bytes(b"\x89PNG\xff\xfe " + secret + b" \x00\xf5")
    assert [label for _, label in scan_files([path], tmp_path)] == ["API key"]


def test_repository_contains_no_private_material() -> None:
    problems = scan_files(tracked(), ROOT)
    assert problems == [], problems[:10]


def test_ignored_folders_are_not_tracked() -> None:
    names = [p.relative_to(ROOT).as_posix() for p in tracked()]
    for prefix in (".cache/", ".venv/", "runs/", "private/", "dist/"):
        assert not [n for n in names if n.startswith(prefix)]
    assert not [n for n in names if n.endswith((".env", ".pem", ".key")) or "/.env" in n]


def test_no_upstream_source_is_included(paths: Paths, lab: Lab) -> None:
    """No distinctive line of the pinned bridge appears here. Short ones are calls to its interface."""
    lines: dict[str, str] = {}
    for name in paths.lock()["files"]:
        if not name.endswith((".py", ".html", ".js", ".md")):
            continue
        for line in (paths.upstream / name).read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if len(stripped) >= 45 and not stripped.startswith(("import ", "from ", "#!", "```", "|--")):
                lines[stripped] = name
    assert len(lines) > 700
    found = []
    for path in tracked():
        if path.suffix == ".lock" or path.name == "upstream.lock.json":
            continue
        for inside, text in texts(path):
            for number, line in enumerate(text.splitlines(), 1):
                if line.strip() in lines:
                    where = f"{path.relative_to(ROOT)}{'!' * bool(inside)}{inside}:{number}"
                    found.append(f"{where} repeats a line of {lines[line.strip()]}")
    assert found == []


@pytest.fixture
def sealed(lab: Lab, catalog: dict, tmp_path: Path) -> Path:
    outcome = lab.run(compile_case(plain_genome("C04"), catalog))
    write_bundle(tmp_path / "bundle", outcome, lab.fingerprint(), command="agentsim replay bundle --strict")
    return tmp_path / "bundle"


def test_bundles_hold_no_paths_or_names_of_this_machine(sealed: Path) -> None:
    for path in sealed.iterdir():
        text = path.read_text(encoding="utf-8")
        assert findings(text) == [], path.name
        assert str(ROOT) not in text and str(sealed.parent) not in text


def _resum(bundle: Path) -> None:
    names = sorted(p.name for p in bundle.iterdir() if p.name != "SHA256SUMS")
    (bundle / "SHA256SUMS").write_text(
        "".join(f"{digest_bytes((bundle / n).read_bytes())}  {n}\n" for n in names), encoding="utf-8"
    )


def test_altered_bundles_are_refused(sealed: Path) -> None:
    load_bundle(sealed)
    original = (sealed / "case.json").read_bytes()
    (sealed / "case.json").write_bytes(original.replace(b'"meet"', b'"zoom"'))
    with pytest.raises(BundleError, match="checksum"):
        load_bundle(sealed)
    _resum(sealed)
    with pytest.raises(BundleError, match="manifest"):
        load_bundle(sealed)
    (sealed / "case.json").write_bytes(original)
    (sealed / "run.py").write_text("print('hello')\n")
    with pytest.raises(BundleError, match="unexpected"):
        load_bundle(sealed)


def test_a_manifest_cannot_name_other_files(sealed: Path) -> None:
    manifest: dict[str, Any] = json.loads((sealed / "manifest.json").read_text())
    manifest["files"]["../../secret"] = "0" * 64
    (sealed / "manifest.json").write_text(json.dumps(manifest))
    _resum(sealed)
    with pytest.raises((BundleError, KeyError, ValueError)):
        load_bundle(sealed)


@pytest.mark.parametrize("name", ["../x", "/etc/passwd", "a/../../x", "", "C:\\x", "a\\b", "~/x"])
def test_paths_stay_inside(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        safe_relative(tmp_path, name)


def test_links_are_not_followed_out(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    inside = tmp_path / "bundle"
    inside.mkdir()
    (inside / "case.json").symlink_to(outside)
    with pytest.raises(ValueError):
        safe_relative(inside, "case.json")
