"""Write the small, reviewed data set that the demo reads.

A projection keeps spans, times, labels and verdicts of one sealed case and nothing else.
The matching bundle is offered next to it for download, unchanged, so a viewer can replay
exactly what the picture shows.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import tempfile
import zipfile
from itertools import pairwise
from pathlib import Path
from typing import Any

from agentsim.config import ConfigError, Paths
from agentsim.evidence.ledger import View
from agentsim.evidence.oracles import RULES
from agentsim.evidence.redact import assert_clean, safe_relative
from agentsim.evidence.replay import PAYLOAD_FILES, Bundle, causal_chain, load_bundle
from agentsim.evidence.signatures import Registry
from agentsim.wire import TICKS_PER_US, Event, canonical, digest_bytes, loads

MAX_CASES = 24
MAX_DOWNLOAD = 2_000_000
MAX_TOTAL = 15_000_000
CASE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")

#: Records worth a line in the table. The rest are frames, probes and bookkeeping.
TOLD = {
    "speech.begin": "participant",
    "speech.end": "participant",
    "socket.open": "connection",
    "socket.drop": "connection",
    "socket.bind": "connection",
    "socket.close": "connection",
    "handler.exit": "connection",
    "model.connect": "provider",
    "model.lost": "provider",
    "model.recognize": "provider",
    "session.start": "provider",
    "session.closed": "provider",
    "tool.begin": "provider",
    "tool.commit": "provider",
    "sdk.enqueue": "bridge",
    "bridge.consume": "bridge",
    "buffer.drop": "bridge",
    "buffer.flush": "bridge",
    "send.attempt": "bridge",
    "peer.deliver": "platform",
    "peer.reject": "platform",
    "peer.lost": "platform",
    "queue.clear": "platform",
    "render.start": "platform",
    "mutant.active": "fault",
}


#: Links of the causal chain that say nothing a reader needs beyond their neighbours.
UNTOLD = {"helper.call", "send.return", "queue.add"}

#: How the scripted provider hangs up.
HANG_UPS = {"ok": "with close code 1000", "away": "with close code 1001", "error": "without a word", "none": ""}


def _ms(samples: float, hz: int) -> str:
    """A length of audio, with a decimal only where rounding would hide it."""
    value = samples * 1000 / hz
    return f"{value:.0f} ms" if value >= 10 or value == int(value) else f"{value:.2g} ms"


def _content(view: View, msg: int) -> str:
    """Which replies one block of outgoing audio holds."""
    parts: dict[str, int] = {}
    message = view.messages[msg]
    for span in message.spans:
        parts[span.item] = parts.get(span.item, 0) + span.size
    if len(parts) <= 1:
        name = f" of {next(iter(parts))}" if parts else ""
        return f"{_ms(message.samples, message.sample_rate)}{name}"
    return " and ".join(f"{_ms(n, 24_000)} of {item}" for item, n in parts.items())


def tell(e: Event, view: View) -> str:
    """One recorded event as a sentence, for people who do not know the code."""
    p, socket = e.payload, f"{e.channel} socket {e.epoch}"
    gap = "" if p.get("control_open", True) else ", with no control socket"
    kind = p.get("type")
    if e.kind in ("sdk.enqueue", "bridge.consume"):
        done = "is told of" if e.kind == "sdk.enqueue" else "handles"
        what = {
            "audio": f"audio of reply {e.item}",
            "audio_end": f"the end of reply {e.item}",
            "audio_interrupted": f"the interruption of reply {e.item}",
            "tool_start": "the start of a tool call",
            "tool_end": "the end of a tool call",
        }[str(kind)]
        held = f", {_ms(p['staged'] / 2, 24_000)} already staged" if kind == "audio" and p.get("staged") else ""
        return f"the bridge {done} {what}{held}{gap}"
    if e.kind in ("send.attempt", "peer.deliver", "peer.reject", "peer.lost"):
        thing = {"ack": "an acknowledgement", "interrupt": "the clear", "sendmsg": "a chat message"}.get(p["command"])
        thing = thing or _content(view, p["msg"])
        if e.kind == "send.attempt":
            return f"the bridge sends {thing}"
        if e.kind == "peer.reject":
            held = "after a clear it waits for the command resume_audio"
            why = held if p.get("reason") == "held" else str(p.get("reason"))
            return f"the platform drops {thing}: {why}"
        return f"{thing} {'arrives' if e.kind == 'peer.deliver' else 'is lost with the connection'}"
    simple = {
        "speech.begin": {
            "backchannel": "someone makes a short sound of agreement",
            "side": "someone makes a side remark",
        }.get(str(p.get("intent")), "a participant starts to speak"),
        "speech.end": "the participant stops",
        "socket.open": f"{socket} opens",
        "socket.accept": f"the bridge accepts {socket}",
        "socket.drop": f"{socket} drops",
        "socket.close": f"the bridge closes {socket} with code {p.get('code')}",
        "socket.text": "the platform says that the meeting is ready",
        "handler.exit": f"the handler of {socket} ends"
        + (" and leaves it registered" if p.get("still_registered") else ""),
        "model.lost": f"the provider hangs up {HANG_UPS.get(str(p.get('mode')), '')}".strip(),
        "model.recognize": "the provider notices speech",
        "model.input": f"speech reaches the provider in session {e.generation}",
        "pcm.receive": "the bridge receives speech",
        "session.start": f"session {e.generation} starts",
        "session.closed": f"session {e.generation} is closed" if e.generation else "there is no session to close",
        "task.spawn": f"the pump of session {e.generation} starts",
        "task.residual": f"the pump of session {e.generation} still waits, though its session has ended",
        "tool.begin": "a tool starts",
        "tool.commit": "the tool takes effect",
        "queue.clear": f"the platform clears its queue, {_ms(p.get('samples_dropped', 0), 48_000)} dropped",
        "mutant.active": "the planted fault takes effect",
        "send.error": f"the send fails ({p.get('error')})",
        "log": f"the bridge logs an error ({p.get('error')})",
    }
    if e.kind in simple:
        return simple[e.kind]
    if e.kind == "socket.bind":
        return {
            "bound": f"the bridge registers {socket}",
            "refused": f"the bridge refuses {socket}: the old one is still registered",
            "raised": f"{socket} is registered, but starting the session fails ({p.get('error')})",
        }[p["result"]]
    if e.kind == "model.connect":
        if p["outcome"] == "ok":
            return f"session {e.generation} is connected to the provider"
        return f"the provider cannot be reached ({p['outcome']})"
    if e.kind == "model.emit":
        if kind == "audio":
            return f"the provider sends {_ms(p['samples'], 24_000)} of {e.item}"
        return f"the provider reports that {e.item} was interrupted"
    if e.kind == "render.start":
        return f"{_content(view, p['msg'])} starts to play"
    if e.kind in ("buffer.drop", "buffer.flush"):
        length = _ms(p["bytes"] / 2, 24_000)
        return f"the bridge {'discards' if e.kind == 'buffer.drop' else 'sends the last'} {length} it had staged"
    raise ConfigError(f"no words for {e.kind}")


class _Clock:
    """Milliseconds relative to the moment the participant starts to speak."""

    def __init__(self, view: View) -> None:
        begins = [e for e in view.of("speech.begin") if e.payload["intent"] in ("interrupt", "turn")]
        first = begins[0] if begins else next(iter(view.of("speech.begin")), None)
        self.zero_us = first.t_us if first is not None else 0

    def ms(self, t_us: float) -> float:
        return round((t_us - self.zero_us) / 1000, 3)


def _speech(view: View, clock: _Clock, end_us: int) -> list[dict[str, Any]]:
    speakers = view.case["media"]["speakers"]
    until = {e.payload["utt"]: e.t_us for e in view.of("speech.end")}
    order: dict[str, int] = {}
    out = []
    for e in view.of("speech.begin"):
        role = speakers[e.payload["speaker"]]["role"]
        number = order.setdefault(e.payload["speaker"], len(order) + 1)
        who = f"Participant {number}" if role == "human" else "The agent's own voice"
        out.append(
            {
                "who": who,
                "intent": e.payload["intent"],
                "start": clock.ms(e.t_us),
                "end": clock.ms(until.get(e.payload["utt"], end_us)),
            }
        )
    return out


def _unheard(view: View, clock: _Clock) -> list[dict[str, Any]]:
    """Speech of participants that the bridge received and that reached no session."""
    passed = {e.payload.get("frame") for e in view.of("model.input")}
    speakers = view.case["media"]["speakers"]
    spans = [
        {
            "start": clock.ms(e.t_us),
            "end": clock.ms(e.t_us + max(1_000, e.payload["samples"] * 1_000_000 // e.payload["hz"])),
        }
        for e in view.of("pcm.receive")
        if e.payload.get("utt")
        and speakers[e.payload["speaker"]]["role"] == "human"
        and e.payload["frame"] not in passed
    ]
    out: list[dict[str, Any]] = []
    for span in spans:
        if out and span["start"] <= out[-1]["end"] + 1:
            out[-1]["end"] = max(out[-1]["end"], span["end"])
        else:
            out.append(span)
    return out


def _joined(spans: list[dict[str, Any]], *same: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for span in spans:
        if out and abs(out[-1]["end"] - span["start"]) < 1e-6 and all(out[-1][k] == span[k] for k in same):
            out[-1]["end"] = span["end"]
        else:
            out.append(dict(span))
    return out


def _model(view: View, clock: _Clock) -> list[dict[str, Any]]:
    """When the provider sent audio, one bar per reply and uninterrupted stretch."""
    spans: list[dict[str, Any]] = []
    for e in view.of("model.emit"):
        if e.payload["type"] != "audio":
            continue
        at = clock.ms(e.t_us)
        size = e.payload["samples"] / 24
        last = spans[-1] if spans else None
        if last and last["reply"] == e.item and at - last["last"] <= max(60.0, 1.5 * size):
            last["last"] = at
            last["audio_ms"] += size
        else:
            spans.append({"reply": e.item, "start": at, "last": at, "audio_ms": size})
    return [
        {
            "reply": s["reply"],
            "start": s["start"],
            "end": max(s["last"], s["start"] + 4),
            "audio_ms": round(s["audio_ms"], 3),
        }
        for s in spans
    ]


def _steps(view: View, clock: _Clock, changes: list[tuple[int, float]]) -> list[list[float]]:
    """A quantity over time. Only the last value at an instant can be seen."""
    out = [[clock.ms(0), 0.0]]
    for t_us, value in [*changes, (view.events[-1].t_us, changes[-1][1] if changes else 0.0)]:
        if out[-1][0] == clock.ms(t_us):
            out[-1][1] = round(value, 3)
        else:
            out.append([clock.ms(t_us), round(value, 3)])
    return out


def _staged(view: View, clock: _Clock) -> list[list[float]]:
    """Audio in the bridge's own buffer, in milliseconds of speech."""
    changes = [
        (e.t_us, e.payload["after"] / 48)
        for e in view.of("buffer.append", "buffer.remove", "buffer.flush", "buffer.drop")
    ]
    return _steps(view, clock, changes)


