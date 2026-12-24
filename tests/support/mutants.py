"""Eight deliberately broken variants, used only to check that the monitors can see faults.

Each one is an independently written transform at the bridge's boundary: it wraps a bound
method or an outbound helper of one bridge instance. No upstream source is copied or
edited. Every transform records ``mutant.active`` the first time it changes behaviour, and
nothing outside the worker tells a monitor which one is loaded.

The worker loads this file only for a built-in name, and only if its digest matches the
one the controller computed.
"""

from __future__ import annotations

from typing import Any


class Mutant:
    name = "M00"

    def __init__(self) -> None:
        self.run: Any = None

    def active(self, **detail: Any) -> None:
        self.run.record("mutant.active", "world", {"what": "transform", **detail}, task=self.run.task_name())

    def install(self, run: Any) -> None:
        self.run = run
        self.apply(run, run.bridge)

    def apply(self, run: Any, bridge: Any) -> None:
        raise NotImplementedError

    def noticed(self) -> bool:
        """True while the pump is handling an interruption rather than a tool start."""
        i = self.run.observer._consumed.get(self.run.task_name(), 0)
        return bool(i) and self.run.trace.rows[i - 1][15].get("type") == "audio_interrupted"

    def staged_before(self) -> int:
        i = self.run.observer._consumed.get(self.run.task_name(), 0)
        return int(self.run.trace.rows[i - 1][15].get("staged", 0)) if i else 0


class SilentPartialClear(Mutant):
    """M01: no clear is sent when the interruption finds a partial block staged."""

    name = "M01"

    def apply(self, run: Any, bridge: Any) -> None:
        original = run.call_clear

        async def clear(ws: Any, bot_id: str) -> None:
            if self.noticed() and self.staged_before():
                self.active()
                return
            await original(ws, bot_id)

        run.call_clear = clear


