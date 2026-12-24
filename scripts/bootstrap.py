"""Acquire and verify the pinned upstream bridge, then provision its own environment.

Nothing is fetched unless ``--fetch`` is given. The upstream source stays under
``.cache/agentsim/`` (ignored by git) or wherever ``--upstream`` points, is never
modified, and is never redistributed with AgentSim.

    python scripts/bootstrap.py --fetch            # clone the pinned commit
    python scripts/bootstrap.py --upstream PATH    # use an authorised checkout
    python scripts/bootstrap.py --check            # verify only, change nothing

``agentsim setup`` calls the same functions.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agentsim.doctor import setup_main

if __name__ == "__main__":
    raise SystemExit(setup_main(sys.argv[1:]))
