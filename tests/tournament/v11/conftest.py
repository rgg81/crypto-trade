"""V11 checks use temporary roots and never touch real desks or reserved data."""

import os

from tests.fixtures.top40v9.real_paths import real_paths_unread, real_paths_untouched  # noqa: F401


def pytest_runtest_setup(item):
    os.sched_setaffinity(0, {18})