def _queued(view: View, clock: _Clock) -> list[list[float]]:
    """Audio that waits in the session's queue until the bridge's pump gets to it."""
    waiting: dict[int, int] = {}
    changes = []
    for e in view.of("sdk.enqueue", "bridge.consume"):
        if e.payload["type"] != "audio":
            continue
        if e.kind == "sdk.enqueue":
            waiting[e.i] = e.payload["samples"]
        else:
            waiting.pop(e.parents[0], None)
        changes.append((e.t_us, sum(waiting.values()) / 24))
    return _steps(view, clock, changes)


def _messages(view: View, clock: _Clock) -> list[dict[str, Any]]:
    out = []
    for m in view.messages.values():
        if m.command not in ("sendaudio", "interrupt", "sendmsg"):
            continue
        replies = list(dict.fromkeys(s.item for s in m.spans))
        fate = "delivered" if m.delivered else "rejected" if m.rejected else "failed" if m.error else "lost"
        out.append(
            {
                "kind": {"sendaudio": "audio", "interrupt": "clear", "sendmsg": "chat"}[m.command],
                "replies": replies,
                "sent": clock.ms(m.attempt.t_us),
                "received": clock.ms(m.delivered.t_us) if m.delivered else None,
                "audio_ms": round(m.samples / m.sample_rate * 1000, 3) if m.sample_rate else 0,
                "fate": fate,
            }
        )
    return out


