"""Metrics, the statistics fork and the BTC regime labels of Top-40 V8 (spec §9; plan Task 14).

Expected numbers are worked by hand in the comments beside them. The engine scenarios run with the
participation cap disabled (ruling R-CAP-INF) and, where costs would only obscure the arithmetic, at
a zero cost multiplier.
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8 import metrics, regimes, statistics
from crypto_trade.tournament.v8.engine import (
    EngineConfig,
    EngineState,
    Recorder,
    SimResult,
    WeekBook,
    simulate,
)
from crypto_trade.tournament.v8.market import DelistingExit, MarketData
from crypto_trade.tournament.v8.sdk import Book, Position
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, utc

REPO = Path(__file__).resolve().parents[2]
HOUR = pd.Timedelta(hours=1)
NAN = float("nan")
INF_CAP = dataclasses.replace(
    EngineConfig.from_policy(), participation=math.inf, execution_delay_hours=0
)


# --------------------------------------------------------------------------------------------------
# builders


def _days(start: str, values) -> pd.Series:
    index = pd.date_range(start, periods=len(values), freq="D", tz="UTC", unit="us", name="day")
    return pd.Series(np.asarray(values, dtype=float), index=index, name="return")


def _week(t: str, *positions) -> WeekBook:
    return WeekBook(utc(t), "valid", Book(tuple(Position(*p) for p in positions)))


def _cash_week(t: str) -> WeekBook:
    return WeekBook(utc(t), "invalid", None, "TOO_FEW")


def _flat(n: int, o=100.0, h=101.0, lo=99.0, c=100.0) -> list[list[float]]:
    return [[o] * n, [h] * n, [lo] * n, [c] * n]


def _set(bars: list[list[float]], hours, bar: tuple[float, float, float, float]) -> None:
    for k in hours:
        for field, value in zip(bars, bar, strict=True):
            field[k] = value


def _market(
    bars: dict, *, start="2021-04-05", exits=(), traded=None, terminations=None
) -> MarketData:
    """A market from ``{symbol: [opens, highs, lows, closes]}`` with ample volume."""

    symbols = tuple(bars)
    n = len(bars[symbols[0]][0])
    stack = [np.column_stack([np.asarray(bars[s][i], float) for s in symbols]) for i in range(4)]
    mask = np.ones((n, len(symbols)), bool)
    for s, flags in (traded or {}).items():
        mask[:, symbols.index(s)] = flags
    return MarketData(
        hours=pd.date_range(start, periods=n, freq="h", tz="UTC", unit="us"),
        symbols=symbols,
        open=stack[0],
        high=stack[1],
        low=stack[2],
        close=stack[3],
        quote_volume=np.full((n, len(symbols)), 1e12),
        traded=mask,
        funding_hour=np.zeros(0, dtype=np.int64),
        funding_symbol=np.zeros(0, dtype=np.int64),
        funding_rate=np.zeros(0),
        funding_mark=np.zeros(0),
        exits=tuple(exits),
        minutes=(),
        terminations=dict(terminations or {}),
    )


def _run(books, market: MarketData, *, m: float = 0.0) -> SimResult:
    return simulate(
        books,
        market,
        start=market.hours[0],
        end=market.hours[-1] + HOUR,
        cost_multiplier=m,
        config=INF_CAP,
    )


def _two_weeks() -> tuple[list[WeekBook], MarketData, SimResult]:
    """Two Monday books on AAA and BBB, costs off, equity 100,000.

    Week 1 (2021-04-05): AAA +0.5 (500 at 100, stop 90), BBB -0.5 (-500 at 100, stop 110). The
    Tuesday 10:00 AAA bar (hour 34) opens 95 and dips to 89: a touched stop, filled at 90. AAA then
    trades at 95 through the week. Equity 95,000.

    Week 2 (2021-04-12, hour 168): AAA +0.5 at 95 (500, stop 90.25), BBB -0.5 at 100 (-475: a
    25-unit rebalance buy, stop 105). The Wednesday 06:00 BBB bar (hour 222) opens 107, through the
    105 stop: a gap, filled at 107. BBB then trades at 103. Final equity 91,675.
    """

    n = 336
    aaa, bbb = _flat(n), _flat(n)
    _set(aaa, [34], (95.0, 96.0, 89.0, 92.0))
    _set(aaa, range(35, n), (95.0, 96.0, 94.0, 95.0))
    _set(bbb, [222], (107.0, 108.0, 106.0, 107.0))
    _set(bbb, range(223, n), (103.0, 104.0, 102.0, 103.0))
    market = _market({"AAA": aaa, "BBB": bbb})
    books = [
        _week("2021-04-05", ("AAA", 0.5, 0.10), ("BBB", -0.5, 0.10)),
        _week("2021-04-12", ("AAA", 0.5, 0.05), ("BBB", -0.5, 0.05)),
    ]
    return books, market, _run(books, market)


def _cash_result(daily: pd.Series, *, m: float = 1.0) -> SimResult:
    """A run that never traded but whose equity followed ``daily``: marks inside day d sit at
    E(d + 1), so the midnight marks reproduce ``daily`` exactly."""

    equity = 100_000.0 * np.concatenate(([1.0], np.cumprod(1.0 + daily.to_numpy())))
    hours = pd.date_range(
        daily.index[0] + HOUR, periods=24 * len(daily), freq="h", tz="UTC", unit="us", name="time"
    )
    rec = Recorder()
    return SimResult(
        hourly_equity=pd.Series(np.repeat(equity[1:], 24), index=hours, name="equity"),
        daily_returns=daily,
        fills=rec.fills_frame(),
        events=rec.events_frame(),
        weekly_positions=rec.positions_frame(),
        final_state=EngineState(time=hours[-1], cash=float(equity[-1]), holdings={}, pending={}),
        cost_multiplier=m,
        funding=rec.funding_frame(),
    )


def _mondays(start: str, end: str) -> list[WeekBook]:
    return [_cash_week(str(t)) for t in pd.date_range(start, end, freq="W-MON", tz="UTC")[:-1]]


# --------------------------------------------------------------------------------------------------
# Sharpe, drawdown, CAGR


def test_sharpe_on_a_known_series():
    daily = _days("2021-04-05", [0.01, -0.005, 0.02, 0.0, 0.005])
    # mean 0.006 ; squared deviations 1.6e-5 + 1.21e-4 + 1.96e-4 + 3.6e-5 + 1e-6 = 3.7e-4 ; / 4
    expected = 0.006 / math.sqrt(9.25e-5)
    assert metrics.sharpe(daily) == pytest.approx(expected * math.sqrt(365), rel=1e-12)
    assert metrics.sharpe(daily, days=252) == pytest.approx(expected * math.sqrt(252), rel=1e-12)


def test_sharpe_is_zero_without_dispersion_or_with_fewer_than_two_days():
    # A constant 0.1% has a float std of ~2e-19, not 0: a bare `std == 0` test would report a
    # Sharpe near 1e17 here.
    assert metrics.sharpe(_days("2021-04-05", [0.001] * 10)) == 0.0
    assert metrics.sharpe(_days("2021-04-05", [0.0] * 10)) == 0.0
    assert metrics.sharpe(_days("2021-04-05", [0.05])) == 0.0
    assert metrics.sharpe(_days("2021-04-05", [])) == 0.0


def test_sharpe_agrees_exactly_with_the_statistics_fork():
    rng = np.random.default_rng(14)
    for size in (2, 30, 1092):
        daily = _days("2021-04-05", rng.normal(0.0005, 0.02, size))
        assert metrics.sharpe(daily) == statistics.sharpe_ratio(daily, annualised=True)


@pytest.mark.parametrize("bad", [NAN, math.inf, -1.5])
def test_metrics_refuse_returns_no_engine_can_produce(bad):
    daily = _days("2021-04-05", [0.01, bad, 0.02])
    for function in (metrics.sharpe, metrics.max_drawdown, metrics.cagr):
        with pytest.raises(ValueError, match="daily return"):
            function(daily)


def test_max_drawdown_on_a_v_shape_counts_the_first_day():
    # equity 1, 0.9, 0.81, 0.891, 0.9801, 1.07811: trough 0.81 against the starting 1.0. A drawdown
    # measured from the first close (0.9) would report 0.1.
    daily = _days("2021-04-05", [-0.1, -0.1, 0.1, 0.1, 0.1])
    assert metrics.max_drawdown(daily) == pytest.approx(0.19, rel=1e-12)


def test_max_drawdown_edges():
    assert metrics.max_drawdown(_days("2021-04-05", [0.01, 0.02, 0.0])) == 0.0
    assert metrics.max_drawdown(_days("2021-04-05", [0.1, -1.0, 0.0])) == 1.0  # ruin
    assert metrics.max_drawdown(_days("2021-04-05", [])) == 0.0
    # the deepest of two troughs, each from its own running peak: 1.2 -> 0.84 is 30 %
    daily = _days("2021-04-05", [-0.2, 0.5, -0.3, 0.1])
    assert metrics.max_drawdown(daily) == pytest.approx(0.3, rel=1e-12)


def test_cagr_known_values():
    # 1.21 over 730 days is 10 % a year
    assert metrics.cagr(_days("2021-04-05", [0.21] + [0.0] * 729)) == pytest.approx(0.1)
    assert metrics.cagr(_days("2021-04-05", [0.21] + [0.0] * 729), days=730) == pytest.approx(0.21)
    assert metrics.cagr(_days("2021-04-05", [0.1, -1.0, 0.0])) == -1.0  # ruin
    assert metrics.cagr(_days("2021-04-05", [])) == 0.0


# --------------------------------------------------------------------------------------------------
# folds


def _is_series(seed: int = 7) -> pd.Series:
    start, end = fold_bounds(Stage.IS)[0][0], fold_bounds(Stage.IS)[-1][1]
    days = (end - start).days
    return _days("2021-04-05", np.random.default_rng(seed).normal(0.0003, 0.02, days))


def test_fold_sharpes_are_the_sharpes_of_each_fold():
    daily = _is_series()
    folds = fold_bounds(Stage.IS)
    expected = [
        metrics.sharpe(daily.loc["2021-04-05":"2021-10-03"]),
        metrics.sharpe(daily.loc["2021-10-04":"2022-04-03"]),
        metrics.sharpe(daily.loc["2022-04-04":"2022-10-02"]),
        metrics.sharpe(daily.loc["2022-10-03":"2023-04-02"]),
        metrics.sharpe(daily.loc["2023-04-03":"2023-10-01"]),
        metrics.sharpe(daily.loc["2023-10-02":"2024-03-31"]),
    ]
    assert metrics.fold_sharpes(daily, folds) == expected


def test_a_fold_starts_on_its_first_day_and_ends_before_the_next_fold():
    daily = _is_series()
    folds = fold_bounds(Stage.IS)
    base = metrics.fold_sharpes(daily, folds)

    first_of_fold_1 = daily.copy()
    first_of_fold_1.loc[utc("2021-10-04")] = 0.5
    moved = metrics.fold_sharpes(first_of_fold_1, folds)
    assert moved[0] == base[0] and moved[1] != base[1] and moved[2:] == base[2:]

    last_of_fold_0 = daily.copy()
    last_of_fold_0.loc[utc("2021-10-03")] = 0.5
    moved = metrics.fold_sharpes(last_of_fold_0, folds)
    assert moved[0] != base[0] and moved[1:] == base[1:]


def test_a_fold_with_no_days_has_a_zero_sharpe():
    daily = _is_series().loc[:"2021-10-03"]  # fold 0 only
    assert metrics.fold_sharpes(daily, fold_bounds(Stage.IS))[1:] == [0.0] * 5


def test_positive_folds_are_strictly_positive():
    assert metrics.positive_folds([0.4, 0.0, -0.1, 1e-9, -0.0, 2.0]) == 3
    assert metrics.positive_folds([]) == 0


def test_fold_sharpes_refuse_a_naive_index():
    daily = _is_series()
    daily.index = daily.index.tz_localize(None)
    with pytest.raises(ValueError, match="tz-aware"):
        metrics.fold_sharpes(daily, fold_bounds(Stage.IS))


# --------------------------------------------------------------------------------------------------
# stop statistics


def test_the_two_week_scenario_is_the_one_worked_out():
    _, _, res = _two_weeks()
    fills = res.fills
    assert fills.reason.tolist() == [
        "rebalance",
        "rebalance",
        "stop",
        "rebalance",
        "rebalance",
        "stop_gap",
    ]
    assert fills.time.tolist()[2] == utc("2021-04-06 10:00")  # hour 34
    assert fills.time.tolist()[5] == utc("2021-04-14 06:00")  # hour 222
    assert (fills.price.iloc[2], fills.price.iloc[5]) == (90.0, 107.0)
    assert res.weekly_positions.weight_at_entry.tolist() == [0.5, -0.5, 0.5, -0.5]
    assert res.hourly_equity.iloc[-1] == 91_675.0


def test_stop_statistics_on_an_engine_run():
    books, market, res = _two_weeks()
    stats = metrics.stop_statistics(res, books, market=market)
    assert (stats["positions"], stats["stopped"]) == (4, 2)
    assert stats["hit_rate"] == 0.5
    assert stats["gap_share"] == 0.5  # BBB's gap; AAA's stop was touched
    # AAA (100 - 90) / 100 = 0.10 ; BBB short (107 - 100) / 100 = 0.07
    assert stats["mean_loss_at_stop"] == pytest.approx(0.085, rel=1e-12)
    # AAA Tuesday 10:00 is 34 h after Monday 00:00 ; BBB Wednesday 06:00 is 54 h
    assert stats["mean_hours_to_stop"] == 44.0
    # 500 * (90 - 100) + -475 * (107 - 100) = -5000 - 3325
    assert stats["stopped_pnl"] == pytest.approx(-8325.0, rel=1e-12)
    # held to the week end instead: AAA closes week 1 at 95, BBB the run at 103
    # 500 * (95 - 100) + -475 * (103 - 100) = -2500 - 1425
    assert stats["counterfactual_no_stop_pnl"] == pytest.approx(-3925.0, rel=1e-12)
    # weight 0.5 idle for 168 - 34 = 134 h and for 336 - 222 = 114 h, over 336 h
    assert stats["cash_drag"] == pytest.approx((0.5 * 134 + 0.5 * 114) / 336, rel=1e-12)


def test_the_counterfactual_needs_the_market():
    books, _, res = _two_weeks()
    stats = metrics.stop_statistics(res, books)
    assert stats["counterfactual_no_stop_pnl"] is None
    assert stats["stopped_pnl"] == pytest.approx(-8325.0, rel=1e-12)


def test_the_counterfactual_refuses_a_market_shorter_than_the_run():
    books, market, res = _two_weeks()
    short = _market({"AAA": _flat(200), "BBB": _flat(200)})
    with pytest.raises(ValueError, match="cover"):
        metrics.stop_statistics(res, books, market=short)
    assert market.hours[-1] > short.hours[-1]


def test_stop_statistics_without_a_stop():
    market = _market({"AAA": _flat(168), "BBB": _flat(168)})
    books = [_week("2021-04-05", ("AAA", 0.5, 0.10), ("BBB", -0.5, 0.10))]
    stats = metrics.stop_statistics(_run(books, market), books)
    assert (stats["positions"], stats["stopped"], stats["hit_rate"]) == (2, 0, 0.0)
    assert stats["gap_share"] is None
    assert stats["mean_loss_at_stop"] is None and stats["mean_hours_to_stop"] is None
    assert stats["stopped_pnl"] == 0.0 and stats["counterfactual_no_stop_pnl"] == 0.0
    assert stats["cash_drag"] == 0.0


def test_gap_share_counts_the_stops_that_gapped():
    """Three stops in one week: AAA and BBB longs touched at 90 (hours 10 and 20), CCC short gapped
    open at 112 through its 110 stop (hour 30). One of three gapped."""

    aaa, bbb, ccc = _flat(168), _flat(168), _flat(168)
    _set(aaa, [10], (95.0, 96.0, 89.0, 92.0))
    _set(aaa, range(11, 168), (92.0, 93.0, 91.0, 92.0))
    _set(bbb, [20], (95.0, 96.0, 89.0, 92.0))
    _set(bbb, range(21, 168), (92.0, 93.0, 91.0, 92.0))
    _set(ccc, range(30, 168), (112.0, 113.0, 111.0, 112.0))
    market = _market({"AAA": aaa, "BBB": bbb, "CCC": ccc})
    books = [_week("2021-04-05", ("AAA", 0.4, 0.10), ("BBB", 0.3, 0.10), ("CCC", -0.3, 0.10))]
    res = _run(books, market)
    assert res.fills.reason.tolist()[3:] == ["stop", "stop", "stop_gap"]
    stats = metrics.stop_statistics(res, books, market=market)
    assert (stats["positions"], stats["stopped"], stats["hit_rate"]) == (3, 3, 1.0)
    assert stats["gap_share"] == pytest.approx(1 / 3)
    # losses 0.10, 0.10 and (112 - 100) / 100 ; hours 10, 20 and 30
    assert stats["mean_loss_at_stop"] == pytest.approx(0.32 / 3, rel=1e-12)
    assert stats["mean_hours_to_stop"] == 20.0
    # 400 * (92 - 100) + 300 * (92 - 100) + -300 * (112 - 100), all three held to the run end
    assert stats["counterfactual_no_stop_pnl"] == pytest.approx(-9200.0, rel=1e-12)
    assert stats["stopped_pnl"] == pytest.approx(-4000.0 - 3000.0 - 3600.0, rel=1e-12)


def test_cash_drag_counts_cash_weeks_and_ignores_rebalance_trades():
    """Week 1 holds all of AAA (idle 0). Week 2 sells half at its rebalance, a trade the week's
    snapshot weight (0.5) already reflects, so it frees nothing mid-week: idle 0.5 for 168 h. Week 3
    is a cash week: idle 1.0 for 168 h."""

    market = _market({"AAA": _flat(504)})
    books = [
        _week("2021-04-05", ("AAA", 1.0, 0.10)),
        _week("2021-04-12", ("AAA", 0.5, 0.10)),
        _cash_week("2021-04-19"),
    ]
    res = _run(books, market)
    assert res.fills.reason.tolist() == ["rebalance"] * 3
    stats = metrics.stop_statistics(res, books)
    assert stats["cash_drag"] == pytest.approx((0.0 * 168 + 0.5 * 168 + 1.0 * 168) / 504)


def test_a_capped_stop_is_finished_by_its_pending_remainder():
    """The Monday 10:00 stop at 90 is capped at 24,000 (0.1 % of the 24 hours of 1e6 quote volume
    before it): 266.67 of the 500 units sell at the stop and the 233.33 left are sold as a pending
    reduction at the 11:00 open, 92. All 500 units are the stop's exit."""

    n = 48
    bars = _flat(n)
    _set(bars, [34], (95.0, 96.0, 89.0, 92.0))
    _set(bars, range(35, n), (92.0, 93.0, 91.0, 92.0))
    volume = np.full((n, 1), 1e12)
    volume[10:34] = 1e6  # the 24 hours the 10:00 cap reads
    market = dataclasses.replace(_market({"AAA": bars}, start="2021-04-04"), quote_volume=volume)
    books = [_week("2021-04-05", ("AAA", 0.5, 0.10))]
    res = simulate(
        books,
        market,
        start=utc("2021-04-05"),
        end=market.hours[-1] + HOUR,
        cost_multiplier=0.0,
        config=dataclasses.replace(EngineConfig.from_policy(), execution_delay_hours=0),
    )
    at_stop = 24_000 / 90
    rest = 500 - at_stop
    assert res.fills.reason.tolist() == ["rebalance", "stop", "pending"]
    assert res.fills.quantity.tolist()[1:] == pytest.approx([-at_stop, -rest])
    stats = metrics.stop_statistics(res, books, market=market)
    assert (stats["stopped"], stats["gap_share"], stats["mean_hours_to_stop"]) == (1, 0.0, 10.0)
    # 266.67 at 90 and 233.33 at 92, against the 100 entry
    assert stats["stopped_pnl"] == pytest.approx(at_stop * (90 - 100) + rest * (92 - 100))
    # all 500 held to the run end instead, at its last close (92)
    assert stats["counterfactual_no_stop_pnl"] == pytest.approx(500 * (92 - 100))
    exit_price = (at_stop * 90 + rest * 92) / 500
    assert stats["mean_loss_at_stop"] == pytest.approx((100 - exit_price) / 100)


