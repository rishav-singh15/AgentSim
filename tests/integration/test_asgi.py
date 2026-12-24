"""V6, profile W: the same inputs through the real app, auth, server and sockets."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agentsim.config import Paths
from agentsim.evidence.replay import Lab, Outcome
from agentsim.runtime.guards import clean_environment
from agentsim.world.compiler import compile_case, plain_genome
from agentsim.world.pcm import frame_01, frame_04, human_pcm, item_pcm, legacy_chunk

LOOPBACK = Path(__file__).parent.parent / "support" / "loopback.py"


def serve(paths: Paths, tmp_path: Path, plan: dict[str, Any]) -> dict[str, Any]:
    done = subprocess.run(
        [str(paths.target_python), "-s", "-B", str(LOOPBACK), str(paths.upstream)],
        input=json.dumps(plan),
        env=clean_environment(str(tmp_path)),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-1500:]
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def plan_from(outcome: Outcome) -> dict[str, Any]:
    """The external inputs of an in-memory run, in the order they were released."""
    case = outcome.case
    nodes = {n["key"]: n["payload"] for n in case["graph"]}
    speakers, items = case["media"]["speakers"], case["media"]["items"]
    steps: list[dict[str, Any]] = []
    for event in outcome.view().events:
        p, where = event.payload, {"channel": event.channel, "epoch": event.epoch}
        if event.kind == "socket.open":
            steps.append({"do": "open", **where})
        elif event.kind == "socket.text":
            body = nodes[str(event.decision).removeprefix("text:")]["body"] if event.decision in _texts(nodes) else None
            steps.append({"do": "text", **where, "body": json.dumps(body or {"type": p["command"], "bot_id": "b1"})})
        elif event.kind == "socket.drop":
            steps.append({"do": "drop", **where, "code": p["code"]})
        elif event.kind == "pcm.receive":
            node, who = nodes[p["frame"]], speakers[p["speaker"]]
            pcm = human_pcm(who["band"], node["start"], node["samples"])
            if node["format"] == "01":
                steps.append({"do": "bytes", **where, "body": _b64(frame_01(who["id"], who["name"], pcm))})
            elif node["format"] == "04":
                steps.append({"do": "bytes", **where, "body": _b64(frame_04(who["id"], who["name"], pcm, node["hz"]))})
            else:
                steps.append({"do": "text", **where, "body": legacy_chunk(who["name"], pcm)})
        elif event.kind == "model.emit":
            step = {"do": "emit", "gen": event.generation, "type": p["type"], "item": event.item}
            if p["type"] == "audio":
                step["data"] = _b64(item_pcm(items[event.item]["band"], p["start"], p["samples"]))
            steps.append(step)
    return {"steps": steps, "chunk_ms": case["settings"]["chunk_ms"], "pace_ms": case["settings"]["pace_ms"]}


def _texts(nodes: dict[str, Any]) -> set[str]:
    return {f"text:{k}" for k, p in nodes.items() if "body" in p}


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def by_socket(messages: list[Any]) -> dict[tuple[str, int], list[Any]]:
    out: dict[tuple[str, int], list[Any]] = {}
    for channel, epoch, message in messages:
        out.setdefault((channel, epoch), []).append(message)
    return out


def in_memory(outcome: Outcome) -> list[Any]:
    fields = ("command", "action", "samples", "sample_rate", "encoding", "channels", "pcm")
    out = []
    for event in outcome.view().of("send.attempt"):
        out.append([event.channel, event.epoch, {k: event.payload[k] for k in fields if k in event.payload}])
    return out


@pytest.mark.parametrize(
    ("scenario", "params"),
    [
        ("C04", {"x_samples": 5761}),
        ("S01", {}),
        ("S02", {"lead_us": -20_000}),  # 80 ms blocks
        ("S13", {"ending": "finished"}),
        ("S13", {"ending": "interrupted"}),
        ("S14", {"end_order": "audio_first"}),
        ("S19", {"wire": "switch"}),
        ("S19", {"wire": "legacy"}),
        ("C07", {}),
    ],
)
def test_real_server_sends_the_same_messages(
    lab: Lab, paths: Paths, catalog: dict, tmp_path: Path, scenario: str, params: dict[str, Any]
) -> None:
    """Byte-identical audio and the same commands in the same order on every connection."""
    outcome = lab.run(compile_case(plain_genome(scenario, params), catalog))
    assert outcome.valid
    real = serve(paths, tmp_path, plan_from(outcome))
    assert by_socket(real["messages"]) == by_socket(in_memory(outcome))
    assert len(real["inputs"]) == len(outcome.view().of("model.input"))
    registry = outcome.view().of("registry")[-1].payload
    assert real["end"] == {
        "control": int(registry["control"] is not None),
        "audio": int(registry["audio"] is not None),
        "sessions": int(registry["session"] is not None),
    }


def ready(channel: str, epoch: int, **extra: Any) -> list[dict[str, Any]]:
    where = {"channel": channel, "epoch": epoch}
    body = json.dumps({"type": "ready", "bot_id": "b1"})
    return [{"do": "open", **where}, {"do": "text", **where, "body": body, **extra}]


def test_failed_start_on_a_real_server(paths: Paths, lab: Lab, tmp_path: Path) -> None:
    """One refused provider connection, and the control channel stays locked for good."""
    steps = [*ready("control", 1, probe=True)]
    steps.append({"do": "drop", "channel": "control", "epoch": 1, "code": 1000, "probe": True})
    for epoch in (2, 3, 4):
        steps += ready("control", epoch)
    real = serve(paths, tmp_path, {"steps": steps, "fail_starts": [1]})
    waiting, gone = real["probes"]
    assert waiting["client"] == "OPEN" and real["messages"] == [], "no acknowledgement and no close"
    assert waiting["registered"] and waiting["sessions"] == 0
    assert gone["registered"] and gone["believed_open"], "the bridge still trusts a socket that is gone"
    refused = [code for channel, epoch, code in real["closed"] if epoch > 1]
    assert refused == [1008, 1008, 1008]


def test_the_same_retries_work_when_the_start_succeeds(paths: Paths, lab: Lab, tmp_path: Path) -> None:
    steps = [*ready("control", 1), {"do": "drop", "channel": "control", "epoch": 1, "code": 1000}, *ready("control", 2)]
    real = serve(paths, tmp_path, {"steps": steps})
    assert [[*m[:2], m[2]["command"]] for m in real["messages"]] == [["control", 1, "ack"], ["control", 2, "ack"]]
    assert 1008 not in [code for _, _, code in real["closed"]]


def test_one_odd_frame_ends_audio_on_a_real_server(paths: Paths, lab: Lab, tmp_path: Path) -> None:
    """Outside the study: a malformed frame, seen while checking the server path."""
    odd = frame_01("p-1", "Meera Shah", b"\x01\x02\x03")
    where = {"channel": "audio", "epoch": 1}
    steps = [*ready("control", 1), *ready("audio", 1), {"do": "bytes", **where, "body": _b64(odd), "probe": True}]
    probe = serve(paths, tmp_path, {"steps": steps})["probes"][0]
    assert probe["client"] == "OPEN" and not probe["audio_registered"]


@pytest.mark.parametrize(
    ("code", "reason", "replaced"),
    [
        (1000, "", True),
        (1001, "", False),
        (1001, "Your session hit the maximum duration of 60 minutes.", False),
        (1011, "internal error", True),
        (None, "", True),  # the connection vanishes
    ],
)
def test_provider_hang_up_with_the_sdks_real_client(
    paths: Paths, lab: Lab, tmp_path: Path, code: int | None, reason: str, replaced: bool
) -> None:
    """Real bridge, real SDK, real websocket client; the provider is a local server.

    After code 1001 the bridge keeps the closed session: twenty more frames arrive and no
    provider ever receives one of them.
    """
    steps = [*ready("control", 1), *ready("audio", 1)]
    for k in range(25):
        frame = frame_01("p-1", "Meera Shah", human_pcm(0, 960 * k, 960))
        steps.append({"do": "bytes", "channel": "audio", "epoch": 1, "body": _b64(frame)})
    real = serve(paths, tmp_path, {"steps": steps, "hang_up": {"after": 5, "code": code, "reason": reason}})
    calls = real["provider_audio"]
    assert calls[0] == 5
    if replaced:
        assert len(calls) == 2 and calls[1] >= 15
    else:
        assert calls == [5], "no second session, and the speech is lost"
