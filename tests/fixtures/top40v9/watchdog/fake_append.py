"""A fake ``scripts/top40v9_live_append.py`` for the watchdog tests (Task 36).

- ``FAKE_CALLS``: a file; one JSON line per call: ``{"script": "append", "argv"}``.
- ``FAKE_APPEND``: JSON spec: ``exit`` (default 0), ``divergence`` (log the CLI's
  ``UNIVERSE-DIVERGENCE:`` line), ``sleep`` (seconds), ``stdout`` (a line to print).
"""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> int:
    argv = sys.argv[1:]
    calls = os.environ.get("FAKE_CALLS")
    if calls:
        with open(calls, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"script": "append", "argv": argv}) + "\n")
    spec = json.loads(os.environ.get("FAKE_APPEND") or "{}")
    if spec.get("stdout"):
        print(spec["stdout"], flush=True)
    if spec.get("divergence"):
        print(
            "2026-10-05T12:12:00Z UNIVERSE-DIVERGENCE: the incremental universe of 2026-10-05 "
            "differs from a full rebuild",
            flush=True,
        )
    if spec.get("sleep"):
        time.sleep(float(spec["sleep"]))
    return int(spec.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