def test_a_pending_sale_before_the_stop_is_not_part_of_its_exit():
    """Week 2 halves AAA, but AAA does not trade at the Monday open: the 500-unit sale waits and
    fills at 01:00. The stop at 90 fires on Wednesday 04:00 on the 500 left: those 500 are the stop
    exit, not the sale before it."""

    n = 336
    bars = _flat(n)
    _set(bars, [168], (NAN, NAN, NAN, NAN))
    _set(bars, [220], (95.0, 96.0, 89.0, 92.0))
    _set(bars, range(221, n), (92.0, 93.0, 91.0, 92.0))
    market = _market({"AAA": bars}, traded={"AAA": [k != 168 for k in range(n)]})
    books = [_week("2021-04-05", ("AAA", 1.0, 0.10)), _week("2021-04-12", ("AAA", 0.5, 0.10))]
    res = _run(books, market)
    assert res.fills.reason.tolist() == ["rebalance", "pending", "stop"]
    stats = metrics.stop_statistics(res, books, market=market)
    # entry 100 (week 2 rebases at the last traded close); 500 stopped at 90; 52 h after Monday
    assert stats["stopped_pnl"] == pytest.approx(500 * (90 - 100))
    assert stats["counterfactual_no_stop_pnl"] == pytest.approx(500 * (92 - 100))
    assert (stats["mean_loss_at_stop"], stats["mean_hours_to_stop"]) == (0.1, 52.0)


