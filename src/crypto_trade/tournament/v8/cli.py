"""Organizer commands for the V8 edition."""

# ruff: noqa: I001 -- install the source guard before dispatching organizer commands
from __future__ import annotations

from crypto_trade.tournament.v8 import loadguard as _loadguard  # noqa: F401

import argparse
import runpy
import sys
from pathlib import Path

COMMANDS = (
    "status",
    "preflight",
    "workspace",
    "round",
    "build",
    "acquire",
    "calibrate",
    "evaluate",
    "activate",
    "freeze",
    "holdout",
    "decide",
    "catchup",
    "rehearsal",
    "spikes",
)


def main():
    parser = argparse.ArgumentParser(description="Top-40 V8 organizer controls")
    parser.add_argument("command", choices=COMMANDS)
    args, remaining = parser.parse_known_args()
    script = Path(__file__).resolve().parents[4] / "scripts" / f"top40v8_{args.command}.py"
    sys.argv = [str(script), *remaining]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
