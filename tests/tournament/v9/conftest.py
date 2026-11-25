"""V9 checks use both read and write guards against real tournament roots."""

import pytest
from tests.fixtures.top40v9.real_paths import real_paths_unread, real_paths_untouched  # noqa: F401

from crypto_trade.tournament.v9.partitions import WindowPlan, bind_windows


@pytest.fixture(autouse=True)
def explicit_synthetic_calendar(request):
    if "test_inherited_" in request.node.path.name:
        with bind_windows(WindowPlan("2026-10-26T00:00:00Z")):
            yield
    else:
        yield
