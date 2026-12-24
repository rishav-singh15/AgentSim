"""The ``agentsim`` command.

Results go to standard output and progress to standard error. Exit codes: 0 the operation
did what was asked, including reproducing a known failure; 1 a violation nobody has
reviewed; 2 unusable input; 3 something is missing on this machine; 4 a replay did not
match its recording; 5 the harness could not finish a valid run.
"""

from __future__ import annotations

import argparse
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentsim import __version__
from agentsim.config import ConfigError, MissingEnvironment, Paths, resolve
from agentsim.evidence.oracles import RULES
from agentsim.evidence.replay import (
    BundleError,
    Lab,
    Outcome,
    ReplayMismatch,
    compare,
    dump,
    load_bundle,
    other_lab,
    replay,
    rescore,
    summary,
    verify_sums,
    write_bundle,
)
from agentsim.evidence.signatures import Registry, RegistryError
from agentsim.wire import WireError
from agentsim.worker import WorkerFailure
from agentsim.world.compiler import CompileError, case_id, compile_case, plain_genome

OK, VIOLATION, BAD_INPUT, MISSING, MISMATCH, INVALID = range(6)


def say(text: str) -> None:
    """Progress for a person. Never mixed into machine-readable output."""
    print(text, file=sys.stderr, flush=True)


def show(args: argparse.Namespace, document: dict[str, Any], text: str) -> None:
    print(dump(document) if getattr(args, "json", False) else text)


# -- setting up -------------------------------------------------------------------------------------


