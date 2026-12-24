"""Named, counter-based pseudo-random draws.

Every draw is SHA-256 over a length-prefixed tuple of (version, seed, namespace,
index). A stream therefore never depends on how many draws another stream made,
and adding a draw site cannot shift the values of an existing one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import TypeVar

T = TypeVar("T")

_VERSION = b"agentsim-draw-v1"
SEED_BITS = 128


def _packed(parts: tuple[object, ...]) -> bytes:
    out = bytearray()
    for part in parts:
        if isinstance(part, bool) or not isinstance(part, int | str):
            raise TypeError(f"namespace parts must be int or str, not {type(part).__name__}")
        raw = (f"i{part}" if isinstance(part, int) else f"s{part}").encode("utf-8")
        out += len(raw).to_bytes(4, "big") + raw
    return bytes(out)


class Stream:
    """An independent sequence of draws for one named purpose."""

    __slots__ = ("_prefix", "index")

    def __init__(self, seed: int, *namespace: object) -> None:
        if not 0 <= seed < 1 << SEED_BITS:
            raise ValueError("seed must be an unsigned 128-bit integer")
        h = hashlib.sha256(_VERSION)
        h.update(seed.to_bytes(16, "big"))
        h.update(_packed(namespace))
        self._prefix = h.digest()
        self.index = 0

    def _word(self) -> int:
        raw = hashlib.sha256(self._prefix + self.index.to_bytes(8, "big")).digest()
        self.index += 1
        return int.from_bytes(raw[:8], "big")

    def below(self, n: int) -> int:
        """Uniform in [0, n) by rejection sampling, so there is no modulo bias."""
        if n <= 0:
            raise ValueError("n must be positive")
        limit = (1 << 64) - ((1 << 64) % n)
        while True:
            word = self._word()
            if word < limit:
                return word % n

    def between(self, low: int, high: int) -> int:
        """Uniform integer in [low, high], both ends included."""
        return low + self.below(high - low + 1)

    def chance(self, num: int, den: int) -> bool:
        return self.below(den) < num

    def choice(self, options: Sequence[T]) -> T:
        return options[self.below(len(options))]

    def weighted(self, weights: Sequence[int]) -> int:
        """Index drawn in proportion to non-negative integer weights."""
        total = sum(weights)
        if total <= 0:
            raise ValueError("weights must have a positive sum")
        point = self.below(total)
        for index, weight in enumerate(weights):
            if point < weight:
                return index
            point -= weight
        raise AssertionError("unreachable")

    def permutation(self, n: int) -> list[int]:
        order = list(range(n))
        for i in range(n - 1, 0, -1):
            j = self.below(i + 1)
            order[i], order[j] = order[j], order[i]
        return order


def derive_seed(seed: int, *namespace: object) -> int:
    """A child 128-bit seed for a named sub-experiment."""
    h = hashlib.sha256(_VERSION + b"/seed")
    h.update(seed.to_bytes(16, "big"))
    h.update(_packed(namespace))
    return int.from_bytes(h.digest()[:16], "big")
