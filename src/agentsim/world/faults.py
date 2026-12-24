"""Scripted disruptions, each tied to an await that really exists in the target.

A fault node arms one entry on the board. The adapters ask the board at the real
suspension point. Anything that has no such point is refused when the case compiles.
"""

from __future__ import annotations

from typing import Any

#: kind -> (required payload fields, the real await or raise it controls)
FAULTS: dict[str, tuple[tuple[str, ...], str]] = {
    "fault.send_delay": (
        ("channel", "command", "nth", "delay_us"),
        "await ws.send_text(...) on that channel",
    ),
    "fault.connect": (("attempt", "delay_us", "error"), "await model.connect(...) inside session.__aenter__"),
    "fault.close": (("gen", "delay_us"), "await model.close() inside session.__aexit__"),
    "fault.ingest": (("gen", "nth", "error"), "await session.send_audio(...) raising"),
    "fault.cancel": (("role", "epoch"), "task.cancel() while that task is suspended"),
}

CONNECT_ERRORS = ("refused", "timeout", "rejected")
INGEST_ERRORS = ("closed_ok", "going_away", "not_connected", "no_close_frame", "other")
CANCEL_ROLES = ("handler.control", "handler.audio", "pump")
SEND_COMMANDS = ("any", "sendaudio", "interrupt", "sendmsg")


class FaultError(ValueError):
    """The requested disruption has no real counterpart."""


def check_fault(kind: str, payload: dict[str, Any]) -> None:
    if kind not in FAULTS:
        raise FaultError(f"unsupported fault {kind!r}")
    required, _ = FAULTS[kind]
    missing = [name for name in required if name not in payload]
    if missing:
        raise FaultError(f"{kind} is missing {', '.join(missing)}")
    if kind == "fault.send_delay":
        if payload["channel"] != "control":
            raise FaultError("the bridge only sends audio, chat and clears on the control channel")
        if payload["command"] not in SEND_COMMANDS or payload["nth"] < 1 or payload["delay_us"] <= 0:
            raise FaultError("invalid send delay")
    elif kind == "fault.connect":
        if payload["error"] is not None and payload["error"] not in CONNECT_ERRORS:
            raise FaultError(f"unknown connect error {payload['error']!r}")
    elif kind == "fault.ingest":
        if payload["error"] not in INGEST_ERRORS:
            raise FaultError(f"unknown ingest error {payload['error']!r}")
    elif kind == "fault.cancel" and payload["role"] not in CANCEL_ROLES:
        raise FaultError(f"cannot cancel role {payload['role']!r}")


class FaultBoard:
    def __init__(self) -> None:
        self._sends: list[dict[str, Any]] = []
        self._connects: dict[int, dict[str, Any]] = {}
        self._closes: dict[int, dict[str, Any]] = {}
        self._ingests: list[dict[str, Any]] = []

    def arm(self, key: str, kind: str, payload: dict[str, Any]) -> None:
        entry = {"key": key, "seen": 0, **payload}
        if kind == "fault.send_delay":
            self._sends.append(entry)
        elif kind == "fault.connect":
            self._connects[int(payload["attempt"])] = entry
        elif kind == "fault.close":
            self._closes[int(payload["gen"])] = entry
        elif kind == "fault.ingest":
            self._ingests.append(entry)
        else:
            raise FaultError(f"{kind} cannot be armed")

    def send_delay(self, channel: str, command: str) -> tuple[int, str | None]:
        """Longest delay matching this send. Counting starts when the fault is armed."""
        best, key = 0, None
        for entry in self._sends:
            if entry["channel"] != channel or entry["command"] not in ("any", command):
                continue
            entry["seen"] += 1
            if entry["seen"] == entry["nth"] and entry["delay_us"] > best:
                best, key = int(entry["delay_us"]), str(entry["key"])
        return best, key

    def connect(self, attempt: int) -> dict[str, Any] | None:
        return self._connects.get(attempt)

    def close(self, gen: int) -> dict[str, Any] | None:
        return self._closes.get(gen)

    def ingest(self, gen: int) -> dict[str, Any] | None:
        for entry in self._ingests:
            if entry["gen"] == gen:
                entry["seen"] += 1
                if entry["seen"] == entry["nth"]:
                    return entry
        return None
