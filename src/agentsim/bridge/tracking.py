"""Profile T: the SDK's own playback estimate and truncate request, exercised offline.

The real ``OpenAIRealtimeWebSocketModel`` handles validated beta-protocol events. Only its
socket and its two ``datetime`` references are replaced. What it *asks* the provider to
keep is therefore the pinned SDK's real answer; what a provider would do with that request
is not observed here.
"""

from __future__ import annotations

import base64
import datetime as real_datetime
import json
from typing import Any

import agents.realtime._default_tracker as tracker_module
import agents.realtime.openai_realtime as openai_module
from agents.realtime.model_events import (
    RealtimeModelAudioDoneEvent,
    RealtimeModelAudioEvent,
    RealtimeModelAudioInterruptedEvent,
    RealtimeModelToolCallEvent,
)
from agents.realtime.model_inputs import RealtimeModelSendAudio, RealtimeModelSendInterrupt

from agentsim.bridge.model import ScriptedModel
from agentsim.world.pcm import item_pcm

_EPOCH = real_datetime.datetime(2026, 1, 1)


def _virtual_datetime(run: Any) -> type:
    class VirtualDatetime(real_datetime.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return _EPOCH + real_datetime.timedelta(microseconds=run.now_us())

    return VirtualDatetime


class _CapturedSocket:
    """Takes the client messages the SDK would have put on the wire."""

    def __init__(self, outer: TrackedModel) -> None:
        self._outer = outer

    async def send(self, text: str) -> None:
        self._outer.client_message(json.loads(text))

    async def close(self) -> None:
        return None


class _Inner(openai_module.OpenAIRealtimeWebSocketModel):  # type: ignore[misc]
    def __init__(self, outer: TrackedModel) -> None:
        super().__init__()
        self._outer = outer
        self._websocket = _CapturedSocket(outer)

    async def _emit_event(self, event: Any) -> None:
        await self._outer.from_sdk(event)


class TrackedModel(ScriptedModel):
    def __init__(self, run: Any, attempt: int) -> None:
        super().__init__(run, attempt)
        clock = _virtual_datetime(run)
        tracker_module.datetime = clock  # type: ignore[attr-defined]
        openai_module.datetime = clock  # type: ignore[attr-defined]
        self._inner = _Inner(self)
        self._chunk: dict[str, Any] = {}
        self._cause: list[int] = []
        self._serial = 0

    def _event(self, kind: str, **fields: Any) -> dict[str, Any]:
        self._serial += 1
        return {"type": kind, "event_id": f"ev_{self._serial}", **fields}

    async def connect(self, options: Any) -> None:
        await super().connect(options)
        self._inner._tracing_config = None
        await self._inner._update_session_config(options.get("initial_model_settings", {}))
        await self._inner._handle_ws_event(
            self._event(
                "session.created",
                session={
                    "id": "sess_fixture",
                    "output_audio_format": "pcm16",
                    "input_audio_format": "pcm16",
                    "turn_detection": {
                        "type": "semantic_vad",
                        "interrupt_response": True,
                        "create_response": True,
                    },
                },
            )
        )

    async def close(self) -> None:
        await super().close()
        tracker_module.datetime = real_datetime.datetime  # type: ignore[attr-defined]
        openai_module.datetime = real_datetime.datetime  # type: ignore[attr-defined]

    def client_message(self, message: dict[str, Any]) -> None:
        run, task = self.run, self.run.task_name()
        kind = message["type"]
        if kind == "input_audio_buffer.append":
            run.model_input(self, base64.b64decode(message["audio"]), task)
        elif kind == "conversation.item.truncate":
            run.record(
                "model.command",
                "sdk",
                {
                    "type": "truncate",
                    "audio_end_ms": message["audio_end_ms"],
                    "content_index": message["content_index"],
                },
                generation=self.gen,
                parents=self._cause,
                task=task,
                item=message["item_id"],
            )
        else:
            run.record("model.command", "sdk", {"type": kind}, generation=self.gen, task=task)

    async def send_event(self, event: Any) -> None:
        if isinstance(event, RealtimeModelSendAudio):
            self._check_open(self.run.faults.ingest(self.gen))
            await self._inner.send_event(event)
        elif isinstance(event, RealtimeModelSendInterrupt):
            self._check_open(None)
            await self._inner.send_event(event)
        else:
            await super().send_event(event)

    async def from_sdk(self, event: Any) -> None:
        """Everything the real model emits, recorded and passed to the session."""
        if isinstance(event, RealtimeModelAudioEvent):
            await self._emit(event, "audio", {"item": event.item_id, **self._chunk}, self._cause)
        elif isinstance(event, RealtimeModelAudioInterruptedEvent):
            await self._emit(event, "audio_interrupted", {"item": event.item_id, "source": "sdk-tracker"}, self._cause)
        elif isinstance(event, RealtimeModelAudioDoneEvent):
            await self._emit(event, "audio_done", {"item": event.item_id, "cancelled": False}, self._cause)
        elif isinstance(event, RealtimeModelToolCallEvent):
            await self._emit(event, "function_call", {"call": event.call_id, "name": event.name}, self._cause)
        else:
            for listener in self.listeners:
                await listener.on_event(event)

    async def _handle(self, node: dict[str, Any]) -> None:
        kind, p = node["kind"], node["payload"]
        self._cause = list(node["parents"])
        if kind == "model.audio":
            info = self.run.items[p["item"]]
            self.first_audio_us.setdefault(p["item"], self.run.now_us())
            self._chunk = {"start": p["start"], "samples": p["samples"], "late": bool(p.get("late"))}
            await self._inner._handle_ws_event(
                self._event(
                    "response.audio.delta",
                    response_id=info["response"],
                    item_id=p["item"],
                    output_index=0,
                    content_index=0,
                    delta=base64.b64encode(item_pcm(info["band"], p["start"], p["samples"])).decode("ascii"),
                )
            )
        elif kind == "model.done":
            if p["item"] in self.first_audio_us and p["item"] not in self.done_items:
                self.done_items.add(p["item"])
                await self._inner._handle_ws_event(
                    self._event(
                        "response.audio.done",
                        response_id=self.run.items[p["item"]]["response"],
                        item_id=p["item"],
                        output_index=0,
                        content_index=0,
                    )
                )
        elif kind == "model.recognize":
            self._cause = [node["record"]]
            await self._inner._handle_ws_event(
                self._event("input_audio_buffer.speech_started", audio_start_ms=0, item_id=f"in_{p['utt']}")
            )
        else:
            await super()._handle(node)
