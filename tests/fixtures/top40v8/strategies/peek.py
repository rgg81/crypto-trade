"""Fixture strategy (Task 16): reports what the worker really has, as one error.

Every decision raises ``RuntimeError("PEEK <json>")`` holding the worker's environment, the
targets of its open file descriptors, its working directory and the listing of its filesystem
root -- or why it was refused (a worker confined by Landlock may not list ``/``) -- so a test can
pin each of them in both sandboxes. It also reports the interpreter's bytecode settings, how its
own module was loaded (from source: no spec, no cached file), and whether ``/bin/sh`` is
readable.
"""

from __future__ import annotations

import json
import os
import sys

import t8sdk


class Peek:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        fds = {}
        for fd in os.listdir("/proc/self/fd"):
            try:
                fds[fd] = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue  # the descriptor of the listing itself, closed by now
        try:
            root = sorted(os.listdir("/"))
        except OSError as error:
            root = f"refused: {type(error).__name__}"
        try:
            with open("/bin/sh", "rb") as shell:
                bin_sh = shell.read(4) == b"\x7fELF"
        except OSError as error:
            bin_sh = f"refused: {type(error).__name__}"
        report = {
            "env": dict(os.environ),
            "fds": fds,
            "cwd": os.getcwd(),
            "root": root,
            "bytecode": [sys.dont_write_bytecode, sys.pycache_prefix],
            "module": [__name__, __spec__ is None, "__cached__" in globals()],
            "bin_sh": bin_sh,
            "decision_index": hasattr(ctx, "decision_index"),
        }
        raise RuntimeError("PEEK " + json.dumps(report, sort_keys=True))


def build_strategy() -> Peek:
    return Peek()
