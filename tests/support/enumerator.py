"""All legal release orders of a tiny graph, by brute force.

Written without looking at the scheduler: permutations are filtered against the
constraints. The scheduler must reach exactly this set.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import permutations


def legal_orders(nodes: Sequence[str], before: Mapping[str, Sequence[str]]) -> set[tuple[str, ...]]:
    """``before[x]`` lists the nodes that must be released earlier than ``x``."""
    legal = set()
    for order in permutations(nodes):
        position = {name: i for i, name in enumerate(order)}
        if all(position[p] < position[n] for n in nodes for p in before.get(n, ())):
            legal.add(order)
    return legal
