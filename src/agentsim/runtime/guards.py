"""Process isolation for the worker.

An audit hook refuses outbound network use, name lookups, subprocesses and (once
imports are finished) new threads. Audit hooks cannot be removed, so code under
test cannot switch the guard off. The launcher adds a network namespace when the
host allows one, and builds the environment from nothing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any

BLOCKED_ALWAYS = frozenset(
    {
        "os.exec",
        "os.fork",
        "os.forkpty",
        "os.posix_spawn",
        "os.spawn",
        "os.system",
        "pty.spawn",
        "socket.bind",
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyaddr",
        "socket.gethostbyname",
        "socket.getnameinfo",
        "socket.sendmsg",
        "socket.sendto",
        "subprocess.Popen",
        "urllib.Request",
    }
)
BLOCKED_AFTER_IMPORT = frozenset({"_thread.start_new_thread"})


class IsolationError(PermissionError):
    """Code under test tried to leave the sandbox."""


class Guard:
    def __init__(self) -> None:
        self.sealed = False
        self.attempts: list[str] = []

    def install(self) -> None:
        sys.addaudithook(self._hook)

    def _hook(self, event: str, args: tuple[Any, ...]) -> None:
        if event in BLOCKED_ALWAYS or (self.sealed and event in BLOCKED_AFTER_IMPORT):
            self.attempts.append(event)
            raise IsolationError(f"blocked by AgentSim isolation: {event}")

    def self_test(self) -> dict[str, bool]:
        """Prove the guard refuses each class of escape before anything is trusted to it."""
        import _thread
        import socket

        def refused(action: Any) -> bool:
            try:
                action()
            except IsolationError:
                return True
            except OSError:
                return False
            return False

        def connect() -> None:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.01)
                s.connect(("192.0.2.1", 9))

        results = {
            "connect": refused(connect),
            "dns": refused(lambda: socket.getaddrinfo("example.invalid", 80)),
            "subprocess": refused(lambda: subprocess.Popen([sys.executable, "-V"])),
            "thread": refused(lambda: _thread.start_new_thread(lambda: None, ())),
        }
        self.attempts.clear()
        return results


def clean_environment(home: str) -> dict[str, str]:
    """Everything a worker may see. Nothing is inherited, so no credential can leak in."""
    return {
        "HOME": home,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "MKL_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "OPENAI_AGENTS_DISABLE_TRACING": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONUTF8": "1",
        "TZ": "UTC",
    }


_namespace: list[str] | None = None


def network_namespace_prefix() -> list[str]:
    """Command prefix for an empty network namespace, or [] when the host refuses one."""
    global _namespace
    if _namespace is None:
        _namespace = []
        tool = shutil.which("unshare")
        if tool and sys.platform.startswith("linux"):
            for flags in (["-n"], ["-r", "-n"]):
                probe = [tool, *flags, "/bin/true"]
                try:
                    if subprocess.run(probe, capture_output=True, timeout=10, check=False).returncode == 0:
                        _namespace = [tool, *flags]
                        break
                except (OSError, subprocess.TimeoutExpired):
                    continue
    return list(_namespace)


def running_as() -> str:
    return "root" if hasattr(os, "geteuid") and os.geteuid() == 0 else "user"
