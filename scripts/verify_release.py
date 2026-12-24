"""Check that what is shipped says only what its data supports. Fails closed.

Runs without the bridge: it verifies files, sums, summaries, links and wording. The parts
that need the real code are ``pytest`` and ``agentsim regress``.

    verify_release.py                 check everything
    verify_release.py --write-tables  first regenerate the tables inside docs/report.md
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

from agentsim.config import Paths, engine_digest
from agentsim.contracts import REVIEW_SCHEMA, SCHEMAS, CampaignReview, CaseReview, schema_text
from agentsim.evidence.export import export_demo
from agentsim.evidence.redact import scan_files
from agentsim.evidence.replay import load_bundle
from agentsim.evidence.signatures import Registry
from agentsim.search.report import SEALED, analyze, section
from agentsim.wire import digest_bytes, loads

ROOT = Path(__file__).resolve().parent.parent
MARK = re.compile(r"<!-- tables:([a-z-]+) -->\n.*?<!-- end tables -->", re.DOTALL)
#: Words that would turn an unfinished text into a published one.
UNFINISHED = re.compile(
    r"\b(?:TODO|FIXME|TBD|XXX|lorem ipsum)\b|\[(?:verified|observed|one supported)[^\]]*\]", re.IGNORECASE
)
#: A line that is nothing but a word in capitals is a gap somebody meant to fill.
GAP = re.compile(r"^(?:\|.*\| )?[A-Z]{5,}(?: \|)?$", re.MULTILINE)
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
SKIP = {
    ".git",
    ".cache",
    ".venv",
    "private",
    "runs",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}

Problems = Iterator[str]


def released() -> list[Path]:
    done = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=False)
    if done.returncode == 0 and (ROOT / ".git").exists():
        return [ROOT / n for n in done.stdout.decode().split("\0") if n and (ROOT / n).is_file()]
    return sorted(p for p in ROOT.rglob("*") if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts))


def texts() -> list[Path]:
    return [p for p in released() if p.suffix == ".md"]


def schemas() -> Problems:
    for name in (*SCHEMAS, REVIEW_SCHEMA):
        path = ROOT / ("experiments" if name == REVIEW_SCHEMA else "schemas") / name
        if path.read_text(encoding="utf-8") != schema_text(name):
            yield f"{path.relative_to(ROOT)} is out of date"


def privacy() -> Problems:
    for name, what in scan_files(released(), ROOT):
        yield f"{name} contains a {what}"
    for path in released():
        name = path.relative_to(ROOT).as_posix()
        if name.split("/")[0] in SKIP or name.endswith((".env", ".pem", ".key", ".whl")):
            yield f"{name} must not be released"


def bundles() -> Problems:
    registry = Registry.load(ROOT / "cases" / "index.json")
    for path in sorted((*(ROOT / "cases").rglob("manifest.json"), *(ROOT / "examples").rglob("manifest.json"))):
        if loads(path.read_bytes())["engine_digest"] != engine_digest():
            yield f"{path.parent.relative_to(ROOT)} was recorded with another engine; build it again"
    for family in registry.families.values():
        if family["counted"] and not family.get("cases"):
            yield f"{family['id']} is counted but ships no case"
        for entry in family.get("cases", []):
            for part in ("original", "minimal"):
                bundle = load_bundle(ROOT / "cases" / entry["path"] / part)
                failed = [v["signature"] for v in bundle.verdicts if v["status"] == "FAIL"]
                if family["id"] not in {registry.family(s) for s in failed}:
                    yield f"cases/{entry['path']}/{part} does not show {family['id']}"
                if bundle.manifest["lane"] != "upstream":
                    yield f"cases/{entry['path']}/{part} is not a run of the unmodified bridge"
            if not (ROOT / "cases" / entry["path"] / "reduction.jsonl").is_file():
                yield f"cases/{entry['path']} lacks its reduction log"
            review = CaseReview.model_validate_json((ROOT / "cases" / entry["path"] / "review.json").read_bytes())
            if review.family != family["id"] or review.conclusion != family["stage"]:
                yield f"cases/{entry['path']}/review.json disagrees with the index"
    for entry in loads((ROOT / "examples" / "index.json").read_bytes())["examples"]:
        bundle = load_bundle(ROOT / "examples" / entry["path"])
        if (bundle.manifest["lane"] != "upstream") != entry["synthetic"]:
            yield f"examples/{entry['path']} is labelled wrongly"


def experiments() -> Problems:
    index = ROOT / "cases" / "index.json"
    protocol = (ROOT / "experiments" / "protocol.md").read_text(encoding="utf-8")
    for directory in sorted((ROOT / "experiments" / "results").iterdir()):
        sums = dict(reversed(line.split("  ")) for line in (directory / "SHA256SUMS").read_text().splitlines())
        if set(sums) != set(SEALED) or {p.name for p in directory.iterdir()} != {*SEALED, "SHA256SUMS"}:
            yield f"{directory.name}: unexpected files"
        for name, want in sums.items():
            if digest_bytes((directory / name).read_bytes()) != want:
                yield f"{directory.name}/{name} does not match its checksum"
        analyze(Paths.discover(), directory, index)  # raises when the summary does not follow from the rows
        for line in (directory / "reviews.jsonl").read_bytes().splitlines():
            if CampaignReview.model_validate_json(line).stage == "unreviewed":
                yield f"{directory.name} holds a failure that nobody has reviewed"
        who = loads((directory / "protocol.json").read_bytes())
        if who["plan"].get("frozen"):
            for part in ("engine_digest", "oracle_digest", "search_digest"):
                if who[part] not in protocol:
                    yield f"{directory.name} ran with another {part.replace('_', ' ')} than the protocol states"


def report_tables(write: bool = False) -> Problems:
    """Each marked block in the report is exactly what the sealed data gives."""
    path = ROOT / "docs" / "report.md"
    text = path.read_text(encoding="utf-8")

    def fresh(match: re.Match[str]) -> str:
        body = section(match.group(1), ROOT / "experiments" / "results")
        return f"<!-- tables:{match.group(1)} -->\n{body}\n<!-- end tables -->"

    new = MARK.sub(fresh, text)
    if write:
        path.write_text(new, encoding="utf-8")
    elif new != text:
        yield "docs/report.md: a table differs from the sealed data; run with --write-tables"
    if not MARK.search(text):
        yield "docs/report.md has no generated tables"


def meaning(root: Path) -> dict[str, object]:
    """The demo's files without what depends on the machine: compressed bytes, their length and digest."""
    out: dict[str, object] = {}
    for path in (p for p in root.rglob("*") if p.is_file()):
        name = path.relative_to(root).as_posix()
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                out[name] = [(n, archive.read(n)) for n in archive.namelist()]
        elif name == "index.json":
            index = json.loads(path.read_text(encoding="utf-8"))
            for case in index["cases"]:
                del case["zip_bytes"], case["zip_sha256"]
            out[name] = index
        else:
            out[name] = path.read_bytes()
    return out


