"""Rebuild ``demo/data`` from the reviewed cases. Same code as ``agentsim export-demo``."""

import sys

from agentsim.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["export-demo", "--out", "demo/data", *sys.argv[1:]]))
