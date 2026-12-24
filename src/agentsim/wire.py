"""Canonical JSON, bounded framing and the trace record layout.

Shared by the controller and the worker, so it uses the standard library only.
There is no pickle and no executable expression anywhere on the wire.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from typing import Any, BinaryIO, NamedTuple

SCHEMA_VERSION = 1
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_TIME_US = 60_000_000

#: Playback arithmetic runs on 1/12 microsecond ticks: every supported PCM rate
#: (8, 16, 24, 32, 48 kHz) and every integer microsecond is then an exact integer.
TICKS_PER_US = 12
TICKS_PER_SECOND = 12_000_000

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,95}$")


class WireError(ValueError):
    """A document or frame broke the wire contract."""


def safe_id(value: str) -> str:
    if not _ID.match(value):
        raise WireError(f"unsafe identifier: {value!r}")
    return value


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise WireError(f"duplicate key: {key!r}")
        out[key] = value
    return out


def _no_constant(name: str) -> Any:
    raise WireError(f"non-finite number: {name}")


def loads(data: bytes | str) -> Any:
    """Parse JSON, refusing duplicate keys and non-finite numbers."""
    return json.loads(data, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)


def canonical(obj: Any) -> bytes:
    """Sorted keys, compact separators, UTF-8, no non-finite numbers."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(obj: Any) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_frame(stream: BinaryIO, obj: Any) -> None:
    data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(data) > MAX_FRAME_BYTES:
        raise WireError(f"frame of {len(data)} bytes exceeds the limit")
    stream.write(struct.pack(">I", len(data)))
    stream.write(data)
    stream.flush()


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    chunks: list[bytes] = []
    left = n
    while left:
        chunk = stream.read(left)
        if not chunk:
            raise EOFError("stream closed mid-frame")
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def read_frame(stream: BinaryIO) -> Any:
    """Read one frame. The size is checked before anything is allocated for it."""
    head = stream.read(4)
    if not head:
        raise EOFError("stream closed")
    if len(head) < 4:
        head += _read_exact(stream, 4 - len(head))
    (size,) = struct.unpack(">I", head)
    if size > MAX_FRAME_BYTES:
        raise WireError(f"peer announced a frame of {size} bytes")
    return loads(_read_exact(stream, size))


class Event(NamedTuple):
    """One trace record. ``i`` is strictly increasing from 1; ``parents`` refer to earlier ``i``."""

    i: int
    t_us: int
    microstep: int
    kind: str
    origin: str
    bot: str | None
    generation: int | None
    channel: str | None
    epoch: int | None
    direction: str | None
    seq: int | None
    parents: list[int]
    task: str | None
    item: str | None
    decision: str | None
    payload: dict[str, Any]


EVENT_FIELDS = Event._fields


def event_from_row(row: list[Any]) -> Event:
    if len(row) != len(EVENT_FIELDS):
        raise WireError(f"event row has {len(row)} fields, expected {len(EVENT_FIELDS)}")
    return Event(*row)


def event_to_dict(event: Event) -> dict[str, Any]:
    return {"v": SCHEMA_VERSION, **event._asdict()}


def event_from_dict(doc: dict[str, Any]) -> Event:
    if doc.get("v") != SCHEMA_VERSION:
        raise WireError(f"unsupported event version: {doc.get('v')!r}")
    if set(doc) != {"v", *EVENT_FIELDS}:
        raise WireError("event fields do not match the contract")
    return Event(**{k: doc[k] for k in EVENT_FIELDS})


def trace_digest(rows: list[list[Any]]) -> str:
    """Digest over the canonical compact rows, one per line."""
    h = hashlib.sha256()
    for row in rows:
        h.update(canonical(row))
        h.update(b"\n")
    return h.hexdigest()


#: Every kind the worker may write. The schema and the monitors both use this list.
EVENT_KINDS: dict[str, str] = {
    "speech.begin": "a participant starts speaking in the source timeline",
    "speech.end": "a participant stops speaking",
    "model.recognize": "the scripted provider notices speech",
    "model.suppress": "a scripted provider event did not happen, with the reason",
    "socket.open": "the peer opens a channel and the real handler starts",
    "socket.text": "a JSON text message is delivered to the handler",
    "socket.accept": "the application accepted the socket",
    "socket.close": "the application closed the socket",
    "socket.drop": "the peer side of a channel goes away",
    "socket.bind": "the bridge's bind call returned",
    "socket.unbind": "the bridge's unbind call returned",
    "handler.exit": "a receive loop returned or raised",
    "meeting.admit": "the platform admitted the bot",
    "meeting.leave": "the platform ended the call",
    "pcm.receive": "a binary audio frame is delivered to the handler",
    "pcm.lost": "a captured frame had no open audio channel to travel on",
    "model.input": "resampled participant audio reached the model interface",
    "model.command": "another client command reached the model interface",
    "model.connect": "the model connection attempt finished",
    "model.close": "the model connection closed",
    "model.lost": "the provider dropped its connection",
    "model.emit": "the provider delivered an event to the SDK",
    "sdk.enqueue": "the SDK session queued a public event",
    "bridge.consume": "the bridge pump took an event from the session queue",
    "buffer.append": "staged model PCM grew",
    "buffer.remove": "a full block left the staging buffer",
    "buffer.flush": "the staged tail left the buffer for sending",
    "buffer.drop": "staged PCM was discarded",
    "helper.call": "an outbound helper was entered",
    "helper.return": "an outbound helper returned",
    "send.attempt": "the application called the socket send",
    "send.block": "a send is held by scripted backpressure",
    "send.return": "the socket send returned",
    "send.error": "the socket send raised",
    "peer.deliver": "a committed message reached the platform",
    "peer.lost": "a committed message was lost with its connection",
    "peer.reject": "the platform discarded a command",
    "queue.add": "the platform queued audio for playback",
    "queue.clear": "the platform cleared its playback queue",
    "render.start": "a queued block starts playing",
    "render.span": "a block finished playing or was cut",
    "tool.begin": "a synthetic tool started",
    "tool.commit": "a synthetic tool committed its effect",
    "session.start": "a session context was entered",
    "session.start_failed": "a session context failed to open",
    "session.exit": "a session context exit returned",
    "session.exit_begin": "a session context exit started",
    "session.closed": "the bridge's close_session returned",
    "task.spawn": "a task was created",
    "task.done": "a task finished",
    "task.cancel": "a scripted cancellation was requested",
    "timer.arm": "a virtual timer was armed",
    "timer.fire": "a virtual timer fired",
    "fault.arm": "a scripted fault became active",
    "log": "the application logged a warning or an error",
    "mutant.active": "a test-only transform changed behaviour",
    "task.residual": "a task was still waiting after the natural end",
    "registry": "bridge registries sampled at the natural end",
    "rescue": "the harness cancelled leftover work after recording it",
    "run.end": "the run closed",
}