def demo_data() -> Problems:
    have_root = ROOT / "demo" / "data"
    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "data"
        export_demo(Paths.discover(), ROOT / "cases" / "index.json", out)
        want, have = meaning(out), meaning(have_root)
    for name in sorted(set(want) ^ set(have)):
        yield f"demo/data/{name} is missing or extra; run scripts/export_demo.py"
    for name in sorted(set(want) & set(have)):
        if want[name] != have[name]:
            yield f"demo/data/{name} is out of date; run scripts/export_demo.py"
    for case in json.loads((have_root / "index.json").read_text(encoding="utf-8"))["cases"]:
        data = (have_root / "cases" / f"{case['id']}.zip").read_bytes()
        if (len(data), hashlib.sha256(data).hexdigest()) != (case["zip_bytes"], case["zip_sha256"]):
            yield f"demo/data/cases/{case['id']}.zip differs from its digest in index.json"


def links() -> Problems:
    for path in texts():
        name = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for target in LINK.findall(text):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            place = (path.parent / target.split("#")[0]).resolve()
            if not place.exists() or not place.is_relative_to(ROOT):
                yield f"{name} links to {target}, which does not exist"


def wording() -> Problems:
    licensed = (ROOT / "LICENSE").is_file()
    for path in texts():
        name = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for match in (*UNFINISHED.finditer(text), *GAP.finditer(text)):
            yield f"{name} still says {match.group(0)!r}"
        if not licensed and re.search(r"\b(is|released) (under )?(the )?MIT\b", text) and name != "THIRD_PARTY.md":
            yield f"{name} claims a licence that has not been granted"
    brief = (ROOT / "docs" / "founder-brief.md").read_text(encoding="utf-8")
    words = len(re.findall(r"[^\s|#*`>-]\S*", brief.split("---")[0]))
    if words > 180:
        yield f"docs/founder-brief.md has {words} words; the limit is 180"


def private_drafts() -> Problems:
    for path in released():
        if path.relative_to(ROOT).parts[0] == "private":
            yield f"{path.name} is a private draft"


CHECKS: dict[str, Callable[[], Problems]] = {
    "schemas are current": schemas,
    "nothing private is included": privacy,
    "every shipped case is intact and labelled": bundles,
    "every summary follows from its rows": experiments,
    "the report's tables match the data": report_tables,
    "the demo data matches the cases": demo_data,
    "links inside the project resolve": links,
    "no unfinished or unsupported wording": wording,
    "private drafts stay private": private_drafts,
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the release against its own data.")
    parser.add_argument("--write-tables", action="store_true", help="regenerate the tables in docs/report.md first")
    args = parser.parse_args()
    if args.write_tables:
        list(report_tables(write=True))
    failed = 0
    for title, check in CHECKS.items():
        try:
            problems = list(check())
        except Exception as error:  # a check that cannot run has not passed
            problems = [f"{type(error).__name__}: {error}"]
        print(f"{'ok  ' if not problems else 'FAIL'}  {title}")
        for problem in problems[:12]:
            print(f"        {problem}")
        failed += bool(problems)
    print("Ready to package." if not failed else f"{failed} of {len(CHECKS)} checks failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
