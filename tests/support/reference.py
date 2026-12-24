"""Hand-built traces and an independent playback queue, for checking the checkers.

``Script`` writes the records a very small agent would leave behind, so a monitor can be
tested against a history whose right answer was worked out on paper. ``reference_queue``
is a third, deliberately naive implementation of the playback rules: it plays one tick
bucket at a time.
"""

from __future__ import annotations

from typing import Any

from agentsim.world.compiler import default_settings

MS = 1000
TICK = 12


def case(**settings: Any) -> dict[str, Any]:
    base = default_settings()
    base["budgets"] = dict(base["budgets"])
    base["peer"] = dict(base["peer"])
    for key, value in settings.items():
        if key in base["peer"]:
            base["peer"][key] = value
        else:
            base[key] = value
    return {
        "settings": base,
        "media": {
            "items": {
                "X": {"band": 0, "response": "r1", "turn": 0, "gen": 1, "samples": 1, "viable": False},
                "Y": {"band": 1, "response": "r2", "turn": 1, "gen": 1, "samples": 1, "viable": True},
                "W": {"band": 2, "response": "r3", "turn": 1, "gen": 2, "samples": 1, "viable": True},
            },
            "speakers": {
                "h1": {"band": 0, "id": "p-1", "name": "Meera Shah", "role": "human"},
                "h2": {"band": 1, "id": "p-2", "name": "Omar Diaz", "role": "human"},
                "h3": {"band": 2, "id": "p-3", "name": "Priya Nair", "role": "human"},
                "bot": {"band": 3, "id": "p-0", "name": "Meetstream Agent", "role": "self"},
            },
            "utterances": {
                "u1": {"speaker": "h1", "turn": 1, "intent": "interrupt"},
                "u1b": {"speaker": "h2", "turn": 1, "intent": "interrupt"},
                "back": {"speaker": "h1", "turn": 1, "intent": "backchannel"},
                "u3": {"speaker": "h3", "turn": 1, "intent": "interrupt"},
                "echo": {"speaker": "bot", "turn": 1, "intent": "echo"},
            },
        },
        "assertions": {"rules": [], "goal": []},
    }


