"""Reuse the real-path guards, including V10 roots; all test artifacts live in tmp_path."""

import pytest
from tests.fixtures.top40v9.real_paths import (  # noqa: F401
    real_paths_unread,
    real_paths_untouched,
)


@pytest.fixture
def proposal():
    # Organizer-only fixture dates; never an edition allocation.
    def interval(start, end):
        return dict(start=start + "T00:00:00Z", end=end + "T00:00:00Z")

    return dict(
        schema="top40-v10-plan-v1",
        market="binance-usdm",
        calendar_rule="Synthetic fixed calendar for interface checks only",
        data_sha256="a" * 64,
        training=interval("2020-01-06", "2020-02-03"),
        inner=interval("2020-02-10", "2020-03-09"),
        outer=[interval("2020-03-16", "2020-03-30"), interval("2020-03-30", "2020-04-13")],
        final=interval("2020-04-20", "2020-05-18"),
        outcome_horizon_days=7,
        research_rounds=2,
        exposures=[],
    )
