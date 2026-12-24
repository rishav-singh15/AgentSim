"""Profile W: the original app on a real server, driven through real sockets on loopback.

Run by the *target* interpreter, not by pytest: ``python loopback.py UPSTREAM < plan.json``.
The plan is a list of external inputs in order. Each one is applied after the previous one
has settled, in ordinary time. Only the provider connection and the tools are replaced, and
the process refuses to talk to anything but 127.0.0.1.

With ``"hang_up"`` in the plan even the provider client is real: the SDK's own websocket model
connects to a small local server that accepts audio and then closes with the given code.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import sys
from typing import Any

SECRET = "loopback-only-" + "s" * 26


def guard(event: str, args: tuple[Any, ...]) -> None:
    if event == "socket.connect" and args[1][0] != "127.0.0.1":
        raise PermissionError(f"loopback only, not {args[1]}")
    if event == "socket.getaddrinfo" and args[0] not in ("127.0.0.1", None):
        raise PermissionError(f"loopback only, not {args[0]}")
    if event in ("subprocess.Popen", "os.system"):
        raise PermissionError(event)


class Provider:
    """Stands where the provider connection would be."""

    def __init__(self, log: dict[str, Any], fail: set[int]) -> None:
        self.log, self.fail, self.attempts = log, fail, 0
        self.live: dict[int, Any] = {}
        self.local: LocalProvider | None = None

    def model(self) -> Any:
        from agents.realtime.model import RealtimeModel
        from agents.realtime.model_inputs import RealtimeModelSendAudio

        provider = self

        class Scripted(RealtimeModel):  # type: ignore[misc]
            def __init__(self) -> None:
                self.listeners: list[Any] = []

            async def connect(self, options: Any) -> None:
                provider.attempts += 1
                if provider.attempts in provider.fail:
                    raise ConnectionRefusedError(111, "Connect call failed")
                provider.live[len(provider.live) + 1] = self

            def add_listener(self, listener: Any) -> None:
                self.listeners.append(listener)

            def remove_listener(self, listener: Any) -> None:
                if listener in self.listeners:
                    self.listeners.remove(listener)

            async def send_event(self, event: Any) -> None:
                if isinstance(event, RealtimeModelSendAudio):
                    provider.log["inputs"].append(hashlib.sha256(event.audio).hexdigest()[:16])

            async def close(self) -> None:
                provider.log["model_closed"] += 1

        return Scripted()

    async def emit(self, step: dict[str, Any]) -> None:
        from agents.realtime.model_events import (
            RealtimeModelAudioDoneEvent,
            RealtimeModelAudioEvent,
            RealtimeModelAudioInterruptedEvent,
        )

        if step["type"] == "audio":
            event: Any = RealtimeModelAudioEvent(
                data=base64.b64decode(step["data"]), response_id="r", item_id=step["item"], content_index=0
            )
        elif step["type"] == "audio_done":
            event = RealtimeModelAudioDoneEvent(item_id=step["item"], content_index=0)
        else:
            event = RealtimeModelAudioInterruptedEvent(item_id=step["item"], content_index=0)
        for listener in list(self.live[step["gen"]].listeners):
            await listener.on_event(event)


class LocalProvider:
    """A websocket server that counts audio and hangs up on its first caller."""

    def __init__(self, log: dict[str, Any], plan: dict[str, Any]) -> None:
        self.log, self.plan = log, plan
        log["provider_audio"] = []
        self.url = ""
        self.server: Any = None

    async def start(self) -> None:
        import websockets

        self.server = await websockets.serve(self._call, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/v1/realtime"

    async def _call(self, ws: Any) -> None:
        call = len(self.log["provider_audio"])
        self.log["provider_audio"].append(0)
        async for raw in ws:
            if json.loads(raw)["type"] != "input_audio_buffer.append":
                continue
            self.log["provider_audio"][call] += 1
            if call == 0 and self.log["provider_audio"][0] == self.plan["after"]:
                if self.plan["code"] is None:
                    ws.transport.abort()
                else:
                    await ws.close(self.plan["code"], self.plan.get("reason", ""))
                return


async def drive(
    plan: dict[str, Any], app: Any, bridge: Any, mint: Any, provider: Provider, log: dict[str, Any]
) -> None:
    import uvicorn
    import websockets

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", lifespan="off"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.005)
    port = server.servers[0].sockets[0].getsockname()[1]
    token = mint(SECRET)
    if provider.local is not None:
        await provider.local.start()
    clients: dict[tuple[str, int], Any] = {}
    readers = []

    async def read(channel: str, epoch: int, ws: Any) -> None:
        try:
            async for raw in ws:
                log["messages"].append([channel, epoch, summary(json.loads(raw))])
        except websockets.ConnectionClosed:
            pass
        log["closed"].append([channel, epoch, ws.close_code])

    async def settle() -> None:
        """Wait until nothing has moved for a few consecutive looks."""
        still, last = 0, None
        while still < 3:
            await asyncio.sleep(0.002)
            now = (
                len(log["messages"]),
                len(log["inputs"]),
                len(log["closed"]),
                log["model_closed"],
                provider.attempts,
                list(log.get("provider_audio", ())),
            )
            still, last = (still + 1, last) if now == last else (0, now)

    for step in plan["steps"]:
        key = (step.get("channel"), step.get("epoch"))
        if step["do"] == "open":
            path = "bridge/audio" if step["channel"] == "audio" else "bridge"
            ws = await websockets.connect(f"ws://127.0.0.1:{port}/{path}/{token}", max_size=None)
            clients[key] = ws
            readers.append(asyncio.create_task(read(*key, ws)))
        elif step["do"] == "text":
            await clients[key].send(step["body"])
        elif step["do"] == "bytes":
            await clients[key].send(base64.b64decode(step["body"]))
        elif step["do"] == "drop":
            ws = clients[key]
            if step["code"] == 1006:
                ws.transport.abort()  # the connection vanishes without a closing handshake
            else:
                await ws.close(code=step["code"])
        elif step["do"] == "emit":
            await provider.emit(step)
        await settle()
        if step.get("probe"):
            held = bridge.control_ws.get("b1")
            log["probes"].append(
                {
                    "client": clients[key].state.name,
                    "registered": held is not None,
                    "believed_open": bool(held is not None and bridge._is_open(held)),
                    "audio_registered": "b1" in bridge.audio_ws,
                    "sessions": len(bridge.sessions),
                }
            )
    log["end"] = {"control": len(bridge.control_ws), "audio": len(bridge.audio_ws), "sessions": len(bridge.sessions)}
    for ws in clients.values():
        await ws.close()
    server.should_exit = True
    await serving
    await asyncio.gather(*readers)


def summary(message: dict[str, Any]) -> dict[str, Any]:
    """The same fields the in-memory peer records for each outbound message."""
    if message.get("command") == "sendaudio":
        raw = base64.b64decode(message["audiochunk"])
        return {
            "command": "sendaudio",
            "samples": len(raw) // 2,
            "sample_rate": message["sample_rate"],
            "encoding": message["encoding"],
            "channels": message["channels"],
            "pcm": hashlib.sha256(raw).hexdigest()[:16],
        }
    if message.get("command") == "interrupt":
        return {"command": "interrupt", "action": message["action"]}
    return {"command": message.get("command") or message.get("type")}


def main() -> None:
    sys.addaudithook(guard)
    sys.path.insert(0, sys.argv[1])
    os.environ["BRIDGE_SECRET"] = SECRET
    os.environ["DEBUG_UI_ENABLED"] = "0"
    import dotenv

    dotenv.load_dotenv = lambda *a, **k: False
    plan = json.load(sys.stdin)
    os.environ["MEETSTREAM_OUT_AUDIO_CHUNK_MS"] = str(plan.get("chunk_ms", 240))
    os.environ["MEETSTREAM_SENDAUDIO_PACE_MS"] = str(plan.get("pace_ms", 0))
    from app.meetstream.session_token import mint
    from app.realtime import pipeline
    from app.routes import websockets as routes
    from app.server import app

    logging.getLogger("bridge").setLevel(logging.CRITICAL)
    log: dict[str, Any] = {"messages": [], "inputs": [], "closed": [], "model_closed": 0, "probes": []}
    provider = Provider(log, set(plan.get("fail_starts", [])))
    real_runner = pipeline.RealtimeRunner

    if "hang_up" in plan:
        provider.local = LocalProvider(log, plan["hang_up"])

    def runner(agent: Any) -> Any:
        bare = agent.clone(tools=[], mcp_servers=[])
        if provider.local is None:
            return real_runner(bare, model=provider.model())
        made = real_runner(bare)  # the SDK's own websocket client
        start = made.run

        async def run() -> Any:
            return await start(model_config={"url": provider.local.url, "api_key": "not-a-key"})

        made.run = run
        return made

    async def no_preconnect(agent: Any) -> None:
        return None

    pipeline.RealtimeRunner = runner
    pipeline.preconnect_mcp_servers = no_preconnect
    asyncio.run(asyncio.wait_for(drive(plan, app, routes.bridge, mint, provider, log), 60))
    print(json.dumps(log))


if __name__ == "__main__":
    main()
