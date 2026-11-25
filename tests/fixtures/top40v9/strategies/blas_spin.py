"""Fixture strategy (Task 16, R-WORKER-MEMORY): runs out of memory in a library that spins.

On the week number ``% 4 == 1`` it imports scipy's BLAS (so its OpenBLAS buffer is not mapped
yet), fills the address space to within 16 MiB of the cap, and calls ``dgemm``. The bundled
OpenBLAS cannot map its buffer and spins at full CPU instead of raising. Should a future build
raise instead, the strategy asks for twice the cap, so the week is a memory failure either way.
Other weeks return an equal-weight book of the ten largest names.
"""

from __future__ import annotations

import resource

import numpy as np
import pandas as pd
import t9sdk

LEAVE = 16 * 2**20


FIRST_MONDAY = pd.Timestamp("2020-01-06", tz="UTC")


def week(ctx: t9sdk.WeekContext) -> int:
    """Weeks since the first decision Monday, from ``decision_time``: the context has no week
    number of its own (R-NO-DECISION-INDEX), and the tests pick their Mondays by this one."""

    return (ctx.decision_time - FIRST_MONDAY) // pd.Timedelta(weeks=1)


class BlasSpin:
    def __init__(self) -> None:
        self.hoard: list[np.ndarray] = []

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        if week(ctx) % 4 == 1:
            import scipy.linalg.blas

            cap, _ = resource.getrlimit(resource.RLIMIT_AS)
            if cap == resource.RLIM_INFINITY:
                raise AssertionError("no address-space cap is in force")
            matrix = np.ones((300, 300))
            for size in (2**21, 2**17, 2**13):  # 16 MiB, 1 MiB, then 64 kiB arrays of float64
                try:
                    while cap - _address_space() > LEAVE:
                        self.hoard.append(np.ones(size))
                except MemoryError:
                    pass
            scipy.linalg.blas.dgemm(1.0, matrix, matrix)
            np.ones(2 * cap // 8)
        top = {member.symbol: 1.0 for member in ctx.universe[:10]}
        return t9sdk.make_valid(top, ctx.universe, n=10, stops=0.1, weighting="equal")


def _address_space() -> int:
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmSize:"):
                return int(line.split()[1]) * 1024
    raise AssertionError("no VmSize in /proc/self/status")


def build_strategy() -> BlasSpin:
    return BlasSpin()