def test_stop_statistics_need_a_run_that_starts_at_a_rebalance():
    books, _, res = _two_weeks()
    with pytest.raises(ValueError, match="rebalance"):
        metrics.stop_statistics(res, books[1:])
    with pytest.raises(ValueError, match="no book"):
        metrics.stop_statistics(res, books[:1])


# --------------------------------------------------------------------------------------------------
# summary


def test_summary_on_an_engine_run():
    books, market, res = _two_weeks()
    labels = pd.Series(
        ["bull"] * 7 + ["bear"] * 7, index=res.daily_returns.index, dtype="str", name="regime"
    )
    s = metrics.summary(res, books, stage=Stage.IS, regimes=labels, market=market)
    daily = res.daily_returns
    assert daily.tolist() == pytest.approx([0.0, -0.05] + [0.0] * 7 + [-0.035] + [0.0] * 4)
    assert (s["stage"], s["cost_multiplier"], s["days"]) == ("is", 0.0, 14)
    assert s["sharpe"] == metrics.sharpe(daily)
    assert s["max_dd"] == pytest.approx(0.08325, rel=1e-12)  # 1 - 91675 / 100000
    assert s["cagr"] == pytest.approx(0.91675 ** (365 / 14) - 1.0, rel=1e-12)
    assert s["calmar"] == pytest.approx(s["cagr"] / s["max_dd"], rel=1e-12)
    assert s["vol"] == pytest.approx(float(daily.std(ddof=1)) * math.sqrt(365), rel=1e-12)
    # a partial IS run (the kit's one-fold eval): only fold 0 has days
    assert s["fold_days"] == [14, 0, 0, 0, 0, 0]
    assert s["fold_sharpes"] == metrics.fold_sharpes(daily, fold_bounds(Stage.IS))
    assert s["positive_folds"] == 0
    # |notional| / start-of-hour equity: 50000 + 50000 (first hour: its own mark, 100000) and the
    # 45000 stop on 100000, then 2500 + 47500 and the 50825 stop on 95000; one-way is half
    assert s["turnover"] == pytest.approx(0.5 * (1.95 + 53_325 / 95_000) * 365 / 14, rel=1e-12)
    assert s["cost_drag"] == 0.0
    assert s["breadth"] == 2.0
    assert s["long_share"] == 0.5
    # P&L: AAA -5000 (the 500 still held count at their 95 entry), BBB -3325
    assert s["effective_contributors"] == pytest.approx(8325**2 / (5000**2 + 3325**2))
    assert (s["weeks"], s["invalid_weeks"], s["invalid_fraction"]) == (2, 0, 0.0)
    assert (s["delisting_events"], s["no_notice_events"], s["residual_events"]) == (0, 0, 0)
    assert s["ruined"] is False
    assert s["regime_cells"] == regimes.regime_cells(daily, labels)
    assert s["stops"] == metrics.stop_statistics(res, books, market=market)
    json.dumps(s, allow_nan=False)


