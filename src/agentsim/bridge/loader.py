"""Load the pinned upstream modules, prove where they came from, and expose reversible seams.

Nothing in the upstream tree is edited. The seams are names that ``app.realtime.pipeline``
imported into its own namespace, replaced for the life of a worker and restorable.
Only the worker imports this module: it needs the target's own environment.
"""

from __future__ import annotations

import hashlib
import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

SEAMS = (
    "RealtimeRunner",
    "get_starting_agent",
    "preconnect_mcp_servers",
    "serialize_session_event",
    "send_pcm_to_meeting",
    "send_interrupt_clear_queue",
    "send_chat_to_meeting",
)

MODULES = (
    "app.meetstream.audio",
    "app.meetstream.config",
    "app.meetstream.outbound",
    "app.meetstream.ws_handlers",
    "app.realtime.events",
    "app.realtime.pipeline",
)


class TargetError(RuntimeError):
    """The code about to be tested is not the code that was pinned."""


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_files(root: Path, expected: dict[str, str]) -> list[str]:
    """Names whose bytes differ from the pin, or that are missing."""
    bad: list[str] = []
    for name, want in expected.items():
        path = root / name
        if not path.is_file() or file_digest(path) != want:
            bad.append(name)
    return bad


class Target:
    """The verified upstream bridge plus the SDK it was locked with."""

    def __init__(self, upstream: Path, lock: dict[str, Any]) -> None:
        self.root = upstream.resolve()
        sources = {k: v for k, v in lock["files"].items() if k.startswith("app/")}
        bad = verify_files(self.root, sources)
        if bad:
            raise TargetError(f"upstream files differ from the pin: {', '.join(bad[:5])}")
        self._disable_dotenv()
        sys.path.insert(0, str(self.root))
        self.modules: dict[str, ModuleType] = {name: importlib.import_module(name) for name in MODULES}
        for name, module in self.modules.items():
            origin = Path(str(module.__file__)).resolve()
            if not origin.is_relative_to(self.root):
                raise TargetError(f"{name} was imported from {origin}, outside the pinned tree")
        import agents
        import agents.realtime.session as sdk_session

        site = Path(str(agents.__file__)).resolve().parent.parent
        bad = verify_files(site, lock["sdk"]["files"])
        if bad:
            raise TargetError(f"SDK files differ from the pinned tag: {', '.join(bad)}")
        agents.set_tracing_disabled(True)
        self.sdk_session = sdk_session
        self.pipeline: Any = self.modules["app.realtime.pipeline"]
        self.handlers: Any = self.modules["app.meetstream.ws_handlers"]
        self.audio: Any = self.modules["app.meetstream.audio"]
        self.config: Any = self.modules["app.meetstream.config"]
        self.originals: dict[str, Any] = {name: getattr(self.pipeline, name) for name in SEAMS}

    @staticmethod
    def _disable_dotenv() -> None:
        """No .env file, in the checkout or above it, may reach the target."""
        import dotenv
        import dotenv.main

        def load_nothing(*_args: Any, **_kwargs: Any) -> bool:
            return False

        dotenv.load_dotenv = load_nothing
        dotenv.main.load_dotenv = load_nothing

    def bind(self, **names: Any) -> None:
        for name, value in names.items():
            if name not in SEAMS:
                raise TargetError(f"{name} is not a declared seam")
            setattr(self.pipeline, name, value)

    def restore(self) -> None:
        for name, value in self.originals.items():
            setattr(self.pipeline, name, value)

    def identity(self) -> dict[str, str]:
        """Digest of the code objects under test, to show that nothing replaced them."""
        cls = self.pipeline.RealtimeMeetingBridge
        out: dict[str, str] = {}
        for label, fn in {
            "pump": cls._pump_model_events,
            "buffer": cls._buffer_and_send_meeting_audio,
            "flush": cls._flush_meeting_audio_tail,
            "ensure": cls.ensure_session,
            "close": cls.close_session,
            "control_loop": self.handlers.control_channel_loop,
            "audio_loop": self.handlers.audio_ingest_loop,
            "resample": self.audio.resample_pcm16,
            "sdk_on_event": self.sdk_session.RealtimeSession.on_event,
            "sdk_iter": self.sdk_session.RealtimeSession.__aiter__,
        }.items():
            code = fn.__code__
            origin = Path(code.co_filename).resolve()
            inside = origin.is_relative_to(self.root) or "agents/realtime" in str(origin)
            if not inside:
                raise TargetError(f"{label} runs code from {origin}")
            out[label] = hashlib.sha256(code.co_code + repr(code.co_names).encode()).hexdigest()[:16]
        return out

    def backend(self) -> dict[str, Any]:
        import numpy

        return {
            "resampler": "scipy.resample_poly" if self.audio._HAS_SCIPY else "numpy.interp",
            "numpy": numpy.__version__,
            "byteorder": sys.byteorder,
        }
