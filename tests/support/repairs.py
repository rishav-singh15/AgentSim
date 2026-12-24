"""Four small behaviour changes that make the reviewed failures go away.

These are not patches. Like the labelled faults, each is an independently written wrapper
around one bridge instance, and no upstream source is copied or edited. They exist to test
the review itself: if the stated cause is right, removing only that cause must remove the
failure and leave everything else alone. Runs with a repair are never counted as upstream.
"""

from __future__ import annotations

from typing import Any


class Repair:
    name = "P0"

    def install(self, run: Any) -> None:
        self.run = run
        self._said = False
        self.apply(run, run.bridge)

    def active(self) -> None:
        """Noted once per case, the first time behaviour differs from upstream."""
        if not self._said:
            self._said = True
            what = {"what": "repair", "name": self.name}
            self.run.record("mutant.active", "world", what, task=self.run.task_name())

    def apply(self, run: Any, bridge: Any) -> None:
        raise NotImplementedError


class KeepTheBooks(Repair):
    """P1: staged audio and the tool counter are kept up to date while control is away."""

    name = "P1"

    def apply(self, run: Any, bridge: Any) -> None:
        inner = run.target.pipeline.serialize_session_event
        bot = run.bot

        async def serialize(event: Any) -> Any:
            payload = await inner(event)
            ws = bridge.control_ws.get(bot)
            if ws is not None and ws.client_state.name == "CONNECTED":
                return payload
            kind = payload.get("type")
            depth = bridge._meeting_tool_depth
            if kind in ("audio_interrupted", "audio_end", "tool_start", "tool_end") and bridge._meeting_out_buf.pop(
                bot, None
            ):
                self.active()
            if kind == "tool_start":
                self.active()
                depth[bot] = depth.get(bot, 0) + 1
            elif kind == "tool_end" and bot in depth:
                self.active()
                if depth[bot] <= 1:
                    del depth[bot]
                else:
                    depth[bot] -= 1
            return payload

        run.target.bind(serialize_session_event=serialize)


class ReleaseTheSocket(Repair):
    """P2: a socket whose session could not start is taken out of the registry again."""

    name = "P2"

    def apply(self, run: Any, bridge: Any) -> None:
        def guard(original: Any, registry: dict[str, Any]) -> Any:
            async def bind(bot_id: str, ws: Any) -> bool:
                try:
                    return bool(await original(bot_id, ws))
                except BaseException:
                    if registry.get(bot_id) is ws:
                        self.active()
                        del registry[bot_id]
                    raise

            return bind

        bridge.bind_control = guard(bridge.bind_control, bridge.control_ws)
        bridge.bind_audio_channel = guard(bridge.bind_audio_channel, bridge.audio_ws)


class StopThePump(Repair):
    """P3: closing a session first stops the task that forwards its events."""

    name = "P3"

    def apply(self, run: Any, bridge: Any) -> None:
        import asyncio

        pumps: dict[int, Any] = {}
        pump = bridge._pump_model_events
        original = bridge.close_session

        async def _pump_model_events(bot_id: str, gen: int) -> None:
            pumps[gen] = asyncio.current_task()
            await pump(bot_id, gen)

        async def close(bot_id: str) -> None:
            task = pumps.get(bridge._pump_generation.get(bot_id, 0))
            if task is not None and task is not asyncio.current_task() and not task.done():
                self.active()
                task.cancel()
            await original(bot_id)

        _pump_model_events.__qualname__ = "RealtimeMeetingBridge._pump_model_events"
        bridge._pump_model_events = _pump_model_events
        bridge.close_session = close


class KnowAClosedConnection(Repair):
    """P4: any closed-connection error counts as a dead session, whatever its code."""

    name = "P4"

    def apply(self, run: Any, bridge: Any) -> None:
        from websockets.exceptions import ConnectionClosed

        original = bridge._is_dead_session_error

        def dead(err: Exception) -> bool:
            known = bool(original(err))
            if not known and isinstance(err, ConnectionClosed):
                self.active()
                return True
            return known

        bridge._is_dead_session_error = dead


class AllFour(Repair):
    name = "all"

    def apply(self, run: Any, bridge: Any) -> None:
        for part in (KeepTheBooks, ReleaseTheSocket, StopThePump, KnowAClosedConnection):
            part().install(run)


CATALOG = {cls.name: cls for cls in (KeepTheBooks, ReleaseTheSocket, StopThePump, KnowAClosedConnection, AllFour)}


def build(name: str) -> Repair:
    return CATALOG[name]()