def test_summary_normalises_costs_and_turnover_by_the_start_of_hour_equity():
    """At 1x: 1000 AAA bought at 100 for 75 of costs, the first mark is 99925. A day later the book
    halves: 500.375 sold at 100 for 37.528125, against the 99925 equity at that hour's start. The
    first hour has no earlier mark, so its fills are normalised by its own closing mark."""

    market = _market({"AAA": _flat(48)})
    books = [_week("2021-04-05", ("AAA", 1.0, 0.5)), _week("2021-04-06", ("AAA", 0.5, 0.5))]
    res = _run(books, market, m=1.0)
    assert res.fills.notional.tolist() == [100_000.0, pytest.approx(50_037.5)]
    s = metrics.summary(res, books, stage=Stage.IS, regimes=None, market=market)
    per_year = 365 / 2
    assert s["turnover"] == pytest.approx(0.5 * (100_000 + 50_037.5) / 99_925 * per_year)
    assert s["cost_drag"] == pytest.approx((75 + 37.528125) / 99_925 * per_year)
    assert s["regime_cells"] is None


def test_summary_counts_invalid_weeks():
    market = _market({"AAA": _flat(6)})
    books = [_week("2021-04-05", ("AAA", 1.0, 0.6)), _cash_week("2021-04-05 02:00")]
    s = metrics.summary(_run(books, market), books, stage=Stage.IS, regimes=None, market=market)
    assert (s["weeks"], s["invalid_weeks"], s["invalid_fraction"]) == (2, 1, 0.5)
    assert s["breadth"] == 0.5  # one position, then none


