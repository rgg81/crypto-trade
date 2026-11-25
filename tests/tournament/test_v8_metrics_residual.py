"""Proposed regression only. Not executed; integrate into the metrics/adversarial suite."""

import dataclasses
import json

import pandas as pd
import pytest
from tests.tournament.test_v8_metrics import _flat, _market, _set, _week

from crypto_trade.tournament.v8 import metrics
from crypto_trade.tournament.v8.engine import EngineConfig, WeekBook, simulate
from crypto_trade.tournament.v8.windows import Stage, utc


def _capped_rejected_book(status):
    # Two actual weekly executions at03:00; the first opens1000 AAA at100.
    bars = _flat(337)
    _set(bars, [173], (100.0, 101.0, 89.0, 100.0))
    _set(bars, range(174, 337), (95.0, 96.0, 94.0, 95.0))
    market = _market({"AAA": bars}, start="2021-04-04 23:00")
    volume = market.quote_volume.copy()
    volume[171, 0] = 10_000.0  # invalid execution sells100 at100;900 remain
    volume[172, 0] = 18_000.0  # stop sells200 at90;700 remain
    volume[173, 0] = 100_000.0  # pending sells the remaining700 at95
    market = dataclasses.replace(market, quote_volume=volume)
    rejected = WeekBook(
        utc("2021-04-12"), status, None, "synthetic rejected decision",
        lost=status in ("error", "timeout"),
        lost_cause={"invalid": "", "error": "death", "timeout": "timeout"}[status],
    )
    books = [_week("2021-04-05", ("AAA", 1.0, 0.10)), rejected]
    config = dataclasses.replace(
        EngineConfig.from_policy(), participation=1.0,
        participation_lookback_hours=1, execution_delay_hours=3,
    )
    result = simulate(
        books, market, start=utc("2021-04-05"),
        end=market.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=0.0, config=config,
    )
    return books, market, result


@pytest.mark.parametrize("status", ["invalid", "error", "timeout"])
def test_rejected_book_preserves_capped_residual_exposure_and_stop_metrics(status):
    books, market, result = _capped_rejected_book(status)
    assert result.fills.reason.tolist() == ["rebalance", "rebalance", "stop", "pending"]
    assert result.fills.quantity.tolist() == [1000.0, -100.0, -200.0, -700.0]
    rows = result.weekly_positions
    assert rows.week.tolist() == [utc("2021-04-05 03:00"), utc("2021-04-12 03:00")]
    assert rows.quantity.tolist() == [1000.0, 900.0]
    assert rows.stop_price.tolist() == [90.0, 90.0]  # rejected book retains the old stop
    assert result.final_state.holdings == {}
    assert result.final_state.cash == pytest.approx(94_500.0)
    residual = result.exposures[result.exposures.time == utc("2021-04-12 04:00")]
    assert residual.symbol.tolist() == ["AAA"]
    assert residual.weight.tolist() == [pytest.approx(0.9)]
    summary = metrics.summary(result, books, stage=Stage.IS, regimes=None, market=market)
    assert (summary["weeks"], summary["invalid_weeks"], summary["invalid_fraction"]) == (2, 1, 0.5)
    assert summary["breadth"] == 1.0  # the cash target still has one actual residual position
    stops = summary["stops"]
    assert (stops["positions"], stops["stopped"], stops["hit_rate"]) == (2, 1, 0.5)
    assert stops["mean_hours_to_stop"] == 1.0  # from the residual accounting boundary
    assert stops["mean_loss_at_stop"] == pytest.approx(5500.0 / 90_000.0)
    assert stops["stopped_pnl"] == pytest.approx(-5500.0)
    assert stops["counterfactual_no_stop_pnl"] == pytest.approx(-4500.0)
    # Initial cash3h; then invalid interval:0.1 idle1h,0.3 idle1h, cash163h.
    assert stops["cash_drag"] == pytest.approx(166.4 / 336.0)
    json.dumps(summary, allow_nan=False)


def test_residual_acceptance_still_requires_the_supplied_actual_execution_boundary():
    books, market, result = _capped_rejected_book("invalid")
    # A known result schedule alone cannot certify a book omitted by the caller.
    with pytest.raises(ValueError, match="no book"):
        metrics.stop_statistics(result, books[:1], market=market)
    for unknown in (utc("2021-04-05"), utc("2021-04-12 04:00")):
        # The synthetic initial-cash boundary and an arbitrary hour are not executions.
        changed = result.weekly_positions.copy()
        changed.loc[changed.index[-1], "week"] = unknown
        corrupted = dataclasses.replace(result, weekly_positions=changed)
        with pytest.raises(ValueError, match="no book"):
            metrics.stop_statistics(corrupted, books, market=market)
