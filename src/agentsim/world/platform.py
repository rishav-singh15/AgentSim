"""A model of the meeting side: admission, one playback queue, clearing and acknowledgements.

This is a *model*. Its state comes only from messages that were delivered to it, never
from the bridge's private buffers, and every rule is either documented (with its source
in docs/architecture.md) or a named assumption in the case settings.

Playback is computed in 1/12 microsecond ticks so sample positions are exact integers.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from agentsim.wire import TICKS_PER_SECOND, TICKS_PER_US

GATED = frozenset({"zoom", "teams"})
PLATFORMS = ("meet", "zoom", "teams", "permissive")
ZOOM_RATES = frozenset({8000, 16000, 24000, 32000, 44100, 48000})


class World(Protocol):
    """What the platform needs from the run that owns it."""

    def now_us(self) -> int: ...

    def record(self, kind: str, origin: str, payload: dict[str, Any], **fields: Any) -> int: ...

    def internal(self, key: str, t_us: int, run: Callable[[], None]) -> None: ...

    def observe(self, anchor: str) -> None: ...

    def platform_text(self, body: dict[str, Any], label: str) -> None: ...


class Block:
    __slots__ = ("content", "end", "live", "msg", "n", "start", "started", "tps")

    def __init__(self, msg: int, n: int, tps: int, start: int, content: list[list[Any]]) -> None:
        self.msg = msg
        self.n = n
        self.tps = tps
        self.start = start
        self.end = start + n * tps
        self.content = content
        self.live = True
        self.started = False


def ceil_us(ticks: int) -> int:
    return -(-ticks // TICKS_PER_US)


def play_rate(platform: str, sample_rate: int) -> int:
    """Rate the platform plays a JSON ``sendaudio`` at."""
    if platform in ("meet", "permissive"):
        return 48000
    if platform == "zoom":
        return sample_rate if sample_rate in ZOOM_RATES else 48000
    return sample_rate


class Platform:
    def __init__(self, world: World, platform: str, cfg: dict[str, Any]) -> None:
        if platform not in PLATFORMS:
            raise ValueError(f"unknown platform {platform!r}")
        self._w = world
        self.kind = platform
        self.gated = platform in GATED
        self.start_buffer = int(cfg["start_buffer_us"]) * TICKS_PER_US
        self.clear_us = int(cfg["clear_us"])
        self.commit = int(cfg["commit_us"]) * TICKS_PER_US
        self.on_disconnect = str(cfg["on_disconnect"])
        self.admitted = False
        self.left = False
        self.held = False
        self.device_free = 0
        self.server_free_us = 0
        self.blocks: list[Block] = []
        self._anchored: set[str] = set()
        self._acks = 0

    # -- command intake ----------------------------------------------------

    def deliver(self, msg: int, body: dict[str, Any], meta: dict[str, Any], parent: int) -> None:
        """Handle one committed message, serially, after any clear still being processed."""
        now = self._w.now_us()
        if self.server_free_us > now:
            self._w.internal(
                f"platform.serial:{msg}", self.server_free_us, lambda: self._handle(msg, body, meta, parent)
            )
        else:
            self._handle(msg, body, meta, parent)

    def _handle(self, msg: int, body: dict[str, Any], meta: dict[str, Any], parent: int) -> None:
        command = body.get("command")
        if command not in ("sendaudio", "interrupt", "sendmsg", "resume_audio"):
            return
        if self.left:
            self._reject(msg, command, "left", meta, parent)
        elif not self.admitted:
            self._reject(msg, command, "not_admitted", meta, parent)
        elif command == "sendaudio":
            if self.held:
                self._reject(msg, command, "held", meta, parent)
            else:
                self._add(msg, meta, parent)
        elif command == "interrupt":
            if body.get("action") == "clear_audio_queue":
                self._clear(msg, parent)
        elif command == "resume_audio":
            self.held = False
            self._reply({"command": "resume_audio_ack", "resume_id": body.get("resume_id"), "success": True})

    def _reject(self, msg: int, command: str, reason: str, meta: dict[str, Any], parent: int) -> None:
        self._w.record(
            "peer.reject",
            "platform",
            {"msg": msg, "command": command, "reason": reason, "samples": meta.get("samples", 0)},
            parents=[parent],
        )

    def _reply(self, body: dict[str, Any]) -> None:
        self._acks += 1
        self._w.platform_text(body, f"ack{self._acks}")

    # -- playback ----------------------------------------------------------

    def _add(self, msg: int, meta: dict[str, Any], parent: int) -> None:
        now = self._w.now_us() * TICKS_PER_US
        n = int(meta["samples"])
        hz = play_rate(self.kind, int(meta["sample_rate"]))
        if n == 0 or TICKS_PER_SECOND % hz:
            self._reject(msg, "sendaudio", "empty" if n == 0 else "rate", meta, parent)
            return
        idle = self.device_free <= now
        start = now + self.start_buffer if idle else self.device_free
        block = Block(msg, n, TICKS_PER_SECOND // hz, start, meta["content"])
        self.device_free = block.end
        self.blocks.append(block)
        i = self._w.record(
            "queue.add",
            "platform",
            {"msg": msg, "samples": n, "hz": hz, "start_ticks": block.start, "end_ticks": block.end},
            parents=[parent],
        )
        self._w.internal(f"render.start:{msg}", ceil_us(block.start), lambda: self._start(block, i))
        self._w.internal(f"render.end:{msg}", ceil_us(block.end), lambda: self._finish(block, block.end, i))
        offset = 0
        for label, count, _pos in block.content:
            if label[0] not in "?~@" and label not in self._anchored:
                self._plan_onset(block, str(label), offset)
            offset += count

    def _plan_onset(self, block: Block, label: str, offset: int) -> None:
        at = ceil_us(block.start + offset * block.tps)
        self._w.internal(f"onset:{label}:{block.msg}", at, lambda: self._onset(block, label))

    def _onset(self, block: Block, label: str) -> None:
        if block.live and label not in self._anchored:
            self._anchored.add(label)
            self._w.observe(f"render.start:{label}")

    def _start(self, block: Block, parent: int) -> None:
        if block.live and not block.started:
            block.started = True
            self._w.record("render.start", "platform", {"msg": block.msg, "start_ticks": block.start}, parents=[parent])

    def _finish(self, block: Block, cut: int, parent: int, reason: str = "end") -> None:
        """Close a block's playback at ``cut``; a sample counts once its start is before the cut."""
        if not block.live:
            return
        block.live = False
        self.blocks.remove(block)
        end = min(block.end, cut)
        rendered = max(0, min(block.n, -(-(end - block.start) // block.tps)))
        self._w.record(
            "render.span",
            "platform",
            {
                "msg": block.msg,
                "samples": rendered,
                "of": block.n,
                "start_ticks": block.start,
                "end_ticks": block.start + rendered * block.tps,
                "reason": reason,
            },
            parents=[parent],
        )

    def _clear(self, msg: int, parent: int) -> None:
        if self.clear_us:
            effective = self._w.now_us() + self.clear_us
            self.server_free_us = effective
            self._w.internal(f"platform.clear:{msg}", effective, lambda: self._apply_clear(msg, parent))
        else:
            self._apply_clear(msg, parent)

    def _apply_clear(self, msg: int, parent: int) -> None:
        self._empty(msg, parent, "clear")
        if self.gated:
            self.held = True
        if self.kind in ("meet", "permissive"):
            self._reply({"command": "interrupt_ack"})

    def _empty(self, msg: int | None, parent: int, reason: str) -> None:
        now = self._w.now_us() * TICKS_PER_US
        playing = [b for b in self.blocks if b.start < now]
        queued = [b for b in self.blocks if b.start >= now]
        cut = now + self.commit
        dropped = sum(b.n for b in queued)
        free = now
        remaining = 0
        for block in playing:
            free = max(free, min(block.end, cut))
            shown = min(block.n, -(-(min(block.end, cut) - block.start) // block.tps))
            remaining += block.n - shown
        i = self._w.record(
            "queue.clear",
            "platform",
            {
                "msg": msg,
                "reason": reason,
                "blocks_dropped": len(queued),
                "samples_dropped": dropped + remaining,
                "cut_ticks": cut,
                "msgs_dropped": [b.msg for b in queued],
            },
            parents=[parent],
        )
        for block in playing:
            self._finish(block, cut, i, reason)
        for block in queued:
            block.live = False
            self.blocks.remove(block)
        self.device_free = free

    # -- meeting events ----------------------------------------------------

    def admit(self) -> None:
        self.admitted = True

    def control_lost(self, parent: int) -> None:
        if self.on_disconnect == "discard" and self.blocks:
            self._empty(None, parent, "disconnect")

    def leave(self, parent: int) -> None:
        if self.blocks:
            self._empty(None, parent, "leave")
        self.left = True

    def busy(self) -> bool:
        return bool(self.blocks)
