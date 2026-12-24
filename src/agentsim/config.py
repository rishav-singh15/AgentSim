"""Where things live, and how a configuration is resolved.

Order: built-in defaults, then one selected TOML file, then explicit options. The only
environment variables read are two local paths, ``AGENTSIM_ROOT`` and ``AGENTSIM_CACHE``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentsim.wire import digest, loads
from agentsim.worker import WorkerClient
from agentsim.world.compiler import default_settings, load_catalog

PACKAGE = Path(__file__).resolve().parent

#: Owned files that can change what a run records.
ENGINE_FILES = (
    "wire.py",
    "worker.py",
    "runtime/clock.py",
    "runtime/guards.py",
    "runtime/randomness.py",
    "runtime/schedule.py",
    "runtime/tasks.py",
    "bridge/loader.py",
    "bridge/model.py",
    "bridge/observe.py",
    "bridge/peers.py",
    "bridge/session_double.py",
    "bridge/tracking.py",
    "world/faults.py",
    "world/pcm.py",
    "world/platform.py",
    "evidence/trace.py",
)
ORACLE_FILES = ("evidence/ledger.py", "evidence/oracles.py")

#: Everything besides the unmodified bridge that a run may be labelled with.
TRANSFORMS: dict[str, tuple[str, ...]] = {
    "mutant": tuple(f"M{n:02}" for n in range(1, 9)),
    "repair": ("P1", "P2", "P3", "P4", "all"),
}


class ConfigError(ValueError):
    """Something the user supplied cannot be used."""


class MissingEnvironment(RuntimeError):
    """The pinned target or its interpreter is not set up on this machine."""


def _digest_files(names: tuple[str, ...]) -> str:
    h = hashlib.sha256()
    for name in names:
        h.update(name.encode() + b"\0" + (PACKAGE / name).read_bytes() + b"\0")
    return h.hexdigest()


def engine_digest() -> str:
    return _digest_files(ENGINE_FILES)


def oracle_digest() -> str:
    return _digest_files(ORACLE_FILES)


@dataclass(frozen=True)
class Paths:
    """``root`` is the source checkout, or the packaged data when running from a wheel."""

    root: Path
    cache: Path
    checkout: bool

    @classmethod
    def discover(cls) -> Paths:
        override = os.environ.get("AGENTSIM_ROOT")
        candidates = [Path(override)] if override else []
        candidates.append(PACKAGE.parent.parent)
        for root in candidates:
            if (root / "upstream.lock.json").is_file() and (root / "scenarios").is_dir():
                cache = os.environ.get("AGENTSIM_CACHE")
                return cls(root.resolve(), Path(cache) if cache else root.resolve() / ".cache" / "agentsim", True)
        data = PACKAGE / "_data"
        if not (data / "upstream.lock.json").is_file():
            raise ConfigError("neither a source checkout nor packaged data was found")
        cache = os.environ.get("AGENTSIM_CACHE")
        return cls(data, Path(cache) if cache else Path.home() / ".cache" / "agentsim", False)

    @property
    def lock_file(self) -> Path:
        return self.root / "upstream.lock.json"

    @property
    def scenarios(self) -> Path:
        return self.root / "scenarios"

    @property
    def configs(self) -> Path:
        return self.root / "configs"

    @property
    def target_python(self) -> Path:
        return self.cache / "target-venv" / "bin" / "python"

    @property
    def upstream(self) -> Path:
        """The verified checkout: a recorded external path, or the cache's own clone."""
        note = self.cache / "location.json"
        if note.is_file():
            return Path(loads(note.read_bytes())["upstream"])
        return self.cache / "upstream"

    def lock(self) -> dict[str, Any]:
        document: dict[str, Any] = loads(self.lock_file.read_bytes())
        return document

    def catalog(self) -> dict[str, dict[str, Any]]:
        return load_catalog(self.scenarios)

    def require_target(self) -> None:
        if not self.target_python.exists() or not (self.upstream / "app").is_dir():
            raise MissingEnvironment(
                "the pinned bridge is not set up here; run `agentsim setup --fetch-upstream`"
                " or `agentsim setup --upstream PATH`"
            )

    def worker(self) -> WorkerClient:
        self.require_target()
        return WorkerClient(self.target_python, self.upstream, self.lock_file)

    def transform(self, lane: str) -> dict[str, Any] | None:
        """The built-in wrapper for a ``mutant:M01`` or ``repair:P1`` lane.

        The lane only selects a name from a fixed set. A trace can never point at a file.
        """
        if lane == "upstream":
            return None
        kind, _, name = lane.partition(":")
        if name not in TRANSFORMS.get(kind, ()):
            raise ConfigError(f"unknown lane {lane!r}")
        path = self.root / "tests" / "support" / f"{kind}s.py"
        if not path.is_file():
            raise MissingEnvironment(f"{kind} runs need the source checkout or ZIP (tests/support/{kind}s.py)")
        return {"name": name, "path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _merge(base: dict[str, Any], extra: dict[str, Any], where: str = "") -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        name = f"{where}{key}"
        if key not in out and where:
            raise ConfigError(f"unknown setting {name}")
        if isinstance(value, dict) and isinstance(out.get(key), dict) and key != "jitter":
            out[key] = _merge(out[key], value, f"{name}.")
        else:
            out[key] = value
    return out


def load_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from error


def resolve(paths: Paths, selected: Path | None = None, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Defaults, then the selected file, then options such as ``{"chunk_ms": 80}``."""
    config = load_toml(paths.configs / "defaults.toml")
    if selected is not None:
        config = _merge({**config}, load_toml(selected))
        for section in ("settings", "worker"):
            config[section] = _merge(
                load_toml(paths.configs / "defaults.toml")[section],
                load_toml(selected).get(section, {}),
                f"{section}.",
            )
    for key, value in (options or {}).items():
        if value is None:
            continue
        if key not in config["settings"]:
            raise ConfigError(f"unknown setting {key}")
        config["settings"][key] = value
    config["settings"]["link"].setdefault("jitter", {})
    return config


def settings_digest(config: dict[str, Any]) -> str:
    return digest(config["settings"])


def printable(config: dict[str, Any]) -> str:
    return json.dumps(config, indent=2, sort_keys=True)


__all__ = [
    "ConfigError",
    "MissingEnvironment",
    "Paths",
    "default_settings",
    "engine_digest",
    "load_toml",
    "oracle_digest",
    "printable",
    "resolve",
    "settings_digest",
]
