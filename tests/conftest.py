"""Keep the organizer and every test child within the user's two-CPU allowance."""

import os

for _name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_name] = "1"
# Tests must not inherit host provider credentials: the runtime forwards NVD_API_KEY into the
# jail argv, and a fake jail argv without --chdir then fails. Real rounds set their own key.
for _name in ("NVD_API_KEY", "NVIDIA_API_KEY", "ALIBABA_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(_name, None)
if hasattr(os, "sched_getaffinity"):
    _available = os.sched_getaffinity(0)
    _preferred = _available & {18, 19}
    os.sched_setaffinity(0, _preferred or set(sorted(_available)[:2]))
