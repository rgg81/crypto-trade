"""Fixture strategy (Task 34): a stateful book for the paper desk's tests.

It keeps an exponential average of weekly momentum and a decision counter, and both shape the
book: the number of names (10 to 12) and the stop (5 % or 6 %) follow the counter, so a replay that
starts at another Monday -- another secret start -- books other weeks. ``PARAMS`` (filled in by a
test) can make one Monday's ``decide()`` spin forever (``{"hang": "<ISO Monday>"}``: only the
runtime's limits stop it) or every decision sleep (``{"sleep": <seconds>}``: the books are
unchanged, a replay is slower), or one Monday's ``decide()`` reserve ``allocate_mb`` MB of address
space (``{"allocate_at": "<ISO Monday>", "allocate_mb": <MB>}``, never touched): a ``MemoryError``,
so a memory death, only under a worker memory cap below it -- a job run with a lower
``--memory-mb`` dies there, one at the policy's cap returns. With ``{"marker": <path
in the strategy's own directory>, "marker_mode": ..., "marker_at": "<ISO Monday>"}`` it fails while
that file exists -- a test creates and removes it from ``on_week`` -- at ``marker_at``'s decision
(``exit9``: the worker exits, a death; ``exit3``: a memory death; ``garbage``: a protocol
violation) or at ``build_strategy()`` (``build``: a start failure with a build traceback): a
restarted worker's catch-up or start fails where the first worker succeeded. Never run it
in-process with ``marker``: ``os._exit`` would end the calling process.
"""

from __future__ import annotations

import os
import time

import numpy as np
import pandas as pd
import t8sdk

PARAMS: dict = {}  # filled in by the test
MODES = {"exit9": 9, "exit3": 3, "garbage": None}
GARBAGE = b"\xff\xff\xff\xffgarbage"


def _marked() -> bool:
    marker = PARAMS.get("marker")
    return marker is not None and os.path.exists(marker)


class DeskMomentum:
    def __init__(self) -> None:
        self.average = None
        self.decisions = 0

    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        self.decisions += 1
        time.sleep(float(PARAMS.get("sleep", 0.0)))
        hang = PARAMS.get("hang")
        if hang is not None and ctx.decision_time == pd.Timestamp(hang):
            while True:
                pass
        grow = PARAMS.get("allocate_at")
        if grow is not None and ctx.decision_time == pd.Timestamp(grow):
            np.empty(int(PARAMS["allocate_mb"]) << 20, dtype=np.uint8)  # reserved, never touched
        mode = PARAMS.get("marker_mode")
        at = PARAMS.get("marker_at")
        if mode in MODES and ctx.decision_time == pd.Timestamp(at) and _marked():
            if mode == "garbage":
                for fd in range(3, 64):
                    try:
                        os.write(fd, GARBAGE)
                    except OSError:
                        pass
            else:
                os._exit(MODES[mode])
        close = ctx.bars("close", hours=24 * 7)
        momentum = t8sdk.log_returns(close).sum(min_count=24)
        if self.average is None:
            self.average = momentum
        else:
            self.average = 0.5 * self.average.reindex(momentum.index).fillna(0.0) + 0.5 * momentum
        names = 10 + self.decisions % 3
        stop = 0.05 + 0.01 * (self.decisions % 2)
        return t8sdk.make_valid(self.average, ctx.universe, n=names, stops=stop)


def build_strategy() -> DeskMomentum:
    if PARAMS.get("marker_mode") == "build" and _marked():
        raise ValueError("this strategy cannot be built while its marker exists")
    return DeskMomentum()
