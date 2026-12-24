"""In-memory ASGI peers for the two MeetStream channels.

The application side is the real ``starlette.websockets.WebSocket`` running the real
receive loops. This module plays the server and the remote client: it delivers
connect, receive and disconnect messages, and captures accept, send and close.

An unblocked send returns without yielding, as an uncongested socket does. A send on a
connection that is gone raises an ``OSError`` subclass, which is what uvicorn raises.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections import deque
from typing import Any

from starlette.websockets import WebSocket
from uvicorn.protocols.utils import ClientDisconnected

from agentsim.world.pcm import content_runs


class Peer:
    def __init__(self, run: Any, channel: str, epoch: int) -> None:
        self.run = run
        self.channel = channel
        self.epoch = epoch
        self.inbox: deque[tuple[dict[str, Any], dict[str, Any] | None]] = deque()
        self.gone = False  # the connection is dead for sends
        self.half_open = False  # dead, but the server has not noticed yet
        self.closed_by_app: int | None = None
        self.app_done = False
        self.current_frame: dict[str, Any] | None = None
        self.out_seq = 0
        self.in_seq = 0
        self._connect_sent = False
        self._receiver: Any = None
        self._blocked: list[tuple[Any, Any]] = []
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/bridge/<token>" if channel == "control" else "/bridge/audio/<token>",
            "raw_path": b"",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 0),
            "subprotocols": [],
            "state": {},
        }
        self.ws = WebSocket(scope, self._receive, self._send)  # type: ignore[arg-type]

    # -- fields shared by every record about this channel --------------------

    def where(self, direction: str | None = None, seq: int | None = None) -> dict[str, Any]:
        return {"channel": self.channel, "epoch": self.epoch, "direction": direction, "seq": seq}

    @property
    def open(self) -> bool:
        """The remote side can still use this connection."""
        return not self.gone and self.closed_by_app is None

    # -- server to application ------------------------------------------------

    def push(self, message: dict[str, Any], frame: dict[str, Any] | None = None) -> None:
        self.inbox.append((message, frame))
        if self._receiver is not None:
            waiter, self._receiver = self._receiver, None
            self.run.gates.open(waiter)

    async def _receive(self) -> dict[str, Any]:
        if not self._connect_sent:
            self._connect_sent = True
            return {"type": "websocket.connect"}
        while not self.inbox:
            self._receiver = self.run.gates.future(f"peer.receive:{self.channel}:{self.epoch}")
            await self._receiver
        message, self.current_frame = self.inbox.popleft()
        return message

    # -- application to server ------------------------------------------------

    async def _send(self, message: dict[str, Any]) -> None:
        run = self.run
        kind = message["type"]
        task = run.task_name()
        if kind == "websocket.accept":
            run.record("socket.accept", "bridge", {}, task=task, **self.where("out"))
            return
        if kind == "websocket.close":
            code = int(message.get("code", 1000))
            self.closed_by_app = code
            run.record("socket.close", "bridge", {"code": code}, task=task, **self.where("out"))
            run.app_closed(self, code)
            return
        text = message.get("text")
        body = json.loads(text) if text is not None else {}
        command = str(body.get("command") or body.get("type") or "unknown")
        self.out_seq += 1
        msg = run.next_message()
        payload: dict[str, Any] = {"msg": msg, "command": command}
        meta: dict[str, Any] = {}
        if command == "sendaudio":
            raw = base64.b64decode(body["audiochunk"], validate=True)
            meta = {
                "samples": len(raw) // 2,
                "sample_rate": int(body["sample_rate"]),
                "content": run.label_runs(content_runs(raw)),
            }
            payload |= meta | {
                "encoding": body.get("encoding"),
                "channels": body.get("channels"),
                "pcm": hashlib.sha256(raw).hexdigest()[:16],
            }
        elif command == "interrupt":
            payload["action"] = body.get("action")
        elif command == "sendmsg":
            payload["chars"] = len(str(body.get("message", "")))
            payload["text"] = hashlib.sha256(str(body.get("message", "")).encode()).hexdigest()[:16]
        where = self.where("out", self.out_seq)
        attempt = run.record("send.attempt", "bridge", payload, parents=[run.helper_record(task)], task=task, **where)
        if self.app_done:
            # uvicorn refuses sends once the application callable has returned.
            run.record("send.error", "peer", {"msg": msg, "error": "RuntimeError"}, parents=[attempt], **where)
            raise RuntimeError(
                "Unexpected ASGI message 'websocket.send', after sending 'websocket.close' "
                "or response already completed."
            )
        if self.gone:
            run.record("send.error", "peer", {"msg": msg, "error": "ClientDisconnected"}, parents=[attempt], **where)
            raise ClientDisconnected()
        if self.half_open:
            # The kernel still accepts bytes for a peer that has already vanished.
            run.record("send.return", "peer", {"msg": msg}, parents=[attempt], task=task, **where)
            run.record("peer.lost", "peer", {"msg": msg, "reason": "half_open"}, parents=[attempt], **where)
            return
        delay, fault, mode = run.faults_send(self.channel, command)
        extra = delay if mode in ("deliver", "both") else 0
        run.commit_outbound(self, msg, body, meta, attempt, extra)
        if delay and mode in ("return", "both"):
            run.record(
                "send.block",
                "peer",
                {"msg": msg, "delay_us": delay, "fault": fault},
                parents=[attempt],
                **where,
            )
            waiter, item = run.timed_gate(f"send:{self.channel}:{self.epoch}", delay, f"send:{msg}")
            self._blocked.append((waiter, item))
            try:
                await waiter
            except OSError:
                run.record(
                    "send.error",
                    "peer",
                    {"msg": msg, "error": "ClientDisconnected"},
                    parents=[attempt],
                    **where,
                )
                raise
            finally:
                self._blocked = [b for b in self._blocked if b[0] is not waiter]
        run.record("send.return", "peer", {"msg": msg}, parents=[attempt], task=task, **where)

    # -- losing the connection --------------------------------------------------

    def finish(self, *, returned: bool) -> None:
        """The application callable ended. uvicorn closes the transport only if it raised."""
        self.app_done = True
        if not returned and self.closed_by_app is None:
            self.closed_by_app = 1006
            self.run.app_closed(self, 1006)

    def vanish(self, notice: bool) -> None:
        """The remote side is gone. Without notice, the server still thinks it is connected."""
        if notice:
            self.gone = True
            self.half_open = False
            for waiter, item in list(self._blocked):
                self.run.sched.cancel(item)
                self.run.gates.fail(waiter, ClientDisconnected())
            self._blocked.clear()
        else:
            self.half_open = True