def cmd_doctor(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.doctor import report, report_text

    result = report(paths)
    show(args, result, report_text(result))
    return OK if result["ready"] else MISSING


def cmd_setup(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.doctor import report_text, setup

    if args.fetch_upstream:
        say("Fetching the pinned bridge from its public repository, then its locked packages.")
    result = setup(paths, fetch=args.fetch_upstream, upstream=args.upstream)
    show(args, result, report_text(result))
    return OK if result["ready"] else MISSING


# -- one case -----------------------------------------------------------------------------------------


def _value(text: str) -> int | str:
    try:
        return int(text)
    except ValueError:
        return text


def build_case(args: argparse.Namespace, paths: Paths) -> dict[str, Any]:
    """A case from a scenario, a seed, named parameters and common overrides."""
    from agentsim.runtime.randomness import Stream
    from agentsim.search.policies import sample_genome

    config = resolve(paths, args.config)
    catalog = paths.catalog()
    if args.scenario not in catalog:
        raise ConfigError(f"unknown scenario {args.scenario}; known: {', '.join(sorted(catalog))}")
    spec = catalog[args.scenario]
    if args.seed is not None:
        genome = sample_genome(spec, Stream(args.seed, "run", args.scenario))
        genome["features"] = sorted({*genome["features"], *args.feature})
    else:
        genome = plain_genome(args.scenario, features=args.feature)
    overrides = {"platform": args.platform, "chunk_ms": args.chunk_ms, "pace_ms": args.pace_ms}
    for item in args.set:
        name, separator, value = item.partition("=")
        if not separator:
            raise ConfigError(f"--set needs NAME=VALUE, not {item!r}")
        genome["params"][name] = _value(value)
    later = {}
    for name, value in overrides.items():
        if value is None:
            continue
        if name in spec["params"]:
            genome["params"][name] = value
        else:
            later[name] = value
    known = {*spec["params"]} | {k for f in genome["features"] for k in _feature_params(f)}
    if unknown := set(genome["params"]) - known:
        raise ConfigError(f"{args.scenario} has no parameter {', '.join(sorted(unknown))}")
    case = compile_case(genome, catalog, base=config["settings"])
    if later or args.profile:
        case["settings"].update(later)
        case["profile"] = args.profile or case["profile"]
        case["notes"].append(
            "changed on the command line: " + ", ".join(sorted([*later, *(["profile"] * bool(args.profile))]))
        )
        case["case_id"] = case_id(case)
    return case


def _feature_params(feature: str) -> list[str]:
    from agentsim.world.compiler import FEATURE_PARAMS

    return list(FEATURE_PARAMS.get(feature, {}))


def registry_of(paths: Paths) -> Registry | None:
    index = paths.root / "cases" / "index.json"
    return Registry.load(index) if index.is_file() else None


def unreviewed(paths: Paths, outcome: Outcome) -> list[str]:
    """Failing signatures that no reviewed family explains. Labelled lanes are expected to fail."""
    registry = registry_of(paths)
    if outcome.lane != "upstream" or registry is None:
        return []
    return [s for s in outcome.signatures if registry.family(s) is None]


def bundle_command(directory: Path) -> str:
    """What to type to repeat a recording, from a checkout or from an installed package."""
    start = "uv run --no-sync agentsim" if Paths.discover().checkout else "agentsim"
    return f"{start} replay {shlex.quote(directory.as_posix())} --strict"


def seal(directory: Path, outcome: Outcome, lab: Lab) -> str:
    """Write a bundle, or accept an identical one that is already there."""
    if directory.exists():
        have = load_bundle(directory).manifest
        if have["trace_digest"] == outcome.digest and have["lane"] == outcome.lane:
            return "already recorded, identical"
        raise BundleError(f"{directory} holds a different run; evidence is never overwritten")
    write_bundle(directory, outcome, lab.fingerprint(), command=bundle_command(directory))
    return "recorded"


def cmd_run(args: argparse.Namespace, paths: Paths) -> int:
    case = build_case(args, paths)
    lane = f"mutant:{args.fault}" if args.fault else f"repair:{args.repair}" if args.repair else "upstream"
    with Lab(paths) as lab:
        outcome = lab.run(case, lane)
        new = unreviewed(paths, outcome) if outcome.valid else []
        stored = seal(args.out, outcome, lab) if args.out and outcome.valid else None
    document = {
        "case_id": case["case_id"],
        "scenario": case["scenario"],
        "lane": lane,
        "valid": outcome.valid,
        "invalid": outcome.invalid,
        "termination": outcome.termination,
        "trace_digest": outcome.digest,
        "verdicts": outcome.verdicts,
        "unreviewed": new,
        "bundle": args.out.as_posix() if stored else None,
    }
    text = [f"{case['scenario']} {case['case_id'][:12]} on {lane}", summary(outcome)]
    text += [f"  not reviewed: {s}" for s in new]
    if stored:
        text += [f"  {stored}: {args.out}", f"  {bundle_command(args.out)}"]
    show(args, document, "\n".join(text))
    return INVALID if not outcome.valid else VIOLATION if new else OK


# -- the demonstration ------------------------------------------------------------------------------------

PAIR = (("agent-first", 400_000, "yield"), ("participant-first", -60_000, "hold"))


def moments(outcome: Outcome) -> dict[str, Any]:
    """The handful of times a person needs, in milliseconds after speech starts."""
    view = outcome.view()
    onset = view.of("speech.begin")[0].t_us
    notice = view.notices[0] if view.notices else None
    stale = [s for s in view.played if s.item == "X" and s.right > onset * 12]

    def after(t_us: float | None) -> float | None:
        return None if t_us is None else round((t_us - onset) / 1000, 3)

    clear = notice.clear if notice else None
    return {
        "speech_reaches_model": after(next((e.t_us for e in view.of("model.input")), None)),
        "bridge_told": after(notice.enqueue.t_us if notice else None),
        "clear_sent": after(clear.attempt.t_us if clear else None),
        "clear_received": after(clear.delivered.t_us if clear and clear.delivered else None),
        "old_reply_audible_from": after(min(s.left for s in view.played if s.item == "X") / 12) if stale else None,
        "old_reply_silent": after(max((s.right for s in stale), default=0) / 12) if stale else None,
    }


def cmd_demo(args: argparse.Namespace, paths: Paths) -> int:
    """Two runs that differ only in when the participant starts to speak."""
    catalog = paths.catalog()
    results = []
    lines = ["Real bridge, scripted model, modelled playback. Times in ms after the participant starts to speak.", ""]
    with Lab(paths) as lab:
        for name, cut, duty in PAIR:
            case = compile_case(plain_genome("S24", {"cut_us": cut}), catalog)
            if args.profile:
                case = {**case, "profile": args.profile}
                case["case_id"] = case_id(case)
            outcome = lab.run(case)
            if not outcome.valid:
                raise WorkerFailure(f"the {name} run was invalid: {outcome.invalid}")
            directory = args.out / f"{name}-{case['case_id'][:10]}"
            stored = seal(directory, outcome, lab)
            times = moments(outcome)
            unknown = sorted({v["rule"] for v in outcome.verdicts if v["status"] == "UNKNOWN"})
            results.append(
                {"name": name, "duty": duty, "moments": times, "unknown": unknown, "bundle": directory.as_posix()}
            )
            lines.append(f"{name.replace('-', ' ').capitalize()}. The agent should {duty}.")
            for label, value in times.items():
                if label == "old_reply_silent" and value is None:
                    continue  # it was never audible
                shown = "never" if value is None else f"{value:g}"
                lines.append(f"  {label.replace('_', ' '):<24}{shown:>8}")
            lines.append(f"  {'cannot be decided here':<24}{', '.join(unknown):>8}")
            lines += [f"  {stored}: {directory}", f"  {bundle_command(directory)}", ""]
    show(args, {"pair": results}, "\n".join(lines).rstrip())
    return OK


# -- evidence -----------------------------------------------------------------------------------------------


def find_bundle(path: Path) -> Path:
    """A bundle directory, or a directory that holds exactly one."""
    if (path / "SHA256SUMS").is_file():
        return path
    if not path.is_dir():
        raise BundleError(f"{path} is not a bundle")
    inside = sorted(p.parent for p in path.glob("*/manifest.json"))
    if len(inside) == 1:
        return inside[0]
    if inside:
        raise BundleError(f"{path} holds several bundles: {', '.join(p.name for p in inside)}")
    raise BundleError(f"{path} holds no bundle")


def cmd_replay(args: argparse.Namespace, paths: Paths) -> int:
    bundle = load_bundle(find_bundle(args.path))
    lane = bundle.manifest["lane"]
    with Lab(paths) as lab:
        result = replay(bundle, lab, strict=args.strict)
    result["lane"] = lane
    label = "" if lane == "upstream" else f" This is the labelled synthetic fault {lane.partition(':')[2]}."
    text = [
        f"Replayed {result['records']} records and {result['choices']} choices: identical.{label}",
        f"  environment: {result['environment']}",
    ]
    text += [f"  reproduced: {s}" for s in result["failures"]] or ["  no rule failed, as recorded"]
    show(args, result, "\n".join(text))
    return OK


def cmd_rescore(args: argparse.Namespace, paths: Paths) -> int:
    bundle = load_bundle(find_bundle(args.path))
    result = rescore(bundle)
    if result["invalid"]:
        show(args, result, f"The recorded events contradict themselves: {result['invalid']['text']}")
        return INVALID
    text = "Same verdicts as recorded." if result["same"] else "The verdicts differ from the recorded ones."
    show(args, result, f"{text} Nothing was executed.")
    return OK if result["same"] else MISMATCH


def cmd_compare(args: argparse.Namespace, paths: Paths) -> int:
    bundle = load_bundle(find_bundle(args.path))
    with other_lab(paths, args.upstream) as (lab, scope):
        result = compare(bundle, lab) | {"scope": scope}
    if not result["valid"]:
        show(args, result, f"The other checkout could not run this case: {result['invalid']}")
        return INVALID
    lines = [f"Compared with {scope['commit']} ({scope['changed_files']} of the pinned files differ)."]
    lines.append(
        "  identical trace" if result["identical_trace"] else f"  first difference: {result['first_difference']}"
    )
    registry = registry_of(paths)
    known = {s: registry.family(s) if registry else None for s in result["newly_failing"]}
    result["unreviewed"] = [s for s, family in known.items() if family is None]
    for key in ("still_failing", "no_longer_failing", "newly_failing"):
        lines += [f"  {key.replace('_', ' ')}: {s}" for s in result[key]]
    lines += [f"  not reviewed: {s}" for s in result["unreviewed"]]
    show(args, result, "\n".join(lines))
    return VIOLATION if result["unreviewed"] else OK


def cmd_shrink(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.evidence.shrink import reduce_into

    bundle = load_bundle(find_bundle(args.path))
    recorded = {v["signature"] for v in bundle.verdicts if v["status"] == "FAIL"}
    chosen = [s for s in recorded if args.signature in s]
    if len(chosen) != 1:
        raise ConfigError(
            f"--signature must match exactly one of: {'; '.join(sorted(recorded)) or 'nothing failed here'}"
        )
    with Lab(paths) as lab:
        report = reduce_into(args.out, lab, bundle.case, bundle.manifest["lane"], chosen[0], bundle_command, say)
    claim = (
        "1-minimal under single legal deletions" if report["one_minimal"] else "smaller, but not shown to be minimal"
    )
    lines = [
        f"{report['original_events']} scripted events reduced to {report['minimal_events']}; {claim}.",
        f"  {report['tests']} tests, {report['cpu_seconds']} CPU s",
        f"  {bundle_command(args.out / 'minimal')}",
    ]
    show(args, report, "\n".join(lines))
    return OK


def cmd_regress(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.evidence.regress import regress

    result = regress(paths, args.index, say)
    lines = [f"{row['status']:<9} {row['path']}  {row['text']}" for row in result["rows"]]
    lines.append(f"{result['passed']} of {len(result['rows'])} reviewed expectations hold.")
    show(args, result, "\n".join(lines))
    return OK if result["passed"] == len(result["rows"]) else MISMATCH


# -- searching -----------------------------------------------------------------------------------------------


def cmd_search(args: argparse.Namespace, paths: Paths) -> int:
    """One named policy for one block, keeping a bundle for every distinct failure."""
    from agentsim.search.campaign import load_plan, run_campaign, witnesses

    plan = load_plan(args.config, paths.catalog())
    plan = {**plan, "id": f"{plan['id']}-{args.policy}", "arms": [args.policy], "blocks": 1, "frozen": False}
    run_campaign(paths, plan, args.out, say)
    kept = 0
    with Lab(paths) as lab:
        for name, outcome in witnesses(paths, args.out, lab):
            seal(args.out / "candidates" / name, outcome, lab)
            kept += 1
    document = {"plan": plan["id"], "candidates": kept, "out": args.out.as_posix()}
    show(args, document, f"{kept} distinct failures kept under {args.out / 'candidates'}")
    return OK


def cmd_bench(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.search.campaign import load_plan, run_campaign
    from agentsim.search.sweep import is_sweep, run_sweep

    out = args.out or Path("runs") / args.config.stem
    if is_sweep(args.config):
        result = run_sweep(paths, args.config, out, say)
        show(args, result, f"{result['runs']} runs in {out}")
        return OK
    plan = load_plan(args.config, paths.catalog())
    status = run_campaign(paths, plan, out, say)
    show(args, {"plan": plan["id"], **status}, f"{status['finished']} of {plan['blocks']} blocks finished in {out}")
    return OK if status["finished"] == plan["blocks"] else INVALID


def cmd_analyze(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.search.report import analyze, tables_text

    result = analyze(paths, args.path, args.index)
    show(args, result, tables_text(result))
    return OK


def cmd_export_demo(args: argparse.Namespace, paths: Paths) -> int:
    from agentsim.evidence.export import export_demo

    result = export_demo(paths, args.index, args.out)
    show(args, result, f"{result['cases']} cases, {result['bytes'] / 1e6:.2f} MB in {args.out}")
    return OK


# -- parsing ---------------------------------------------------------------------------------------------------


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, metavar="FILE", help="settings file applied over the defaults")
    parser.add_argument("--profile", choices=("B", "B-lite", "T"), help="integration profile")
    parser.add_argument("--platform", choices=("meet", "zoom", "teams"), help="playback rule set")
    parser.add_argument("--chunk-ms", type=int, metavar="MS", help="bridge block size")
    parser.add_argument("--pace-ms", type=int, metavar="MS", help="bridge pause after each block")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="agentsim",
        description="Deterministic, offline tests of a real-time meeting bridge.",
        epilog="Exit codes: 0 done, 1 unreviewed violation, 2 bad input, 3 missing setup,"
        " 4 replay mismatch, 5 invalid run.",
    )
    top.add_argument("--version", action="version", version=f"agentsim {__version__}")
    sub = top.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, handler: Callable[[argparse.Namespace, Paths], int], text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("--json", action="store_true", help="print one JSON document instead of text")
        p.set_defaults(handler=handler)
        return p

    add("doctor", cmd_doctor, "Show what this machine is set up to run. Works offline.")
    p = add("setup", cmd_setup, "Verify and install the pinned bridge. Nothing is fetched unless asked.")
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--fetch-upstream", action="store_true", help="clone the pinned commit from its public repository"
    )
    group.add_argument("--upstream", type=Path, metavar="PATH", help="use a checkout you are allowed to use")
    p = add("demo", cmd_demo, "Run the matched pair: agent first, then participant first.")
    p.add_argument("--profile", choices=("B", "B-lite"))
    p.add_argument("--out", type=Path, default=Path("runs/demo"), metavar="DIR")
    p = add("run", cmd_run, "Run one case and print its verdicts.")
    p.add_argument("--scenario", required=True, metavar="ID")
    p.add_argument("--seed", type=int, help="draw parameters from the search generator; without it, use the defaults")
    p.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="set one scenario parameter")
    p.add_argument("--feature", action="append", default=[], metavar="NAME", help="switch on one optional episode")
    lane = p.add_mutually_exclusive_group()
    lane.add_argument("--fault", metavar="M01", help="use a labelled synthetic fault instead of the unmodified bridge")
    lane.add_argument("--repair", metavar="P1", help="apply one of the test repairs, or 'all'")
    p.add_argument("--out", type=Path, metavar="DIR", help="seal the run as a bundle")
    _common(p)
    p = add("replay", cmd_replay, "Run a recorded case again on the real code and compare every record.")
    p.add_argument("path", type=Path)
    p.add_argument("--strict", action="store_true", help="refuse a different environment")
    p = add("rescore", cmd_rescore, "Apply today's monitors to recorded events. Executes nothing.")
    p.add_argument("path", type=Path)
    p = add("compare", cmd_compare, "Run a recorded case against another checkout of the bridge.")
    p.add_argument("path", type=Path)
    p.add_argument("--upstream", type=Path, required=True, metavar="PATH")
    p = add("shrink", cmd_shrink, "Reduce a failing case while keeping the same failure.")
    p.add_argument("path", type=Path)
    p.add_argument("--signature", required=True, help="the failure to keep; any unique part of its signature")
    p.add_argument("--out", type=Path, required=True, metavar="DIR")
    p = add("regress", cmd_regress, "Check every reviewed case against its recorded expectation.")
    p.add_argument("--index", type=Path, default=Path("cases/index.json"), metavar="FILE")
    p = add("search", cmd_search, "Run one search policy for one block and keep what it finds.")
    p.add_argument("--policy", choices=("random", "swarm", "adaptive"), required=True)
    p.add_argument("--config", type=Path, required=True, metavar="FILE")
    p.add_argument("--out", type=Path, required=True, metavar="DIR")
    p = add("bench", cmd_bench, "Run a whole campaign or sweep file. A stopped campaign continues at the next block.")
    p.add_argument("--config", type=Path, required=True, metavar="FILE")
    p.add_argument("--out", type=Path, metavar="DIR")
    p = add("analyze", cmd_analyze, "Rebuild the tables of a finished campaign from its rows.")
    p.add_argument("path", type=Path)
    p.add_argument("--index", type=Path, default=Path("cases/index.json"), metavar="FILE")
    p = add("export-demo", cmd_export_demo, "Write the reviewed, sanitised data the demo reads.")
    p.add_argument("--index", type=Path, default=Path("cases/index.json"), metavar="FILE")
    p.add_argument("--out", type=Path, required=True, metavar="DIR")
    return top


def main(argv: list[str] | None = None) -> int:
    from agentsim.evidence.shrink import Unstable
    from agentsim.search.campaign import CampaignError

    args = parser().parse_args(argv)
    bad = (ConfigError, CompileError, BundleError, CampaignError, RegistryError, WireError, ValueError)
    try:
        code: int = args.handler(args, Paths.discover())
        return code
    except ReplayMismatch as error:
        say(f"replay mismatch: {error}")
        for line in error.detail.get("after", []):
            say(f"  after {line}")
        return MISMATCH
    except MissingEnvironment as error:
        say(f"not available here: {error}")
        return MISSING
    except ModuleNotFoundError as error:
        if error.name not in ("numpy", "scipy"):
            raise
        say(f"not available here: this command needs {error.name}, one of the `analysis` packages (NumPy and SciPy)")
        return MISSING
    except (WorkerFailure, Unstable) as error:
        say(f"the run could not be completed: {error}")
        return INVALID
    except bad as error:
        say(f"cannot use that: {error}")
        return BAD_INPUT
    except FileNotFoundError as error:
        say(f"not found: {error.filename}")
        return BAD_INPUT
    except KeyboardInterrupt:
        say("interrupted; finished blocks are kept and marked")
        return INVALID


__all__ = ["RULES", "main", "parser", "verify_sums"]
