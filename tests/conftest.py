"""Keep the organizer and every test child within the user's two-CPU allowance."""

import os

for _name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_name] = "1"
if hasattr(os, "sched_getaffinity"):
    _available = os.sched_getaffinity(0)
    _preferred = _available & {18, 19}
    os.sched_setaffinity(0, _preferred or set(sorted(_available)[:2]))