def _heard(view: View, clock: _Clock) -> list[dict[str, Any]]:
    """What was audible. A reply is *old* from the moment a participant interrupts it."""
    cuts = [
        (e.t_us * TICKS_PER_US, view.case["media"]["utterances"][e.payload["utt"]]["turn"])
        for e in view.of("speech.begin")
        if e.payload["intent"] in ("interrupt", "turn")
    ]
    out = []
    for s in view.played:
        if s.left == s.right:
            continue
        edge = min((at for at, turn in cuts if view.item_turn(s.item) < turn), default=None)
        points = [s.left, s.right] if edge is None or not s.left < edge < s.right else [s.left, edge, s.right]
        for left, right in pairwise(points):
            old = edge is not None and left >= edge
            out.append(
                {
                    "reply": s.item,
                    "start": clock.ms(left / TICKS_PER_US),
                    "end": clock.ms(right / TICKS_PER_US),
                    "old": old,
                }
            )
    return _joined(out, "reply", "old")


def _connections(view: View, clock: _Clock, end_us: int) -> list[dict[str, Any]]:
    """Stretches in which the platform had each connection, and each provider session."""
    out = []
    opened: dict[tuple[str, int], int] = {}
    for e in view.of("socket.open", "socket.drop"):
        key = (str(e.channel), int(e.epoch or 0))
        if e.kind == "socket.open":
            opened[key] = e.t_us
        elif key in opened:
            out.append({"name": f"{key[0]} socket", "start": clock.ms(opened.pop(key)), "end": clock.ms(e.t_us)})
    out += [{"name": f"{c} socket", "start": clock.ms(t), "end": clock.ms(end_us)} for (c, _), t in opened.items()]
    gone = view.of("session.exit_begin", "model.lost")
    for e in view.of("session.start"):
        until = min((x.t_us for x in gone if x.generation == e.generation), default=end_us)
        out.append({"name": "provider session", "start": clock.ms(e.t_us), "end": clock.ms(until)})
    return out


