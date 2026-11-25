"""Fixture strategy (Task 16, R-STREAM-HASH-CASH): closes its own protocol pipes at import.

Every pipe but stderr is closed, then it waits forever. A plain worker's broker sees the
protocol end (an ``error`` week); bwrap's monitor keeps a copy of the pipe, so a sealed worker
runs into the wall limit (a ``timeout`` week). Both are cash weeks, and the stream hashes agree.
"""

from __future__ import annotations

import os
import time

for name in os.listdir("/proc/self/fd"):
    fd = int(name)
    try:
        target = os.readlink(f"/proc/self/fd/{fd}")
        if fd > 2 and target.startswith("pipe:") and target != os.readlink("/proc/self/fd/2"):
            os.close(fd)
    except OSError:
        pass
time.sleep(10**6)


def build_strategy() -> object:
    raise AssertionError("never reached")
