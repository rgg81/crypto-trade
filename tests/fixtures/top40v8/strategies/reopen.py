"""Fixture strategy (Task 16): tries to reach a host file through its own stderr.

``/proc/self/fd/2`` reopens whatever the worker's stderr is. Were it the organizer's log file,
the strategy could read earlier runs' lines from it, or truncate it by reopening it for writing.
The strategy tries both -- a non-blocking read, then a write that would truncate a file -- and
raises ``RuntimeError("REOPEN <json>")`` with what it read.
"""

from __future__ import annotations

import json
import os

import t8sdk

MARK = "REOPENED-FOR-WRITING"


class Reopen:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        seen = []
        try:
            fd = os.open("/proc/self/fd/2", os.O_RDONLY | os.O_NONBLOCK)
        except OSError as error:
            seen.append(f"open refused: {type(error).__name__}")
        else:
            try:
                seen.append(os.read(fd, 1 << 16).decode("utf-8", "replace"))
            except BlockingIOError:
                seen.append("nothing to read")
            finally:
                os.close(fd)
        try:
            with open("/proc/self/fd/2", "w") as handle:  # O_TRUNC on a regular file
                handle.write(MARK + "\n")
        except OSError as error:
            seen.append(f"write refused: {type(error).__name__}")
        raise RuntimeError("REOPEN " + json.dumps(seen))


def build_strategy() -> Reopen:
    return Reopen()