def _markers(view: View, clock: _Clock, heard: list[dict[str, Any]]) -> list[dict[str, Any]]:
    marks = []
    if view.of("speech.begin"):
        marks.append({"at": 0.0, "name": "participant starts"})
    if view.notices:
        n = view.notices[0]
        marks.append({"at": clock.ms(n.enqueue.t_us), "name": "bridge is told"})
        if n.clear is not None:
            marks.append({"at": clock.ms(n.clear.attempt.t_us), "name": "clear sent"})
            if n.clear.delivered is not None:
                marks.append({"at": clock.ms(n.clear.delivered.t_us), "name": "clear received"})
    old = [s["end"] for s in heard if s["old"]]
    if old:
        marks.append({"at": max(old), "name": "old reply silent"})
    for e in view.of("socket.drop"):
        if e.decision and not e.decision.startswith("finale"):
            marks.append({"at": clock.ms(e.t_us), "name": f"{e.channel} drops"})
    for e in view.of("socket.bind"):
        if e.epoch and e.epoch > 1:
            word = "is back" if e.payload["result"] == "bound" else "is refused"
            marks.append({"at": clock.ms(e.t_us), "name": f"{e.channel} {word}"})
    marks += [{"at": clock.ms(e.t_us), "name": "provider hangs up"} for e in view.of("model.lost")]
    return sorted(marks, key=lambda m: (m["at"], m["name"]))