def _exit(symbol="AAA", notice="n1", settlement=None) -> DelistingExit:
    return DelistingExit(
        notice_id=notice,
        symbol=symbol,
        announced_at=utc("2021-04-05 10:26:13"),
        exit_time=utc("2021-04-05 10:31:13"),
        exit_price=None,
        settlement_at=None if settlement is None else utc(settlement),
    )


def test_a_deferred_delisting_is_one_delisting_event():
    """No 1m data: the 10:31 exit defers to the 11:00 open. The engine logs the deferral and the
    deferred fill, two events of one delisting."""

    bars = _flat(13, lo=95.0)
    _set(bars, [11], (96.0, 97.0, 95.5, 96.0))
    market = _market({"AAA": bars}, exits=[_exit()])
    books = [_week("2021-04-05", ("AAA", 1.0, 0.10))]
    res = _run(books, market)
    assert (res.events.kind == "delisting").sum() == 2
    s = metrics.summary(res, books, stage=Stage.IS, regimes=None, market=market)
    assert (s["delisting_events"], s["no_notice_events"], s["residual_events"]) == (1, 0, 0)


def test_a_settlement_residual_is_counted_with_its_delisting():
    """The deferred close never finds a traded open (AAA stops trading at 11:00): the 13:30
    settlement closes the residual, a DELIVERY_RESIDUAL_POSITION incident."""

    n = 16
    bars = _flat(n, lo=95.0)
    _set(bars, range(11, n), (NAN, NAN, NAN, NAN))
    traded = {"AAA": [k <= 10 for k in range(n)]}
    market = _market({"AAA": bars}, exits=[_exit(settlement="2021-04-05 13:30")], traded=traded)
    books = [_week("2021-04-05", ("AAA", 0.5, 0.10))]
    s = metrics.summary(_run(books, market), books, stage=Stage.IS, regimes=None, market=market)
    assert (s["delisting_events"], s["no_notice_events"], s["residual_events"]) == (1, 0, 1)


