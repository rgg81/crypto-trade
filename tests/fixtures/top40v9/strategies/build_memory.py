"""Fixture strategy (Task 16): ``build_strategy()`` asks for twice the worker's memory cap.

The start runs out of memory after the worker came up, so the Monday is an ``error`` week with
``detail="memory"``. With no cap in force it raises at once instead of allocating.
"""

from __future__ import annotations

import resource

import numpy as np


def build_strategy() -> object:
    cap, _ = resource.getrlimit(resource.RLIMIT_AS)
    if cap == resource.RLIM_INFINITY:
        raise AssertionError("no address-space cap is in force")
    np.ones(2 * cap // 8)
    raise AssertionError("allocated twice the cap without a MemoryError")