def project(bundle: Bundle, *, family: str | None = None, registry: Registry | None = None) -> dict[str, Any]:
    """The picture of one sealed case, in milliseconds around the first deliberate speech."""
    view = View(bundle.rows, bundle.case)
    clock = _Clock(view)
    end_us = view.events[-1].t_us
    heard = _heard(view, clock)
    settings = bundle.case["settings"]
    verdicts = [
        {
            "rule": v["rule"],
            "checks": RULES[v["rule"]][0],
            "status": v["status"],
            "reason": v["reason"],
            "category": v["category"],
            "measured_ms": None if v["measured"] is None else round(v["measured"] / 1000, 3),
            "limit_ms": None if v["threshold"] is None else round(v["threshold"] / 1000, 3),
            "family": registry.family(v["signature"]) if registry and v["signature"] else None,
            "proof_at": clock.ms(view.event(v["witness_ids"][0]).t_us) if v["witness_ids"] else None,
        }
        for v in bundle.verdicts
    ]
    shown = next(
        (
            v
            for v in bundle.verdicts
            if family and registry and v["signature"] and registry.family(v["signature"]) == family
        ),
        None,
    )
    shown = shown or next((v for v in bundle.verdicts if v["status"] == "FAIL" and v["rule"].startswith("R3")), None)
    chain = causal_chain(view, shown["witness_ids"][0]) if shown else []
    table = [
        {"at": clock.ms(e.t_us), "who": TOLD[e.kind], "what": tell(e, view)}
        for e in view.events
        if e.kind in TOLD and not (e.kind in ("sdk.enqueue", "bridge.consume") and e.payload["type"] == "audio")
    ]
    return {
        "case_id": bundle.manifest["case_id"],
        "run_id": bundle.manifest["run_id"],
        "trace_digest": bundle.manifest["trace_digest"],
        "bridge_sha": bundle.manifest["fingerprint"]["bridge_sha"],
        "lane": bundle.manifest["lane"],
        "profile": bundle.manifest["profile"],
        "scenario": bundle.case["scenario"],
        "platform": settings["platform"],
        "chunk_ms": settings["chunk_ms"],
        "pace_ms": settings["pace_ms"],
        "scripted_events": len(bundle.case["graph"]),
        "records": len(bundle.rows),
        "range": [clock.ms(0), clock.ms(end_us)],
        "zero": "the participant starts to speak" if view.of("speech.begin") else "the recording starts",
        "speech": _speech(view, clock, end_us),
        "unheard": _unheard(view, clock),
        "model": _model(view, clock),
        "queued": _queued(view, clock),
        "staged": _staged(view, clock),
        "messages": _messages(view, clock),
        "heard": heard,
        "connections": _connections(view, clock, end_us),
        "markers": _markers(view, clock, heard),
        "verdicts": verdicts,
        "chain": [{"at": clock.ms(e.t_us), "what": tell(e, view)} for e in _story(view, chain)],
        "table": table,
    }


#: Turning points worth telling next to the direct causes of a failure.
TURNS = {
    "socket.drop",
    "socket.bind",
    "handler.exit",
    "model.connect",
    "model.lost",
    "tool.begin",
    "session.closed",
    "buffer.drop",
    "buffer.flush",
}


def _story(view: View, chain: list[Event]) -> list[Event]:
    """The causal chain of a failure plus the turning points before it, without the first handshake."""
    if not chain:
        return []
    last = chain[-1].i

    def tells(e: Event) -> bool:
        if e.kind == "bridge.consume":
            return bool(e.payload["type"] != "audio")
        return e.kind in TURNS and not (e.kind == "socket.bind" and e.epoch == 1 and e.payload["result"] == "bound")

    known = {e.i for e in chain}
    more = [e for e in view.events if e.i <= last and e.i not in known and tells(e)]
    return sorted([*(e for e in chain if e.kind not in UNTOLD), *more], key=lambda e: e.i)