def test_a_no_notice_termination_is_counted():
    n = 140
    bars = _flat(n, lo=95.0)
    _set(bars, range(133, n), (NAN, NAN, NAN, NAN))
    hours = pd.date_range("2021-04-05", periods=n, freq="h", tz="UTC", unit="us")
    market = _market(
        {"AAA": bars},
        traded={"AAA": [k <= 132 for k in range(n)]},
        terminations={"AAA": hours[132]},
    )
    books = [_week("2021-04-05", ("AAA", 1.0, 0.30))]
    s = metrics.summary(_run(books, market), books, stage=Stage.IS, regimes=None, market=market)
    assert (s["delisting_events"], s["no_notice_events"], s["residual_events"]) == (0, 1, 0)


def test_summary_of_a_cash_run_is_strict_json():
    daily = _days("2021-04-05", [0.0] * 14)
    res = _cash_result(daily)
    books = _mondays("2021-04-05", "2021-04-26")
    market = _market({"AAA": _flat(24 * 14)})
    s = metrics.summary(res, books, stage=Stage.IS, regimes=None, market=market)
    assert (s["sharpe"], s["max_dd"], s["cagr"], s["vol"]) == (0.0, 0.0, 0.0, 0.0)
    assert s["sortino"] is None and s["calmar"] is None  # no losing day, no drawdown
    assert s["long_share"] is None and s["effective_contributors"] == 0.0
    assert s["stops"]["hit_rate"] is None and s["stops"]["cash_drag"] == 1.0
    assert (s["weeks"], s["invalid_weeks"]) == (2, 2)
    json.dumps(s, allow_nan=False)


def test_sortino_uses_the_downside_deviation():
    daily = _days("2021-04-05", [0.02, -0.01, 0.03, -0.02, 0.0])
    res = _cash_result(daily)
    books, market = _mondays("2021-04-05", "2021-04-12"), _market({"AAA": _flat(24 * 5)})
    s = metrics.summary(res, books, stage=Stage.IS, regimes=None, market=market)
    # mean 0.004 ; downside sqrt((0.01^2 + 0.02^2) / 5) = sqrt(1e-4)
    assert s["sortino"] == pytest.approx(0.004 / 0.01 * math.sqrt(365), rel=1e-12)


def test_summary_without_folds_outside_is_and_holdout():
    books, _, res = _two_weeks()
    s = metrics.summary(res, books, stage=Stage.CATCHUP, regimes=None)
    assert (s["fold_sharpes"], s["fold_days"], s["positive_folds"]) == ([], [], None)


