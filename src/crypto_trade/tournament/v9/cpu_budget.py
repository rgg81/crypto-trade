"""Select only organizer CPUs still available in the caller's outer affinity."""

from __future__ import annotations

import os

AUTHORIZED_CPUS = (15, 17, 18, 19)  # V62 tree: organizer core is 15; V63 core 17; 18/19 kept for v9-era paths


def available_cpus() -> tuple[int, ...]:
    affinity = os.sched_getaffinity(0)
    cpus = tuple(cpu for cpu in AUTHORIZED_CPUS if cpu in affinity)
    if not cpus:
        raise ValueError("no authorized V9 organizer CPU remains in the current affinity")
    return cpus


def require_cpu_subset(cpus: tuple[int, ...]) -> tuple[int, ...]:
    available = available_cpus()
    if (
        not cpus
        or any(type(cpu) is not int for cpu in cpus)
        or len(set(cpus)) != len(cpus)
        or not set(cpus) <= set(available)
    ):
        raise ValueError("requested V9 CPUs would expand the current authorized affinity")
    return cpus
