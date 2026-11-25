"""Real V8 shell entry points drain helper output even after finding their answer."""

# ruff: noqa: F811 -- imported pytest fixtures are also function parameters

from __future__ import annotations

import pytest
from tests.tournament.test_v8_watchdog import (  # noqa: F401 -- shared fixtures
    HEALTHCHECK,
    REARM,
    WATCHDOG,
    Bench,
    _write_executable,
    bench,
    crontab_untouched,
)

JOB = WATCHDOG.with_name("top40v8_paper_job.sh")


@pytest.mark.parametrize(
    "script,args", [(WATCHDOG, ()), (JOB, ("decide",)), (REARM, ("--install",))]
)
@pytest.mark.parametrize("refused", [False, True])
def test_large_helper_answers_preserve_the_operational_outcome(bench: Bench, script, args, refused):
    bench.ready()
    wrapper = bench.root / "large_health.py"
    _write_executable(
        wrapper,
        "import runpy, sys\n"
        f"if {refused!r} and 'field' in sys.argv:\n"
        "    print('controlled helper refusal')\n"
        "    code = 3\n"
        "elif 'clock' in sys.argv:\n"
        "    print('OK\\tcontrolled clock')\n"
        "    code = 0\n"
        "else:\n"
        "    try:\n"
        f"        runpy.run_path({str(HEALTHCHECK)!r}, run_name='__main__')\n"
        "        code = 0\n"
        "    except SystemExit as error:\n"
        "        code = error.code or 0\n"
        "sys.stdout.write('ignored\\t' + 'x' * 1048576 + '\\n')\n"
        "raise SystemExit(code)\n",
    )
    done = bench.run(script, *args, TOP40V8_HEALTHCHECK=str(wrapper))
    assert done.returncode == (6 if refused else 0), done.stdout + done.stderr
    if refused:
        assert "controlled helper refusal" in done.stdout
        assert "MISSING-SCRIPTS" in done.stdout
    else:
        assert "FAILED" not in done.stdout


# The removed CLI monitor refusal case belongs to the retired CLI review API. The current
# monitor uses a stateless no-tool provider; its bounded real subprocess stdout/stderr capture
# and durable FAILED completion checks are in test_v8_monitor_review.py.