def zip_bundle(directory: Path, name: str) -> bytes:
    """The sealed files of a bundle, byte-reproducible."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for file in sorted((*PAYLOAD_FILES, "manifest.json", "SHA256SUMS")):
            info = zipfile.ZipInfo(f"{name}/{file}", (2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, (directory / file).read_bytes())
    return buffer.getvalue()


def _entries(paths: Paths, index: Path) -> list[dict[str, Any]]:
    """Examples first, then every reviewed family in both sizes."""
    document = loads(index.read_bytes())
    entries = []
    examples = paths.root / "examples" / "index.json"
    if examples.is_file():
        for entry in loads(examples.read_bytes())["examples"]:
            if entry["shown_in"]:
                entries.append({**entry, "root": examples.parent})
    for family in document["families"]:
        for case in family.get("cases", [])[:1]:
            for size in ("original", "minimal"):
                entries.append(
                    {
                        "id": f"{family['id']}-{size}",
                        "path": f"{case['path']}/{size}",
                        "root": index.parent,
                        "shown_in": "findings",
                        "title": family["title"],
                        "family": family["id"],
                        "size": size,
                    }
                )
    return entries


def _study(paths: Paths) -> dict[str, Any]:
    """Finished, sealed experiments only. A missing one is simply absent."""
    out: dict[str, Any] = {}
    results = paths.root / "experiments" / "results"
    for name in ("study", "mutants", "ablation", "pacing", "repairs"):
        summary = results / name / "summary.json"
        if summary.is_file():
            out[name] = loads(summary.read_bytes())
    return out


def export_demo(paths: Paths, index: Path, out: Path) -> dict[str, Any]:
    """Build the data directory from scratch and swap it in only when everything passed."""
    document = loads(index.read_bytes())
    registry = Registry(document)
    entries = _entries(paths, index)
    if len(entries) > MAX_CASES:
        raise ConfigError(f"{len(entries)} cases are more than the demo's limit of {MAX_CASES}")
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(tempfile.mkdtemp(prefix=".demo-", dir=out.parent))
    try:
        (partial / "cases").mkdir()
        listed = []
        for entry in entries:
            if not CASE_ID.match(entry["id"]):
                raise ConfigError(f"{entry['id']!r} is not a usable case id")
            directory = safe_relative(entry["root"], entry["path"])
            bundle = load_bundle(directory)
            case = project(bundle, family=entry.get("family"), registry=registry)
            location = directory.resolve().relative_to(paths.root.resolve()).as_posix()
            case |= {"id": entry["id"], "title": entry["title"], "bundle": location}
            case["command"] = f"uv run --no-sync agentsim replay {location} --strict"
            data = canonical(case)
            assert_clean(data.decode("utf-8"), entry["id"])
            download = zip_bundle(directory, entry["id"])
            if len(download) > MAX_DOWNLOAD:
                raise ConfigError(f"{entry['id']}: the download is larger than {MAX_DOWNLOAD} bytes")
            (partial / "cases" / f"{entry['id']}.json").write_bytes(data)
            (partial / "cases" / f"{entry['id']}.zip").write_bytes(download)
            listed.append(
                {
                    "id": entry["id"],
                    "title": entry["title"],
                    "shown_in": entry["shown_in"],
                    "family": entry.get("family"),
                    "size": entry.get("size"),
                    "note": entry.get("note", ""),
                    "lane": case["lane"],
                    "params": {k: case[k] for k in ("platform", "chunk_ms", "pace_ms")} | entry.get("params", {}),
                    "sha256": digest_bytes(data),
                    "zip_sha256": digest_bytes(download),
                    "zip_bytes": len(download),
                }
            )
        keep = ["id", "title", "counted", "stage", "mechanism", "effect", "basis", "control", "limits", "where"]
        keep += ["repair", "why_not_counted"]
        families = [{k: f.get(k) for k in keep} for f in document["families"]]
        study = canonical({"experiments": _study(paths), "families": families, "reviewer": document["reviewer"]})
        assert_clean(study.decode("utf-8"), "study.json")
        (partial / "study.json").write_bytes(study)
        lock = paths.lock()
        note = {
            "schema_version": 1,
            "bridge": {"repository": lock["repository"], "commit": lock["commit"]},
            "sdk": f"{lock['sdk']['package']} {lock['sdk']['tag']}",
            "cases": listed,
            "study_sha256": digest_bytes(study),
        }
        (partial / "index.json").write_text(json.dumps(note, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        total = sum(p.stat().st_size for p in partial.rglob("*") if p.is_file())
        if total > MAX_TOTAL:
            raise ConfigError(f"the demo data is {total} bytes, more than {MAX_TOTAL}")
        if out.exists():
            shutil.rmtree(out)
        partial.chmod(0o755)
        partial.rename(out)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return {"cases": len(listed), "bytes": total, "out": out.as_posix()}