def test_summary_refuses_days_outside_its_stage():
    books, market, res = _two_weeks()
    with pytest.raises(ValueError, match="holdout stage"):
        metrics.summary(res, books, stage=Stage.HOLDOUT, regimes=None, market=market)


def test_is_and_holdout_summaries_need_the_market():
    """A scored run's no-stop counterfactual can never be silently missing. Off the scored stages
    the market stays optional, and a counterfactual without one is None."""

    books, _, res = _two_weeks()
    for stage in (Stage.IS, Stage.HOLDOUT):
        with pytest.raises(ValueError, match="needs the market"):
            metrics.summary(res, books, stage=stage, regimes=None)
    s = metrics.summary(res, books, stage=Stage.CATCHUP, regimes=None)
    assert s["stops"]["counterfactual_no_stop_pnl"] is None


def test_a_market_must_cover_the_whole_run():
    """Checked up front, so a market that misses part of the run is refused even when no stop
    needs a price from it."""

    market = _market({"AAA": _flat(168), "BBB": _flat(168)})
    books = [_week("2021-04-05", ("AAA", 0.5, 0.10), ("BBB", -0.5, 0.10))]
    res = _run(books, market)
    assert not res.fills.reason.isin(metrics.STOP_REASONS).any()
    for short in (
        _market({"AAA": _flat(167), "BBB": _flat(167)}),
        _market({"AAA": _flat(168), "BBB": _flat(168)}, start="2021-04-05 01:00"),
    ):
        with pytest.raises(ValueError, match="cover"):
            metrics.summary(res, books, stage=Stage.IS, regimes=None, market=short)


# --------------------------------------------------------------------------------------------------
# the statistics fork


@pytest.mark.parametrize(
    ("count", "dispersion"),
    [(-1, 0.4), (True, 0.4), (2.0, 0.4), (12, -0.1), (12, NAN), (12, math.inf)],
)
def test_deflated_sharpe_refuses_impossible_inputs(count, dispersion):
    daily = _days("2021-04-05", [0.01, -0.02, 0.03, 0.0])
    with pytest.raises(ValueError, match="trial"):
        metrics.deflated_sharpe(daily, trial_count=count, trial_sharpe_dispersion=dispersion)


# --------------------------------------------------------------------------------------------------
# BTC regime labels


def _btc_path() -> pd.Series:
    """400 daily closes: +0.5 % a day (days 1-99), -0.5 % (100-199), alternating +10 % / -10 %
    (200-259, up on even days), then flat."""

    returns = [0.0] + [0.005] * 99 + [-0.005] * 100
    returns += [0.10 if k % 2 == 0 else -0.10 for k in range(200, 260)] + [0.0] * 140
    closes = 30_000.0 * np.cumprod(1.0 + np.asarray(returns))
    index = pd.date_range("2021-01-01", periods=len(closes), freq="D", tz="UTC", unit="us")
    return pd.Series(closes, index=index, name="close")


def _label(labels: pd.Series, day: int):
    value = labels.iloc[day]
    return None if pd.isna(value) else value


def test_btc_regime_labels_on_a_synthetic_path():
    """The label of day d reads returns r_(d-60) .. r_(d-1) (trend) and r_(d-30) .. r_(d-1) (vol),
    where r_k = close_k / close_(k-1) - 1: the stats of day d - 1, lagged one day.

    - day 61 is the first with a full 60-return window;
    - day 100 is the first down day and is still bull: its window ends at day 99;
    - with u up days in the window the trend is 1.005^u * 0.995^(60-u) - 1: above +10 % for u >= 40
      (day 120), chop for u in 20..39 (days 121-140), below -10 % from u = 19 (day 141);
    - five +-10 % days in the vol window give 0.798 annualised, six give 0.870 (day 206);
    - the vol window holds six of them up to day 284 and five on day 285;
    - from day 320 both windows are flat: chop."""

    labels = regimes.btc_regime_labels(_btc_path())
    assert labels.name == "regime"
    assert [_label(labels, d) for d in (0, 30, 60)] == [None, None, None]
    expected = {
        61: "bull",
        100: "bull",
        120: "bull",
        121: "chop",
        140: "chop",
        141: "bear",
        205: "bear",
        206: "stress",
        240: "stress",
        284: "stress",
        285: "bear",
        320: "chop",
        399: "chop",
    }
    assert {d: _label(labels, d) for d in expected} == expected
    assert set(labels.dropna()) == {"bull", "bear", "chop", "stress"}
    assert labels.index.equals(_btc_path().index)


def test_btc_regime_labels_are_lagged_one_day():
    closes = _btc_path()
    base = regimes.btc_regime_labels(closes)
    shocked = closes.copy()
    shocked.iloc[150] *= 1.6  # r_150 = +59 %, r_151 = -37.5 %
    moved = regimes.btc_regime_labels(shocked)
    assert moved.iloc[:151].equals(base.iloc[:151])  # day 150 cannot see its own close
    assert (base.iloc[151], moved.iloc[151]) == ("bear", "stress")


