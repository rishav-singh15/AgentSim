"""From failure signatures to reviewed failure families.

A signature is what a monitor can say on its own. A *family* is a reviewed mechanism: one
family can produce several signatures, and a signature may match no family yet. The
registry in ``cases/index.json`` records that judgement together with its reasons.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agentsim.wire import digest, loads

#: Ladder of standing. Only the last one can enter the primary count.
STAGES = ("simulator", "challenge", "modelled", "local-observation", "adjudicated")


class RegistryError(ValueError):
    """The family registry is inconsistent."""


def split(signature: str) -> dict[str, str]:
    rule, clause, trigger, role, transition, category, platform = signature.split("|")
    return {
        "rule": rule.split("@")[0],
        "revision": rule.split("@")[1],
        "clause": clause,
        "trigger": trigger,
        "role": role,
        "transition": transition,
        "category": category,
        "platform": platform,
    }


def matches(signature: str, pattern: dict[str, Any]) -> bool:
    """Every field in the pattern must equal, or be listed among, the signature's value."""
    fields = split(signature)
    for key, want in pattern.items():
        have = fields[key]
        if have != want and not (isinstance(want, list) and have in want):
            return False
    return True


class Registry:
    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.families: dict[str, dict[str, Any]] = {}
        for family in document["families"]:
            if family["id"] in self.families:
                raise RegistryError(f"family {family['id']} is listed twice")
            if family["stage"] not in STAGES:
                raise RegistryError(f"{family['id']} has an unknown stage {family['stage']!r}")
            if family["counted"] and family["stage"] != "adjudicated":
                raise RegistryError(f"{family['id']} is counted without being adjudicated")
            self.families[family["id"]] = family

    @classmethod
    def load(cls, path: Path) -> Registry:
        return cls(loads(path.read_bytes()))

    def family(self, signature: str) -> str | None:
        found = [
            fid
            for fid, family in self.families.items()
            if any(matches(signature, pattern) for pattern in family["patterns"])
        ]
        if len(found) > 1:
            raise RegistryError(f"{signature} matches {', '.join(found)}")
        return found[0] if found else None

    def counted(self, signatures: list[str]) -> set[str]:
        """Counted families among these signatures."""
        out = set()
        for signature in signatures:
            fid = self.family(signature)
            if fid is not None and self.families[fid]["counted"]:
                out.add(fid)
        return out

    def digest(self) -> str:
        """Over the judgements alone: what belongs together and what counts, not the prose or paths."""
        return digest(
            {fid: {k: family[k] for k in ("stage", "counted", "patterns")} for fid, family in self.families.items()}
        )