class Script:
    """Writes trace rows by hand. Times are in milliseconds."""

    def __init__(self) -> None:
        self.rows: list[list[Any]] = []
        self.t = 0
        self.msg = 0
        self.buffers: dict[int, int] = {}
        self.buf = 1

    def at(self, ms: float) -> Script:
        self.t = round(ms * MS)
        return self

    def add(self, kind: str, payload: dict[str, Any] | None = None, **f: Any) -> int:
        i = len(self.rows) + 1
        self.rows.append(
            [
                i, self.t, 1, kind, f.get("origin", "bridge"), "b1", f.get("gen", 1), f.get("channel"), f.get("epoch"),
                f.get("direction"), None, [p for p in f.get("parents", []) if p], f.get("task"), f.get("item"),
                f.get("decision"), payload or {},
            ]
        )  # fmt: skip
        return i

    # -- the usual opening -----------------------------------------------------------

    def call(self) -> Script:
        self.add("meeting.admit", origin="platform")
        for channel in ("control", "audio"):
            self.add("socket.open", channel=channel, epoch=1, origin="platform")
            self.add("socket.text", {"command": "ready", "unread": False}, channel=channel, epoch=1, origin="platform")
            self.add("socket.bind", {"result": "bound", "error": None, "holder_before": None}, channel=channel, epoch=1)
        self.add("session.start", {"attempt": 1}, origin="sdk")
        self.add("task.spawn", {"role": "pump", "gen": 1}, task="pump-1")
        return self

    # -- one reply chunk, from the provider to the staging buffer -------------------------

    def chunk(self, item: str, samples: int, *, start: int = 0, late: bool = False, gen: int = 1) -> int:
        emit = self.add(
            "model.emit", {"type": "audio", "item": item, "start": start, "samples": samples, "late": late},
            item=item, origin="model", gen=gen,
        )  # fmt: skip
        q = self.add(
            "sdk.enqueue", {"type": "audio", "samples": samples}, item=item, parents=[emit], origin="sdk", gen=gen
        )
        h = self.consume("audio", item, q, gen=gen)
        before = self.buffers.get(self.buf, 0)
        self.buffers[self.buf] = before + samples * 2
        self.add(
            "buffer.append",
            {"buf": self.buf, "bytes": samples * 2, "before": before, "after": before + samples * 2},
            parents=[h], task=f"pump-{gen}", gen=gen,
        )  # fmt: skip
        return h

    def consume(
        self, what: str, item: str | None, q: int, *, control: bool = True, depth: int = 0, gen: int = 1
    ) -> int:
        return self.add(
            "bridge.consume",
            {"type": what, "control_open": control, "depth": depth, "staged": self.buffers.get(self.buf, 0)},
            item=item, parents=[q], task=f"pump-{gen}", gen=gen,
        )  # fmt: skip

    def send(self, h: int, content: list[tuple[str, int]], *, how: str = "remove", epoch: int = 1, gen: int = 1) -> int:
        """Take audio out of the buffer and send it. ``content`` is in 48 kHz samples."""
        n = sum(c for _, c in content)
        before = self.buffers[self.buf]
        after = before - n if how == "remove" else 0
        self.buffers[self.buf] = after
        self.add(
            f"buffer.{how}", {"buf": self.buf, "bytes": before - after, "before": before, "after": after},
            parents=[h], task=f"pump-{gen}", gen=gen,
        )  # fmt: skip
        return self.command(h, "sendaudio", content, epoch=epoch, gen=gen)

    def command(
        self, h: int, name: str, content: list[tuple[str, int]] | None = None, *, epoch: int = 1, gen: int = 1
    ) -> int:
        helper = self.add(
            "helper.call", {"command": name}, parents=[h], channel="control", epoch=epoch, task=f"pump-{gen}", gen=gen
        )
        self.msg += 1
        payload: dict[str, Any] = {"msg": self.msg, "command": name}
        if content is not None:
            payload |= {
                "samples": sum(c for _, c in content),
                "sample_rate": 48000,
                "content": [[label, count, 0] for label, count in content],
            }
        attempt = self.add(
            "send.attempt", payload, parents=[helper], channel="control", epoch=epoch, task=f"pump-{gen}", gen=None
        )
        self.add(
            "send.return", {"msg": self.msg}, parents=[attempt], channel="control", epoch=epoch, origin="peer", gen=None
        )
        return self.msg

    # -- the platform side ----------------------------------------------------------------

    def deliver(self, msg: int, command: str = "sendaudio") -> int:
        attempt = next(r[0] for r in self.rows if r[3] == "send.attempt" and r[15]["msg"] == msg)
        return self.add(
            "peer.deliver", {"msg": msg, "command": command}, parents=[attempt], channel="control", epoch=1,
            origin="platform",
        )  # fmt: skip

    def queued(self, msg: int, samples: int, start_ms: float) -> None:
        start = round(start_ms * MS) * TICK
        self.add(
            "queue.add",
            {"msg": msg, "samples": samples, "hz": 48000, "start_ticks": start, "end_ticks": start + samples * 250},
            origin="platform",
        )

    def played(self, msg: int, start_ms: float, samples: int, of: int) -> None:
        start = round(start_ms * MS) * TICK
        self.add(
            "render.span",
            {"msg": msg, "samples": samples, "of": of, "start_ticks": start, "end_ticks": start + samples * 250,
             "reason": "end"},
            origin="platform",
        )  # fmt: skip

    def cleared(self, msg: int, dropped: list[int] | None = None) -> int:
        return self.add(
            "queue.clear",
            {"msg": msg, "reason": "clear", "blocks_dropped": len(dropped or []), "samples_dropped": 0,
             "cut_ticks": self.t * TICK, "msgs_dropped": dropped or []},
            origin="platform",
        )  # fmt: skip

    # -- participants --------------------------------------------------------------------------

    def speak(self, utt: str, intent: str = "interrupt") -> int:
        return self.add("speech.begin", {"utt": utt, "speaker": "h1", "intent": intent, "turn": 1}, origin="world")

    def hush(self, utt: str) -> int:
        return self.add("speech.end", {"utt": utt}, origin="world")

    def heard(self, utt: str, wire: str = "01", *, reaches_model: bool = True, name: str = "Meera Shah") -> None:
        frame = self.add(
            "pcm.receive",
            {"utt": utt, "speaker": "h1", "name": name, "frame": "f", "samples": 960, "hz": 48000, "format": wire,
             "unread": False},
            channel="audio", epoch=1, origin="platform",
        )  # fmt: skip
        if reaches_model:
            self.add("model.input", {"samples": 480, "content": [], "utt": utt, "frame": "f"}, parents=[frame])

    def hang_up(self, mode: str) -> int:
        """The provider closes: ``ok`` is code 1000, ``away`` 1001, ``error`` no close frame."""
        return self.add("model.lost", {"mode": mode}, origin="model")

    def replaced(self) -> None:
        self.add("session.exit_begin", origin="sdk")
        self.add("session.exit", origin="sdk")
        self.add("session.start", {"attempt": 2}, origin="sdk", gen=2)

    def noticed(self, utt: str, item: str) -> int:
        """The provider notices speech and the SDK queues the interruption. Returns the queue record."""
        seen = self.add("model.recognize", {"utt": utt, "mode": "closed"}, origin="model")
        emit = self.add(
            "model.emit", {"type": "audio_interrupted", "item": item}, item=item, parents=[seen], origin="model"
        )
        return self.add("sdk.enqueue", {"type": "audio_interrupted"}, item=item, parents=[emit], origin="sdk")

    def discard(self, h: int) -> None:
        held = self.buffers.get(self.buf, 0)
        if held:
            self.add(
                "buffer.drop", {"buf": self.buf, "bytes": held, "before": held, "after": 0}, parents=[h], task="pump-1"
            )
        self.buf += 1

    def end(self, termination: str = "complete", **registry: Any) -> list[list[Any]]:
        self.add(
            "registry",
            {"control": None, "audio": None, "session": None, "contexts": 0, "staged": 0, "depth": 0} | registry,
        )
        self.add(
            "run.end",
            {"termination": termination, "unreleased": [], "suppressed": [], "unknown_tasks": []},
            origin="world",
        )
        return self.rows


