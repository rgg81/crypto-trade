"""The V13-owned interpreter and host limits; no other edition's runtime is accepted."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
THREAD_VARIABLES = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


def require_runtime():
    expected = ROOT / ".venv"
    if (
        sys.version_info[:2] != (3, 13)
        or expected.is_symlink()
        or Path(sys.prefix) != expected
        or Path(sys.prefix).resolve() != expected
    ):
        raise ValueError("V13 requires this worktree's locked Python 3.13 environment")
    if os.sched_getaffinity(0) != {18}:
        raise ValueError("V13 execution requires CPU 18 only")
    if any(os.environ.get(name) != "1" for name in THREAD_VARIABLES):
        raise ValueError("V13 execution requires one numerical library thread")


def runtime_status():
    try:
        require_runtime()
    except ValueError as error:
        return dict(valid=False, reason=str(error))
    return dict(valid=True, python=sys.version.split()[0], cpus=[18], numerical_threads=1)