def test_btc_regime_labels_reproduce_v6():
    """V6's labels (reports-top40-v6/common/btc_regimes.csv) were written from the BTC daily
    returns beside them, on a history that started earlier. Rebuilt as closes, every day V8 can
    label (all but the first 60) gets V6's label."""

    common = REPO / "reports-top40-v6" / "common"
    if (
        not common.is_dir()
    ):  # a partial copy of the checkout (a scratch tree) may lack the V6 reports
        pytest.skip(f"{common} is absent: V6's labels are not here to compare with")
    frame = pd.read_csv(common / "btc_daily_returns.csv")
    index = pd.DatetimeIndex(pd.to_datetime(frame["date"], utc=True))
    base = pd.DatetimeIndex([index[0] - pd.Timedelta(days=1)]).append(index)
    closes = pd.Series(
        np.concatenate(([1.0], np.cumprod(1.0 + frame["btc_return"].to_numpy()))), index=base
    )
    v6 = regimes.load_regime_labels(common / "btc_regimes.csv")
    ours = regimes.btc_regime_labels(closes).iloc[1:]
    assert ours.index.equals(v6.index)
    assert ours.isna().sum() == 60 and ours.iloc[:60].isna().all()
    defined = ours.notna()
    assert (ours[defined] == v6[defined]).all()
    assert defined.sum() == 2161


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda s: s.drop(s.index[10]), "contiguous"),
        (lambda s: s.set_axis(s.index.tz_localize(None)), "UTC"),
        (lambda s: s.set_axis(s.index + pd.Timedelta(hours=1)), "midnight"),
        (lambda s: s.where(s.index != s.index[5], 0.0), "positive"),
        (lambda s: s.where(s.index != s.index[5], NAN), "positive"),
    ],
)
def test_btc_regime_labels_refuse_malformed_closes(mutate, match):
    with pytest.raises(ValueError, match=match):
        regimes.btc_regime_labels(mutate(_btc_path()))


def test_regime_cells_report_every_label_and_gate_short_cells():
    daily = _days("2021-04-05", np.random.default_rng(3).normal(0.001, 0.02, 100))
    labels = pd.Series(
        ["bull"] * 40 + ["bear"] * 35 + ["chop"] * 25, index=daily.index, dtype="str"
    )
    labels.iloc[0] = NAN  # an unlabelled day belongs to no cell
    cells = regimes.regime_cells(daily, labels)
    assert [c["label"] for c in cells] == list(regimes.LABELS)
    by = {c["label"]: c for c in cells}
    assert (by["bull"]["days"], by["bear"]["days"], by["chop"]["days"]) == (39, 35, 25)
    bull = daily.iloc[1:40]
    assert by["bull"]["counts"] is True
    assert by["bull"]["sharpe"] == statistics.sharpe_ratio(bull, annualised=True)
    assert by["bull"]["annualised_return"] == pytest.approx(
        float((1.0 + bull).prod()) ** (365 / 39) - 1.0, rel=1e-12
    )
    assert by["chop"] == {
        "label": "chop",
        "days": 25,
        "sharpe": None,
        "annualised_return": None,
        "counts": False,
    }
    assert by["stress"] == {
        "label": "stress",
        "days": 0,
        "sharpe": None,
        "annualised_return": None,
        "counts": False,
    }
    # a cell with exactly min_days days counts
    assert regimes.regime_cells(daily, labels, min_days=25)[2]["counts"] is True
    assert regimes.regime_cells(daily, labels, min_days=26)[2]["counts"] is False
    json.dumps(cells, allow_nan=False)


def test_regime_cells_refuse_unknown_labels_and_naive_indexes():
    daily = _days("2021-04-05", [0.01] * 40)
    with pytest.raises(ValueError, match="unknown"):
        regimes.regime_cells(daily, pd.Series(["moon"] * 40, index=daily.index, dtype="str"))
    naive = pd.Series(["bull"] * 40, index=daily.index.tz_localize(None), dtype="str")
    with pytest.raises(ValueError, match="tz-aware"):
        regimes.regime_cells(daily, naive)


def test_search_sensitivity_discloses_multiplicity_and_penalizes_additional_search():
    daily = pd.Series(
        np.random.default_rng(87).normal(0.0004, 0.012, 730),
        index=pd.date_range("2021-04-05", periods=730, tz="UTC"),
    )
    report = metrics.search_sensitivity(daily, observed_trials=3, field_size=15)
    assert report["observed_trials_lower_bound"] == 3
    assert report["field_size"] == 15 and report["historical_validation"] is True
    scenarios = report["scenarios"]
    assert {(s["trial_count"], s["annual_sharpe_dispersion"]) for s in scenarios} == {
        (n, dispersion) for n in (3, 15, 30, 300) for dispersion in (0.25, 0.5, 1.0)
    }
    # Holding the return series and dispersion fixed, additional search cannot improve DSR.
    for dispersion in (0.25, 0.5, 1.0):
        ordered = sorted(
            (s["trial_count"], s["probability"])
            for s in scenarios
            if s["annual_sharpe_dispersion"] == dispersion
        )
        probabilities = [p for _, p in ordered]
        assert all(p is not None and 0 <= p <= 1 for p in probabilities)
        assert all(a >= b for a, b in zip(probabilities, probabilities[1:]))
