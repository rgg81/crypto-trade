"""A fake ``scripts/top40v9_paper_engine.py`` for the watchdog tests (Task 36).

It records every call and behaves as the test asks, so each watchdog state is reached through the
real ``scripts/top40v9_paper_watchdog.sh`` without a desk, a store or a decision worker.

- ``FAKE_CALLS``: a file; one JSON line per call: ``{"script": "engine", "job", "desk", "argv"}``.
- ``FAKE_ENGINE``: JSON ``{"<job>" or "<job>:<desk name>": spec}``, the job being ``held``,
  ``decide``, ``tick``, ``proof`` (``parity --decision``) or ``path`` (``parity``). A spec holds:
  ``exit`` (default 0), ``sleep`` (seconds), ``hung_mark`` (log the engine guard's ``HUNG-ENGINE:``
  line, as its own deadline does), ``ignore_term`` (ignore SIGTERM, so only the kill ends it),
  ``stdout`` and ``stderr`` (lines to print).
- ``FAKE_HELD``: what ``held`` prints (default empty).

Each call line also lists the files the process holds open (``fds``), so a test can see that no job
inherits the watchdog's lock descriptors.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path


def _open_files() -> list[str]:
    found = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            found.append(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            continue
    return found


def _job(argv: list[str]) -> str:
    command = argv[0] if argv else ""
    if command == "parity":
        return "proof" if "--decision" in argv else "path"
    return command


def main() -> int:
    argv = sys.argv[1:]
    job = _job(argv)
    desk = argv[argv.index("--desk") + 1] if "--desk" in argv else ""
    calls = os.environ.get("FAKE_CALLS")
    if calls:
        with open(calls, "a", encoding="utf-8") as handle:
            line = {
                "script": "engine",
                "job": job,
                "desk": Path(desk).name,
                "argv": argv,
                "fds": _open_files(),
            }
            handle.write(json.dumps(line) + "\n")
    behaviour = json.loads(os.environ.get("FAKE_ENGINE") or "{}")
    spec = behaviour.get(f"{job}:{Path(desk).name}") or behaviour.get(job) or {}
    if spec.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if job == "held":
        print(os.environ.get("FAKE_HELD", ""), flush=True)
    if spec.get("stdout"):
        print(spec["stdout"], flush=True)
    if spec.get("stderr"):
        print(spec["stderr"], file=sys.stderr, flush=True)
    if spec.get("sleep"):
        time.sleep(float(spec["sleep"]))
    if spec.get("hung_mark"):
        print(
            f"2026-10-05T12:12:00Z HUNG-ENGINE: the {job} of {desk} was ended by its 1 s budget; "
            "nothing half-written is committed",
            file=sys.stderr,
            flush=True,
        )
    return int(spec.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
