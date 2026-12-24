"""The release scheduler: one total order over everything the harness controls.

Two sorts of item exist. *Internal* items only change the simulated world
(a frame finishing capture, a block starting to play). *External* items touch the
code under test (a message arriving, a timer firing, a gate opening). At each
instant all internal items run first, then every external item that is legal now
forms one choice set. One is released, the program runs until it blocks, and the
set is rebuilt, so consequences created at the same instant can compete too.

Messages on one stream leave in commit order. A later message can be held behind
an earlier one, but can never overtake it. The one exception is explicit: two events
the *provider* creates at the same instant have no natural order, so they may race,
except inside one tie group (the chunks of a single reply never swap).
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Sequence
from typing import Any

from agentsim.runtime.randomness import Stream
from agentsim.wire import digest


class ScheduleError(RuntimeError):
    """The case asked for something illegal, or a replay met a different choice set."""


class Item:
    __slots__ = (
        "commit",
        "done",
        "internal",
        "key",
        "kind",
        "ordinal",
        "run",
        "stream",
        "t_us",
        "tie_group",
    )

    def __init__(
        self,
        key: str,
        kind: str,
        t_us: int,
        run: Callable[[], None],
        *,
        internal: bool,
        stream: str | None,
        commit: tuple[int, int],
        ordinal: int,
        tie_group: str | None,
    ) -> None:
        self.key = key
        self.kind = kind
        self.t_us = t_us
        self.run = run
        self.internal = internal
        self.stream = stream
        self.commit = commit
        self.ordinal = ordinal
        self.tie_group = tie_group
        self.done = False

    def follows(self, other: Item) -> bool:
        """True when ``other`` was committed earlier on this stream and must go first."""
        if other.commit >= self.commit:
            return False
        races = self.tie_group is not None and other.tie_group is not None
        return not (races and other.commit[0] == self.commit[0] and other.tie_group != self.tie_group)


class ChoiceTape:
    """Resolves ties and records every decision.

    Generation mode consumes the case's own integers, then a named stream. Replay
    mode takes the recorded key and refuses any difference in the choice set.
    """

    def __init__(
        self, draws: Sequence[int], fallback: Stream, recorded: Sequence[dict[str, Any]] | None = None
    ) -> None:
        self._draws = list(draws)
        self._fallback = fallback
        self._recorded = list(recorded) if recorded is not None else None
        self._seen: dict[str, int] = {}
        self.log: list[dict[str, Any]] = []

    def choose(self, site: str, keys: Sequence[str]) -> int:
        occurrence = self._seen.get(site, 0)
        self._seen[site] = occurrence + 1
        domain_hash = digest(list(keys))[:16]
        position = len(self.log)
        if self._recorded is not None:
            if position >= len(self._recorded):
                raise ScheduleError(f"replay reached an unrecorded choice at {site}#{occurrence}")
            want = self._recorded[position]
            if (want["site"], want["occurrence"], want["domain_hash"]) != (site, occurrence, domain_hash):
                raise ScheduleError(f"replay choice {position} has a different domain at {site}#{occurrence}")
            draw, reason = int(want["raw_draw"]), "replay"
            index = list(keys).index(want["selected_key"])
        elif position < len(self._draws):
            draw, reason = self._draws[position], "tape"
            index = draw % len(keys)
        else:
            draw, reason = self._fallback.below(1 << 32), "stream"
            index = draw % len(keys)
        self.log.append(
            {
                "site": site,
                "occurrence": occurrence,
                "domain_hash": domain_hash,
                "available_keys": list(keys),
                "selected_key": keys[index],
                "raw_draw": draw,
                "reason": reason if reason != "replay" else self._recorded[position]["reason"],  # type: ignore[index]
            }
        )
        return index

    def finished(self) -> bool:
        return self._recorded is None or len(self.log) == len(self._recorded)


class Scheduler:
    def __init__(self, now: Callable[[], int], tape: ChoiceTape) -> None:
        self._now = now
        self._tape = tape
        self._heap: list[tuple[int, int, int, Item]] = []
        self._streams: dict[str, list[Item]] = {}
        self._ordinal = 0
        self._waiting: dict[str, list[Pending]] = {}
        self._seen: dict[str, int] = {}
        self.unreleased: dict[str, Pending] = {}
        self.released = 0

    # -- adding work -------------------------------------------------------

    def add(
        self,
        key: str,
        kind: str,
        t_us: int,
        run: Callable[[], None],
        *,
        internal: bool = False,
        stream: str | None = None,
        commit_us: int | None = None,
        tie_group: str | None = None,
    ) -> Item:
        """Queue an item. Same-instant commits from different tie groups may race each other."""
        now = self._now()
        if t_us < now:
            raise ScheduleError(f"{key} would be released in the past ({t_us} < {now})")
        self._ordinal += 1
        item = Item(
            key,
            kind,
            t_us,
            run,
            internal=internal,
            stream=stream,
            commit=(now if commit_us is None else commit_us, self._ordinal),
            ordinal=self._ordinal,
            tie_group=tie_group,
        )
        if stream is not None:
            self._streams.setdefault(stream, []).append(item)
        heapq.heappush(self._heap, (t_us, 0 if internal else 1, item.ordinal, item))
        return item

    def cancel(self, item: Item) -> None:
        item.done = True
        if item.stream is not None:
            self._streams[item.stream].remove(item)

    def wait(self, key: str, earliest_us: int, after: Sequence[Sequence[Any]], ready: Callable[[int], None]) -> None:
        """Call ``ready(t_us)`` once every anchor in ``after`` has been observed."""
        pending = Pending(key, earliest_us, ready)
        self.unreleased[key] = pending
        for anchor, offset in after:
            seen = self._seen.get(anchor)
            if seen is not None:
                pending.t_us = max(pending.t_us, seen + int(offset))
            else:
                pending.missing[anchor] = int(offset)
                self._waiting.setdefault(anchor, []).append(pending)
        if not pending.missing:
            self._resolve(pending)

    def _resolve(self, pending: Pending) -> None:
        self.unreleased.pop(pending.key, None)
        pending.ready(max(pending.t_us, self._now()))

    def observe(self, anchor: str) -> None:
        """First occurrence of an anchor. Later occurrences do not move it."""
        if anchor in self._seen:
            return
        now = self._now()
        self._seen[anchor] = now
        for pending in self._waiting.pop(anchor, []):
            pending.t_us = max(pending.t_us, now + pending.missing.pop(anchor))
            if not pending.missing:
                self._resolve(pending)

    def seen(self, anchor: str) -> int | None:
        return self._seen.get(anchor)

    # -- taking work -------------------------------------------------------

    def _drop_done(self) -> None:
        while self._heap and self._heap[0][3].done:
            heapq.heappop(self._heap)

    def next_time(self) -> int | None:
        self._drop_done()
        return self._heap[0][0] if self._heap else None

    def pop_internal(self, t_us: int) -> Item | None:
        self._drop_done()
        if self._heap and self._heap[0][0] == t_us and self._heap[0][1] == 0:
            item = heapq.heappop(self._heap)[3]
            item.done = True
            return item
        return None

    def enabled(self, t_us: int) -> list[Item]:
        """External items that may legally be released at ``t_us``, in stable order."""
        due: list[Item] = []
        while self._heap and self._heap[0][0] == t_us:
            entry = heapq.heappop(self._heap)
            if not entry[3].done:
                due.append(entry[3])
        enabled: list[Item] = []
        for item in due:
            if item.stream is None:
                enabled.append(item)
                continue
            blocker_time = -1
            for other in self._streams[item.stream]:
                if other is not item and item.follows(other):
                    blocker_time = max(blocker_time, other.t_us)
            if blocker_time < 0:
                enabled.append(item)
            elif blocker_time > t_us:
                item.t_us = blocker_time  # held behind an earlier message
        for item in due:
            heapq.heappush(self._heap, (item.t_us, 1, item.ordinal, item))
        return enabled

    def choose(self, enabled: Sequence[Item]) -> Item:
        if len(enabled) == 1:
            item = enabled[0]
        else:
            item = enabled[self._tape.choose("tie", [e.key for e in enabled])]
        item.done = True
        if item.stream is not None:
            self._streams[item.stream].remove(item)
        self.released += 1
        return item


class Pending:
    __slots__ = ("key", "missing", "ready", "t_us")

    def __init__(self, key: str, earliest_us: int, ready: Callable[[int], None]) -> None:
        self.key = key
        self.t_us = earliest_us
        self.missing: dict[str, int] = {}
        self.ready = ready