class ResurrectedTail(Mutant):
    """M02: the tail staged at an interruption is put back in front of the next reply."""

    name = "M02"

    def apply(self, run: Any, bridge: Any) -> None:
        saved: dict[str, bytes] = {}
        buffers = bridge._meeting_out_buf
        pop = buffers.pop
        original = bridge._buffer_and_send_meeting_audio

        def keep(key: str, *default: Any) -> Any:
            held = buffers.get(key)
            if held and self.noticed():
                saved[key] = bytes(held)
            return pop(key, *default)

        async def send(bot_id: str, ws: Any, pcm: bytes) -> None:
            tail = saved.pop(bot_id, b"")
            if tail:
                self.active(samples=len(tail) // 2)
                await run.target.pipeline.send_pcm_to_meeting(ws, bot_id, encode(run, tail), sample_rate=48000)
            await original(bot_id, ws, pcm)

        buffers.pop = keep
        bridge._buffer_and_send_meeting_audio = send


class LateClear(Mutant):
    """M03: with two or more blocks already sent, the clear waits one more pacing interval."""

    name = "M03"

    def apply(self, run: Any, bridge: Any) -> None:
        import asyncio

        original = run.call_clear
        sent = {"blocks": 0}
        pcm = run.call_pcm

        async def count(ws: Any, bot_id: str, pcm_b64: str, *, sample_rate: int) -> None:
            sent["blocks"] += 1
            await pcm(ws, bot_id, pcm_b64, sample_rate=sample_rate)

        async def clear(ws: Any, bot_id: str) -> None:
            if self.noticed() and sent["blocks"] >= 2:
                self.active()
                await asyncio.sleep(max(0.15, 2 * bridge._audio.sendaudio_pace_seconds))
            await original(ws, bot_id)

        run.call_pcm = count
        run.call_clear = clear


class ReplayedBlock(Mutant):
    """M04: the last block of the interrupted reply is sent again after the clear."""

    name = "M04"

    def apply(self, run: Any, bridge: Any) -> None:
        last: dict[str, Any] = {}
        pcm = run.call_pcm
        original = run.call_clear

        async def remember(ws: Any, bot_id: str, pcm_b64: str, *, sample_rate: int) -> None:
            last[bot_id] = (pcm_b64, sample_rate)
            await pcm(ws, bot_id, pcm_b64, sample_rate=sample_rate)

        async def clear(ws: Any, bot_id: str) -> None:
            await original(ws, bot_id)
            if self.noticed() and bot_id in last:
                block, rate = last.pop(bot_id)
                self.active()
                await run.target.pipeline.send_pcm_to_meeting(ws, bot_id, block, sample_rate=rate)

        run.call_pcm = remember
        run.call_clear = clear


class ForgetfulUnbind(Mutant):
    """M05: a stale socket's clean-up removes whichever control socket is registered."""

    name = "M05"

    def apply(self, run: Any, bridge: Any) -> None:
        original = bridge.bind_control

        async def bind(bot_id: str, ws: Any) -> bool:
            bound = bool(await original(bot_id, ws))
            epoch = run.peer_fields(ws).get("epoch") or 1
            old = run.peers.get(("control", epoch - 1))
            if bound and old is not None:
                # The old handler's clean-up arrives late, and here nothing checks the socket's identity.
                await bridge.unbind_control(bot_id, old.ws)
                self.active()
                bridge.control_ws.pop(bot_id, None)
            return bound

        bridge.bind_control = bind


class SkippedExit(Mutant):
    """M06: after a control-first hang-up during a reply, the session context is never left."""

    name = "M06"

    def apply(self, run: Any, bridge: Any) -> None:
        original = bridge.close_session

        async def close(bot_id: str) -> None:
            control = run.peers.get(("control", 1))
            speaking = any(m.first_audio_us and not m.done_items for m in run.models.values())
            if control is not None and control.gone and speaking and bot_id in bridge.session_contexts:
                self.active()
                bridge.session_contexts.pop(bot_id, None)
                bridge.sessions.pop(bot_id, None)
                return
            await original(bot_id)

        bridge.close_session = close


class UnguardedPump(Mutant):
    """M07: a pump closes the current session on exit without checking whose it is."""

    name = "M07"

    def apply(self, run: Any, bridge: Any) -> None:
        original = bridge._pump_model_events

        async def _pump_model_events(bot_id: str, gen: int) -> None:
            await original(bot_id, gen)
            if bridge._pump_generation.get(bot_id) != gen and bot_id in bridge.sessions:
                self.active(pump=gen)
                await bridge.close_session(bot_id)

        _pump_model_events.__qualname__ = "RealtimeMeetingBridge._pump_model_events"
        bridge._pump_model_events = _pump_model_events


class PosthumousSend(Mutant):
    """M08: closing a session with audio staged sends that audio on the surviving socket."""

    name = "M08"

    def apply(self, run: Any, bridge: Any) -> None:
        original = bridge.close_session

        async def close(bot_id: str) -> None:
            held = bridge._meeting_out_buf.get(bot_id)
            tail = bytes(held) if held else b""
            ws = bridge.control_ws.get(bot_id)
            pump = run.tasks.find("pump")
            await original(bot_id)
            if tail and ws is not None and pump is not None:

                async def late() -> None:
                    self.active(samples=len(tail) // 2)
                    await run.target.pipeline.send_pcm_to_meeting(ws, bot_id, encode(run, tail), sample_rate=48000)

                run.tasks.spawn(late(), "pump", gen=pump.detail["gen"])

        bridge.close_session = close


def encode(run: Any, pcm: bytes) -> str:
    import base64

    return base64.b64encode(run.target.audio.resample_pcm16(pcm, 24000, 48000)).decode("ascii")


CATALOG = {
    cls.name: cls
    for cls in (
        SilentPartialClear,
        ResurrectedTail,
        LateClear,
        ReplayedBlock,
        ForgetfulUnbind,
        SkippedExit,
        UnguardedPump,
        PosthumousSend,
    )
}


def build(name: str) -> Mutant:
    return CATALOG[name]()
