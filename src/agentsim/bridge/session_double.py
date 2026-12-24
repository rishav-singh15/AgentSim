"""B-lite: a small stand-in for the SDK session that yields the SDK's own event objects.

It exists as a fallback and as a differential check. The bridge, handlers, serializer and
outbound helpers are still the real ones; only the queueing inside ``RealtimeSession`` is
replaced, so B-lite results never support a claim about the SDK.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from agents.realtime.events import (
    RealtimeAudio,
    RealtimeAudioEnd,
    RealtimeAudioInterrupted,
    RealtimeToolEnd,
    RealtimeToolStart,
)
from agents.realtime.model_inputs import (
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendToolOutput,
)
from agents.tool_context import ToolContext


class LiteSession:
    def __init__(self, agent: Any, model: Any) -> None:
        self._agent = agent
        self._model = model
        self._event_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._closed = False
        self._failure: Exception | None = None

    async def __aenter__(self) -> LiteSession:
        self._model.add_listener(self)
        await self._model.connect({})
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self._model.remove_listener(self)
        await self._model.close()
        self._closed = True

    async def __aiter__(self) -> AsyncIterator[Any]:
        while not self._closed:
            if self._failure is not None:
                raise self._failure
            yield await self._event_queue.get()

    async def send_audio(self, audio: bytes, *, commit: bool = False) -> None:
        await self._model.send_event(RealtimeModelSendAudio(audio=audio, commit=commit))

    async def interrupt(self) -> None:
        await self._model.send_event(RealtimeModelSendInterrupt())

    async def on_event(self, event: Any) -> None:
        put = self._event_queue.put
        if event.type == "audio":
            await put(RealtimeAudio(audio=event, item_id=event.item_id, content_index=event.content_index, info=None))
        elif event.type == "audio_interrupted":
            await put(RealtimeAudioInterrupted(info=None, item_id=event.item_id, content_index=event.content_index))
        elif event.type == "audio_done":
            await put(RealtimeAudioEnd(info=None, item_id=event.item_id, content_index=event.content_index))
        elif event.type == "function_call":
            tool = next(t for t in self._agent.tools if t.name == event.name)
            await put(RealtimeToolStart(agent=self._agent, tool=tool, info=None))
            context = ToolContext(context=None, tool_name=event.name, tool_call_id=event.call_id)
            output = await tool.on_invoke_tool(context, event.arguments)
            await self._model.send_event(
                RealtimeModelSendToolOutput(tool_call=event, output=str(output), start_response=True)
            )
            await put(RealtimeToolEnd(agent=self._agent, tool=tool, output=output, info=None))
        elif event.type == "exception":
            self._failure = event.exception
            # The real session wakes its reader with the raw event before raising.
            await put(RealtimeAudioEnd(info=None, item_id="", content_index=0))


class LiteRunner:
    def __init__(self, agent: Any, model: Any) -> None:
        self._agent = agent
        self._model = model

    async def run(self) -> LiteSession:
        return LiteSession(self._agent, self._model)
