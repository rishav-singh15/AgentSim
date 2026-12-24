"""Append-only event log written while a case runs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agentsim.wire import EVENT_KINDS, trace_digest


class TraceFull(RuntimeError):
    """The case wrote more records than its bound allows."""


class TraceBuffer:
    """Assigns strictly increasing ids. Records are never edited after they are written."""

    def __init__(self, now: Callable[[], int], bot: str, limit: int) -> None:
        self._now = now
        self._bot = bot
        self._limit = limit
        self.rows: list[list[Any]] = []
        self.microstep = 0
        self.decision: str | None = None

    def add(
        self,
        kind: str,
        origin: str,
        payload: dict[str, Any] | None = None,
        *,
        parents: tuple[int, ...] | list[int] = (),
        generation: int | None = None,
        channel: str | None = None,
        epoch: int | None = None,
        direction: str | None = None,
        seq: int | None = None,
        task: str | None = None,
        item: str | None = None,
    ) -> int:
        if kind not in EVENT_KINDS:
            raise ValueError(f"unknown event kind {kind!r}")
        i = len(self.rows) + 1
        if i > self._limit:
            raise TraceFull(f"more than {self._limit} records")
        clean = [p for p in parents if p]
        self.rows.append(
            [
                i,
                self._now(),
                self.microstep,
                kind,
                origin,
                self._bot,
                generation,
                channel,
                epoch,
                direction,
                seq,
                clean,
                task,
                item,
                self.decision,
                payload if payload is not None else {},
            ]
        )
        return i

    def digest(self) -> str:
        return trace_digest(self.rows)