def reference_queue(
    commands: list[tuple[int, str, int]], *, gated: bool, start_buffer_us: int = 0, commit_us: int = 0
) -> dict[int, tuple[int, int]]:
    """Played interval of each block, found by stepping one 48 kHz sample at a time.

    ``commands`` holds (time in microseconds, "audio" or "clear" or "resume", samples).
    Slow and literal on purpose.
    """
    tps = 250
    pending = sorted(enumerate(commands), key=lambda c: (c[1][0], c[0]))
    queue: list[list[int]] = []  # block id, samples left, earliest start tick
    played: dict[int, list[int]] = {}
    held = False
    now = 0
    playing_until = 0
    committed: list[int] = []
    while pending or queue:
        while pending and pending[0][1][0] * TICK <= now:
            index, (at, what, samples) = pending.pop(0)
            tick = at * TICK
            if what == "audio":
                if not held and samples:
                    idle = not queue and playing_until <= tick
                    queue.append([index, samples, tick + start_buffer_us * TICK if idle else 0])
            elif what == "resume":
                held = False
            else:
                held = held or gated
                if queue and queue[0][0] in played:
                    committed = [queue[0][0], tick + commit_us * TICK]
                    queue = [queue[0]]
                    block = queue[0]
                    limit = committed[1]
                    while block[1] and playing_until < limit:
                        played[block[0]][1] = playing_until + tps
                        playing_until += tps
                        block[1] -= 1
                    playing_until = max(tick, min(playing_until, limit))
                else:
                    playing_until = tick
                queue = []
        if queue:
            block = queue[0]
            start = max(playing_until, block[2])
            next_command = pending[0][1][0] * TICK if pending else None
            if next_command is not None and start >= next_command:
                now = next_command
                continue
            if block[0] not in played:
                played[block[0]] = [start, start]
            played[block[0]][1] = start + tps
            playing_until = start + tps
            block[1] -= 1
            now = max(now, start)
            if not block[1]:
                queue.pop(0)
        elif pending:
            now = pending[0][1][0] * TICK
    return {k: (a, b) for k, (a, b) in played.items() if b > a}
