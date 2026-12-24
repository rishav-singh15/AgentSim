"""Refuse anything that should not leave this machine.

Exports are built from allowlisted fields, so this is a second lock, not the first: it
scans the finished text for credential shapes, private paths and personal addresses.
"""

from __future__ import annotations

import gzip
import re
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private path", re.compile(r"(?:/(?:home|root|Users|mnt)/|[A-Z]:\\+Users\\)[^\s\"']+")),
    ("session token", re.compile(r"\b\d{9,}\.[0-9A-Fa-f]{16,}\.[0-9a-f]{64}\b")),
    ("API key", re.compile(r"\b(?:sk|pk|ghp|gho|github_pat|xox[abp])[-_][A-Za-z0-9_\-]{16,}")),
    ("bearer credential", re.compile(r"(?i)\b(?:bearer|token)\s+[A-Za-z0-9._\-]{24,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("socket URL with a token", re.compile(r"wss?://[^\s\"'<]+/bridge/(?:audio/)?[0-9]{6,}")),
    (
        "e-mail address",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@(?!example\.(?:com|org|invalid)\b)[A-Za-z0-9\-]+\.[A-Za-z.]{2,}\b"),
    ),
    ("meeting link", re.compile(r"https?://(?:meet\.google\.com/[a-z]{3}-|[a-z0-9.]*zoom\.us/j/)\S+")),
)


class LeakError(ValueError):
    """Text that was about to be exported contains something private."""


def findings(text: str) -> list[tuple[str, str]]:
    """(what, shortened match). The match is cut so that a report never repeats a secret."""
    out = []
    for label, pattern in PATTERNS:
        for match in pattern.finditer(text):
            out.append((label, match.group(0)[:6] + "…"))
    return out


def assert_clean(text: str, where: str) -> None:
    found = findings(text)
    if found:
        label, sample = found[0]
        raise LeakError(f"{where} contains a {label} ({sample})")


_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")


def safe_relative(root: Path, name: str) -> Path:
    """Resolve a bundle-relative name made of plain parts. Traversal and links are refused."""
    if not all(_PART.match(part) for part in name.split("/")):
        raise LeakError(f"unsafe path in a bundle: {name!r}")
    path = root / name
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise LeakError(f"path leaves its bundle: {name!r}")
    return path


def texts(path: Path) -> Iterator[tuple[str, str]]:
    """Everything readable in a file, as (name inside it, text). Archives are opened, so nothing hides in one."""
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                yield name, archive.read(name).decode("utf-8", errors="replace")
    elif path.suffix == ".gz":
        yield "", gzip.decompress(path.read_bytes()).decode("utf-8", errors="replace")
    else:
        yield "", path.read_text(encoding="utf-8", errors="replace")


def scan_files(paths: Iterable[Path], root: Path) -> list[tuple[str, str]]:
    """Findings over files and the contents of archives, as (relative path, what)."""
    out = []
    for path in paths:
        name = str(path.relative_to(root))
        for inside, text in texts(path):
            out += [(f"{name}!{inside}" if inside else name, label) for label, _ in findings(text)]
    return out
