"""Golden tests for the V8 event engine (spec §4; plan Task 13).

Every expected number is computed by hand in the comment beside it. Costs at 1x are 7.5 bps per side
(fee 5 + slippage 2.5), 12.5 bps on a stop fill (+5) and 32.5 bps on a delisting fill (+25). Golden
cases with no prior-24h volume use an infinite participation (ruling R-CAP-INF): a finite cap over
an empty history is 0, so nothing would fill. The cases that test the cap use the policy's 0.1 % of
an explicit prior-24h volume.
"""

from __future__ import annotations

import dataclasses
import json
import math

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v8.engine import (
    EVENT_KINDS,
    FILL_REASONS,
    EngineConfig,
    EngineState,
    Holding,
    Recorder,
    WeekBook,
    initial_state,
    rebalance,
    simulate,
    step_hour,
)
from crypto_trade.tournament.v8.market import (
    DelistingExit,
    MarketData,
    MinuteWindow,
    floor_hour_index,
)
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk import Book, Position
from crypto_trade.tournament.v8.windows import utc

HOUR = pd.Timedelta(hours=1)
POLICY_CFG = dataclasses.replace(EngineConfig.from_policy(), execution_delay_hours=0)
INF_CAP = dataclasses.replace(POLICY_CFG, participation=math.inf)
NAN = float("nan")


# --------------------------------------------------------------------------------------------------
# builders


def _close(value: float):
    """Equal up to float rounding on 1e5-sized sums: tight enough to see 0.1 of funding."""

    return pytest.approx(value, rel=0.0, abs=1e-9)


def _hours(start: str, n: int) -> pd.DatetimeIndex:
    return pd.date_range(start, periods=n, freq="h", tz="UTC", unit="us")


def _col(values) -> np.ndarray:
    return np.asarray(values, dtype=float).reshape(-1, 1)


def _mkt(
    opens,
    highs,
    lows,
    closes,
    *,
    start="2021-04-05",
    qv=1e12,
    funding=(),
    traded=None,
    exits=(),
    minutes=(),
    terminations=None,
) -> MarketData:
    """A one-symbol (AAA) market. ``funding`` rows are (hour index, symbol index, rate, mark)."""

    n = len(opens)
    f = np.asarray(funding, dtype=float).reshape(-1, 4) if len(funding) else np.zeros((0, 4))
    volume = np.full((n, 1), float(qv)) if np.isscalar(qv) else _col(qv)
    mask = np.ones((n, 1), bool) if traded is None else np.asarray(traded, bool).reshape(-1, 1)
    return MarketData(
        hours=_hours(start, n),
        symbols=("AAA",),
        open=_col(opens),
        high=_col(highs),
        low=_col(lows),
        close=_col(closes),
        quote_volume=volume,
        traded=mask,
        funding_hour=f[:, 0].astype(int),
        funding_symbol=f[:, 1].astype(int),
        funding_rate=f[:, 2],
        funding_mark=f[:, 3],
        exits=tuple(exits),
        minutes=tuple(minutes),
        terminations=dict(terminations or {}),
    )


def _panel(
    bars: dict, *, start="2021-04-05", qv=1e12, traded=None, funding=(), exits=(), minutes=()
) -> MarketData:
    """A multi-symbol market from ``{symbol: (opens, highs, lows, closes)}``."""

    symbols = tuple(bars)
    n = len(next(iter(bars.values()))[0])
    stack = [
        np.column_stack([np.asarray(bars[s][i], dtype=float) for s in symbols]) for i in range(4)
    ]
    mask = np.ones((n, len(symbols)), bool)
    for s, flags in (traded or {}).items():
        mask[:, symbols.index(s)] = flags
    f = np.asarray(funding, dtype=float).reshape(-1, 4) if len(funding) else np.zeros((0, 4))
    return MarketData(
        hours=_hours(start, n),
        symbols=symbols,
        open=stack[0],
        high=stack[1],
        low=stack[2],
        close=stack[3],
        quote_volume=np.full((n, len(symbols)), float(qv)),
        traded=mask,
        funding_hour=f[:, 0].astype(int),
        funding_symbol=f[:, 1].astype(int),
        funding_rate=f[:, 2],
        funding_mark=f[:, 3],
        exits=tuple(exits),
        minutes=tuple(minutes),
        terminations={},
    )


def _flat(n: int, price: float = 100.0, spread: float = 1.0) -> tuple[list, list, list, list]:
    return [price] * n, [price + spread] * n, [price - spread] * n, [price] * n


def _week(t, *positions, status="valid"):
    return WeekBook(utc(t), status, Book(tuple(Position(*p) for p in positions)))


def _cash_week(t, status="invalid", detail="TOO_FEW"):
    lost = status == "timeout"  # a timeout week is always lost (Task 34 polish)
    return WeekBook(utc(t), status, None, detail, lost, "timeout" if lost else "")


def _run(books, mkt, *, config=INF_CAP, m=1.0, start=None, end=None, state=None):
    start = mkt.hours[0] if start is None else utc(start)
    end = mkt.hours[-1] + HOUR if end is None else utc(end)
    return simulate(books, mkt, start=start, end=end, cost_multiplier=m, config=config, state=state)


def _minutes(notice_id, start, n, overrides=None, *, symbol="AAA") -> MinuteWindow:
    """``n`` one-minute bars from ``start``: open 98, high 98.5, low 97.5, 10 trades, except where
    ``overrides`` ({"HH:MM": {field: value}}) says otherwise."""

    times = pd.date_range(start, periods=n, freq="min", tz="UTC", unit="us")
    fields = {
        "open": np.full(n, 98.0),
        "high": np.full(n, 98.5),
        "low": np.full(n, 97.5),
        "trades": np.full(n, 10.0),
    }
    day = start[:10]
    for stamp, values in (overrides or {}).items():
        i = times.get_loc(utc(f"{day} {stamp}"))
        for name, value in values.items():
            fields[name][i] = value
    return MinuteWindow(notice_id, symbol, times, **fields)


def _periodic_volume(n: int) -> list[float]:
    """Prior-24h quote volume: 1e9 an hour on day 0 (an uncapped entry on the Monday open), then
    625,000 an hour for 16 hours of every day. Every 24h window from hour 48 sums to exactly 1e7,
    so the policy cap is 0.001 * 1e7 = $10,000 per symbol-hour."""

    return [1e9 if k < 24 else (625_000.0 if k % 24 < 16 else 0.0) for k in range(n)]


def _fills(res, reason=None):
    fills = res.fills if reason is None else res.fills[res.fills.reason == reason]
    return fills.reset_index(drop=True)


# --------------------------------------------------------------------------------------------------
# stops


def test_long_stop_touched_fills_at_stop():
    mkt = _mkt([100, 100, 100], [101, 101, 101], [99, 89, 95], [100, 90, 96])
    res = simulate(
        [_week("2021-04-05", ("AAA", 1.0, 0.10))],
        mkt,
        start=utc("2021-04-05"),
        end=utc("2021-04-05 03:00"),
        cost_multiplier=1.0,
        config=INF_CAP,
    )
    stop = res.fills[res.fills.reason == "stop"].iloc[0]
    assert stop.price == 90.0 and stop.quantity == -1000.0
    assert stop.time == utc("2021-04-05 01:00")
    # entry cost 100000*7.5e-4=75 ; exit cost 90000*12.5e-4=112.5
    assert res.hourly_equity.iloc[-1] == pytest.approx(100000 - 75 - 100000 + 90000 - 112.5)
    # 00:00 marks 1000 units at the 100 close: -75 + 100000 = 99925; flat after the stop
    assert list(res.hourly_equity) == [_close(99925.0), _close(89812.5), _close(89812.5)]
    assert res.hourly_equity.index[0] == utc("2021-04-05 01:00")  # indexed by hour END
    assert stop.cost == _close(112.5)
    assert list(res.events.kind) == ["stop"]
    assert res.final_state.holdings == {} and res.final_state.pending == {}


def test_long_stop_gap_fills_at_open():
    # 01:00 opens at 85, below the 90 stop: fill at min(85, 90) = 85, reason stop_gap
    mkt = _mkt([100, 85, 90], [101, 86, 91], [99, 84, 89], [100, 85, 90])
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt)
    stop = _fills(res, "stop_gap").iloc[0]
    assert (stop.price, stop.quantity, stop.time) == (85.0, -1000.0, utc("2021-04-05 01:00"))
    assert _fills(res, "stop").empty
    # entry 75 ; exit 85000*12.5e-4 = 106.25 ; -75 + 85000 - 106.25 = 84818.75
    assert res.hourly_equity.iloc[-1] == _close(84818.75)


def test_short_stop_touched_and_gap():
    # short 1000 at 100 with d=0.125: stop at 100*1.125 = 112.5 (exact in binary)
    book = [_week("2021-04-05", ("AAA", -1.0, 0.125))]

    touched = _run(book, _mkt([100, 100, 100], [101, 113, 101], [99, 99, 99], [100, 105, 100]))
    stop = _fills(touched, "stop").iloc[0]
    assert (stop.price, stop.quantity) == (112.5, 1000.0)  # max(open 100, 112.5)
    # sell: cash 100000 + 100000 - 75 = 199925 ; buy back 112500 + 112500*12.5e-4 = 140.625
    assert touched.hourly_equity.iloc[-1] == _close(199925 - 112500 - 140.625)  # 87284.375

    gapped = _run(book, _mkt([100, 115, 100], [101, 116, 101], [99, 114, 99], [100, 115, 100]))
    stop = _fills(gapped, "stop_gap").iloc[0]
    assert (stop.price, stop.quantity) == (115.0, 1000.0)  # max(open 115, 112.5)
    # 199925 - 115000 - 115000*12.5e-4 (143.75) = 84781.25
    assert gapped.hourly_equity.iloc[-1] == _close(84781.25)


def test_capped_stop_remainder_stays_armed():
    """A stop clipped by the participation cap leaves its remainder pending. The remainder keeps the
    stop armed: while the bar still touches it, the stop fills again (with the stop surcharge); once
    the price is back above it, the remainder is retried at the open as a plain pending reduction.
    (The literal reading of rules 3b-3c; it is the more conservative one.)"""

    n = 60
    o, h, lo, c = _flat(n, 100.0, 0.5)
    for k in (48, 49):  # gap to 80 for two hours, below the 90 stop
        o[k], h[k], lo[k], c[k] = 80.0, 81.0, 79.0, 80.0
    mkt = _mkt(o, h, lo, c, start="2021-04-04", qv=_periodic_volume(n))
    res = _run(
        [_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt, config=POLICY_CFG, start="2021-04-05"
    )
    exits = _fills(res).iloc[1:]
    # cap $10k: 10000/80 = 125 units at each gapped open; then 10000/100 = 100 units an hour
    assert list(exits.reason) == ["stop_gap", "stop_gap"] + ["pending"] * 8
    assert list(exits.quantity) == [-125.0, -125.0] + [-100.0] * 7 + [-50.0]
    assert list(exits.price) == [80.0, 80.0] + [100.0] * 8
    assert list(exits.time) == list(mkt.hours[48:58])
    # costs: 2 * 10000*12.5e-4 = 25 ; 7 * 10000*7.5e-4 = 52.5 ; 5000*7.5e-4 = 3.75 -> 81.25
    # cash: -75 + 125*80*2 + 750*100 - 81.25 = 94843.75
    assert res.hourly_equity.iloc[-1] == _close(94843.75)
    assert res.final_state.holdings == {}


def test_entry_bar_stop_fires_for_new_and_rebased_positions():
    """Spec §4: stops run on 1h bars, entry bar included. A new position whose entry bar dips
    through its fresh stop is stopped in that same hour, and so is a carried position re-based on
    a new open."""

    new = _run(
        [_week("2021-04-05", ("AAA", 1.0, 0.10))], _mkt([100, 100], [101, 101], [89, 99], [95, 100])
    )
    fills = _fills(new)
    assert fills.reason.tolist() == ["rebalance", "stop"]
    assert fills.time.tolist() == [utc("2021-04-05")] * 2 and fills.price.tolist() == [100.0, 90.0]
    assert new.hourly_equity.iloc[0] == _close(89812.5)  # -75 + 90000 - 112.5 at the 00:00 close

    mkt = _mkt([100, 120, 120], [101, 121, 121], [99, 107, 119], [100, 115, 120])
    books = [_week("2021-04-05", ("AAA", 1.0, 0.1)), _week("2021-04-05 01:00", ("AAA", 1.0, 0.1))]
    rebased = _run(books, mkt)
    fills = _fills(rebased)
    # 01:00 re-books at 120 (sells 0.625, stop 108) and the same bar dips to 107: stopped at 108
    assert fills.reason.tolist() == ["rebalance", "rebalance", "stop"]
    assert (fills.time.iloc[2], fills.price.iloc[2]) == (mkt.hours[1], 108.0)
    # cash -0.05625 + 999.375*108 - 107932.5*12.5e-4 = 107797.528125, at the 01:00 close
    assert rebased.hourly_equity.iloc[1] == _close(107797.528125)


def test_missing_bar_skips_stop_and_gap_fills_next():
    """Review Focus 1: a zero-volume placeholder bar (01:00, prices 85) and a missing bar (02:00)
    are never stop-checked; equity marks at the last traded close (100); the next traded bar
    (03:00, open 87) is gap-checked and fills at its open."""

    mkt = _mkt(
        [100, 85, NAN, 87, 87],
        [101, 85, NAN, 88, 88],
        [99, 85, NAN, 86, 86],
        [100, 85, NAN, 87, 87],
        traded=[True, False, False, True, True],
        qv=[1e12, 0.0, NAN, 1e12, 1e12],
    )
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt)
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "stop_gap"]
    assert fills.time.iloc[1] == utc("2021-04-05 03:00") and fills.price.iloc[1] == 87.0
    # 01:00 and 02:00 mark 1000 units at 100: -75 + 100000 = 99925
    assert list(res.hourly_equity.iloc[:3]) == [_close(99925.0)] * 3
    # 03:00: -75 + 87000 - 87000*12.5e-4 (108.75) = 86816.25
    assert res.hourly_equity.iloc[-1] == _close(86816.25)


# --------------------------------------------------------------------------------------------------
# funding


def test_short_funding_sign():
    # short 10 at 100 (w=-0.01); funding at 01:00, mark 100, rate 1e-4: cash -= (-10)*100*1e-4
    o, h, lo, c = _flat(3)
    book = [_week("2021-04-05", ("AAA", -0.01, 0.10))]
    funded = _run(book, _mkt(o, h, lo, c, funding=[(1, 0, 1e-4, 100.0)]))
    unfunded = _run(book, _mkt(o, h, lo, c))
    row = funded.funding.iloc[0]
    assert (row.time, row.symbol, row.quantity, row.mark, row.rate) == (
        utc("2021-04-05 01:00"),
        "AAA",
        -10.0,
        100.0,
        1e-4,
    )
    assert row.amount == _close(0.1)  # the short RECEIVES 0.1
    # cash 100000 + 1000 - 0.75 = 100999.25 ; + 0.1 ; equity = 100999.35 - 10*100 = 99999.35
    assert funded.hourly_equity.iloc[-1] == _close(99999.35)
    assert funded.hourly_equity.iloc[-1] - unfunded.hourly_equity.iloc[-1] == _close(0.1)
    assert funded.hourly_equity.iloc[0] == unfunded.hourly_equity.iloc[0]  # charged at 01:00


def test_no_funding_after_stop():
    # long 1000 at 100, stop 90; funding at 04:00 (held) and at 08:00 (after the 07:00 stop)
    o, h, lo, c = _flat(10)
    lo = [95.0] * 10
    lo[7], c[7] = 89.0, 90.0
    for k in (8, 9):
        o[k], h[k], lo[k], c[k] = 90.0, 91.0, 89.0, 90.0
    mkt = _mkt(o, h, lo, c, funding=[(4, 0, 1e-4, 100.0), (8, 0, 1e-3, 90.0)])
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt)
    assert _fills(res, "stop").time.tolist() == [utc("2021-04-05 07:00")]
    assert res.funding.time.tolist() == [utc("2021-04-05 04:00")]  # nothing at 08:00
    # 04:00 charge 1000*100*1e-4 = 10 ; final 89812.5 - 10 = 89802.5
    assert res.funding.amount.tolist() == [_close(-10.0)]
    assert res.hourly_equity.iloc[-1] == _close(89802.5)


def test_funding_interval_switch_charged_once():
    """Review Focus 2: events with ms jitter across an 8h -> 4h -> 1h switch each land in their
    floor hour and are charged exactly once."""

    o, h, lo, c = _flat(30)
    stamps = [
        "2021-04-05 08:00:00.005",  # 8h
        "2021-04-05 16:00:00.003",
        "2021-04-05 20:00:00.001",  # 4h
        "2021-04-06 00:00:00.004",
        "2021-04-06 01:00:00.002",  # 1h
        "2021-04-06 02:00:00",
        "2021-04-06 03:00:00.009",
    ]
    rates = [1e-4, 2e-4, -1e-4, 3e-4, 1e-4, 1e-4, -2e-4]
    hours = _hours("2021-04-05", 30)
    index = floor_hour_index(hours, pd.DatetimeIndex([utc(s) for s in stamps]))
    assert index.tolist() == [8, 16, 20, 24, 25, 26, 27]
    funding = [(k, 0, r, 100.0) for k, r in zip(index, rates, strict=True)]
    res = _run([_week("2021-04-05", ("AAA", 0.5, 0.5))], _mkt(o, h, lo, c, funding=funding))
    assert res.funding.time.tolist() == [hours[k] for k in index]  # once each, in its floor hour
    # 500 units * mark 100 = 50000 ; charges -50000*rate ; sum(rates) = 5e-4 -> -25
    assert res.funding.amount.tolist() == [_close(-50000 * r) for r in rates]
    # cash 100000 - 50000 - 37.5 - 25 ; equity = 49937.5 + 500*100 = 99937.5
    assert res.hourly_equity.iloc[-1] == _close(99937.5)


def test_funding_at_the_rebalance_hour_is_charged_on_the_carried_position():
    """Rule order: funding (step 1) precedes the rebalance (step 2). At 02:00 AAA is sold and BBB
    bought, so the 02:00 funding is AAA's (carried in), never BBB's."""

    mkt = _panel(
        {"AAA": _flat(4), "BBB": _flat(4)},
        funding=[(2, 0, 1e-3, 100.0), (2, 1, 1e-3, 100.0)],
    )
    books = [_week("2021-04-05", ("AAA", 1.0, 0.5)), _week("2021-04-05 02:00", ("BBB", 1.0, 0.5))]
    res = _run(books, mkt)
    assert res.funding.symbol.tolist() == ["AAA"]
    assert res.funding.amount.tolist() == [_close(-100.0)]  # 1000 * 100 * 1e-3


def test_funding_mark_falls_back_to_open_then_last_traded_close():
    o, h, lo, c = _flat(4)
    o[1], h[1], lo[1], c[1] = 104.0, 107.0, 103.0, 106.0
    o[2] = h[2] = lo[2] = c[2] = NAN  # missing bar at 02:00
    mkt = _mkt(
        o,
        h,
        lo,
        c,
        traded=[True, True, False, True],
        funding=[(1, 0, 1e-4, NAN), (2, 0, 1e-4, NAN)],
    )
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.5))], mkt)
    # 01:00 traded: mark = open 104 ; 02:00 untraded: mark = last traded close 106
    assert res.funding.mark.tolist() == [104.0, 106.0]
    assert res.funding.amount.tolist() == [_close(-10.4), _close(-10.6)]


def test_duplicate_funding_event_is_rejected():
    o, h, lo, c = _flat(3)
    with pytest.raises(ValueError, match="funding"):
        _mkt(o, h, lo, c, funding=[(1, 0, 1e-4, 100.0), (1, 0, 1e-4, 100.0)])


# --------------------------------------------------------------------------------------------------
# delisting exits, no-notice terminations, settlement residuals

ANNOUNCED = "2021-04-05 10:26:13"
EXIT_TIME = "2021-04-05 10:31:13"  # announced + 5 minutes


def _exit(price=None, settlement=None, notice_id="n1"):
    return DelistingExit(
        notice_id=notice_id,
        symbol="AAA",
        announced_at=utc(ANNOUNCED),
        exit_time=utc(EXIT_TIME),
        exit_price=price,
        settlement_at=None if settlement is None else utc(settlement),
    )


def _delisting_market(*, minutes=(), price=None, low_10=89.0, settlement=None, n=13, **kw):
    """13 hours of 100 (low 95) where the 10:00 bar's low is ``low_10``."""

    o, h, lo, c = _flat(n)
    lo = [95.0] * n
    lo[10] = low_10
    for k, bar in kw.get("bars", {}).items():
        o[k], h[k], lo[k], c[k] = bar
    return _mkt(
        o,
        h,
        lo,
        c,
        traded=kw.get("traded"),
        exits=[_exit(price, settlement)],
        minutes=minutes,
    )


LONG_WEEK = [_week("2021-04-05", ("AAA", 1.0, 0.10))]  # 1000 units at 100, stop 90
EXIT_BAR = {"open": 97.0, "high": 97.5, "low": 96.5}  # the 10:32 1m bar: the exit price is its open


def test_delisting_exit_uses_1m_open():
    """Announced 10:26:13 -> exit 10:31:13 -> the 10:32 1m open (97). The 1m bars before the exit
    never touch the 90 stop; the 1h bar's low of 89 is the 10:45 print, after the exit, so the stop
    must not win."""

    window = _minutes(
        "n1",
        "2021-04-05 10:00",
        120,
        {"10:32": EXIT_BAR, "10:45": {"low": 89.0}},
    )
    res = _run(LONG_WEEK, _delisting_market(minutes=[window], price=97.0))
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "delisting"]
    exit_fill = fills.iloc[1]
    assert (exit_fill.price, exit_fill.quantity) == (97.0, -1000.0)
    assert exit_fill.time == utc("2021-04-05 10:32")
    # 97000 * 32.5e-4 = 315.25 ; -75 + 97000 - 315.25 = 96609.75
    assert exit_fill.cost == _close(315.25)
    assert res.hourly_equity.iloc[-1] == _close(96609.75)
    assert "delisting" in set(res.events.kind)


def test_stop_before_delisting_wins():
    # the 10:28 1m bar (open 92, low 89) touches the 90 stop before the 10:31:13 exit
    window = _minutes(
        "n1",
        "2021-04-05 10:00",
        120,
        {"10:28": {"open": 92.0, "high": 92.5, "low": 89.0}, "10:32": EXIT_BAR},
    )
    res = _run(LONG_WEEK, _delisting_market(minutes=[window], price=97.0))
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "stop"]
    stop = fills.iloc[1]
    assert (stop.price, stop.quantity, stop.time) == (90.0, -1000.0, utc("2021-04-05 10:28"))
    assert res.hourly_equity.iloc[-1] == _close(89812.5)  # -75 + 90000 - 112.5


def test_minute_gap_through_the_stop_fills_at_the_minute_open():
    # the 10:28 1m bar OPENS at 88, already through the 90 stop: fill at min(88, 90) = 88
    window = _minutes(
        "n1",
        "2021-04-05 10:00",
        120,
        {"10:28": {"open": 88.0, "high": 88.5, "low": 87.0}, "10:32": EXIT_BAR},
    )
    res = _run(LONG_WEEK, _delisting_market(minutes=[window], price=97.0))
    stop = _fills(res).iloc[1]
    assert (stop.reason, stop.price, stop.time) == ("stop_gap", 88.0, utc("2021-04-05 10:28"))
    # -75 + 88000 - 88000*12.5e-4 (110) = 87815
    assert res.hourly_equity.iloc[-1] == _close(87815.0)


def test_minute_scan_ignores_zero_trade_bars():
    """A zero-trade 1m bar never trades, so it cannot touch a stop (the 1h rule of Review Focus 1
    applied to minutes, and Task 11's exit-quote rule)."""

    window = _minutes(
        "n1",
        "2021-04-05 10:00",
        120,
        {"10:20": {"low": 85.0, "trades": 0.0}, "10:32": EXIT_BAR},
    )
    res = _run(LONG_WEEK, _delisting_market(minutes=[window], price=97.0))
    assert list(_fills(res).reason) == ["rebalance", "delisting"]
    assert res.hourly_equity.iloc[-1] == _close(96609.75)


def test_delisting_without_1m_closes_next_open():
    # no 1m window, no exit price: the 10:00 bar (low 95) misses the stop -> next 1h open (96)
    market = _delisting_market(low_10=95.0, bars={11: (96.0, 97.0, 95.5, 96.0)})
    res = _run(LONG_WEEK, market)
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "delisting_1h"]
    exit_fill = fills.iloc[1]
    assert (exit_fill.price, exit_fill.quantity) == (96.0, -1000.0)
    assert exit_fill.time == utc("2021-04-05 11:00")  # never the 10:00 open, before the notice
    assert res.hourly_equity.iloc[10] == _close(99925.0)  # still held through 10:00
    # 96000 * 32.5e-4 = 312 ; -75 + 96000 - 312 = 95613
    assert res.hourly_equity.iloc[-1] == _close(95613.0)


def test_delisting_without_1m_stop_touch_wins():
    # no 1m data and no exit price, but the 10:00 bar touched the stop: the stop wins (conservative)
    res = _run(LONG_WEEK, _delisting_market(low_10=89.0))
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "stop"]
    assert (fills.price.iloc[1], fills.time.iloc[1]) == (90.0, utc("2021-04-05 10:00"))
    assert res.hourly_equity.iloc[-1] == _close(89812.5)


def test_deferred_delisting_close_beats_a_stop_touch_on_the_next_bar():
    """No 1m data: the 10:31:13 exit is deferred to the 11:00 open (spec §4). That order fills at
    the open, before the bar's later dip to 89 through the 90 stop: delisting_1h at 96, not a stop
    at 90."""

    res = _run(LONG_WEEK, _delisting_market(low_10=95.0, bars={11: (96.0, 97.0, 89.0, 92.0)}))
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "delisting_1h"]
    assert (fills.price.iloc[1], fills.time.iloc[1]) == (96.0, utc("2021-04-05 11:00"))
    # 96000 * 32.5e-4 = 312 ; -75 + 96000 - 312 = 95613 (the stop would have left 89812.5)
    assert fills.cost.iloc[1] == _close(312.0)
    assert res.hourly_equity.iloc[-1] == _close(95613.0)
    assert "stop" not in set(res.events.kind)


def test_deferred_delisting_close_through_a_gap_pays_the_delisting_cost():
    """The 11:00 bar opens at 85, through the 90 stop: the deferred close still fills at the open
    as delisting_1h, with the 25 bps delisting surcharge, not as a cheaper stop_gap."""

    res = _run(LONG_WEEK, _delisting_market(low_10=95.0, bars={11: (85.0, 86.0, 84.0, 85.0)}))
    fills = _fills(res)
    assert list(fills.reason) == ["rebalance", "delisting_1h"]
    assert (fills.price.iloc[1], fills.time.iloc[1]) == (85.0, utc("2021-04-05 11:00"))
    # 85000 * 32.5e-4 = 276.25 (a stop_gap would cost 106.25) ; -75 + 85000 - 276.25 = 84648.75
    assert fills.cost.iloc[1] == _close(276.25)
    assert res.hourly_equity.iloc[-1] == _close(84648.75)


def test_capped_deferred_delisting_remainder_keeps_the_stop_first_order():
    """The deferred close is one order at the next traded open. Capped at $10k it sells 100 units
    there; the 900 left are a plain pending reduction, so the next bar's gap through the stop fills
    as a stop first, and the rest is retried as delisting_1h (the exit passed while held)."""

    n = 72
    o, h, lo, c = _flat(n)
    o[60], h[60], lo[60], c[60] = 80.0, 81.0, 79.0, 80.0  # Tuesday 12:00 gaps through 90
    exit_ = DelistingExit(
        "n1", "AAA", utc("2021-04-06 10:26:13"), utc("2021-04-06 10:31:13"), None, None
    )
    mkt = _mkt(o, h, lo, c, start="2021-04-04", qv=_periodic_volume(n), exits=[exit_])
    res = _run(LONG_WEEK, mkt, config=POLICY_CFG, start="2021-04-05")
    fills = _fills(res)
    # hour 58 (10:00) defers; 11:00 open: 100 units (10000/100) ; 12:00 gap: stop_gap 125 at 80
    assert fills.reason.tolist()[:4] == ["rebalance", "delisting_1h", "stop_gap", "delisting_1h"]
    assert fills.time.tolist()[1:4] == list(mkt.hours[59:62])
    assert fills.quantity.tolist()[1:] == [-100.0, -125.0] + [-100.0] * 7 + [-75.0]
    assert set(fills.reason.iloc[3:]) == {"delisting_1h"}
    # costs 32.5 + 12.5 + 7*32.5 + 7500*32.5e-4 (24.375) = 296.875 ; proceeds 97500
    assert res.hourly_equity.iloc[-1] == _close(-75.0 + 97500.0 - 296.875)
    assert res.final_state.holdings == {} and res.final_state.deferred == {}


def test_a_delisting_remainder_held_across_a_monday_keeps_its_surcharge():
    """``_delisted`` reads ``held_since`` (R-NO-NOTICE-WINDOW semantics): long since Monday 1, the
    delisting exit passes on Sunday 10:31 with no 1m price; the deferred close and its retries are
    capped at $2,000 an hour, so a remainder is still held at Monday 2. Monday 2's book keeps it
    (smaller): the rebalance re-bases its entry, but the exit passed while it was held, so the
    capped reduction's retries after the Monday are still ``delisting_1h``, never ``pending``."""

    n = 200
    o, h, lo, c = _flat(n)
    volume = [1e9] * 155 + [83_333.333333] * (n - 155)  # the cap is about $2,000 from hour 179
    exit_ = DelistingExit(
        "n1", "AAA", utc("2021-04-11 10:26:13"), utc("2021-04-11 10:31:13"), None, None
    )
    mkt = _mkt(o, h, lo, c, start="2021-04-04", qv=volume, exits=[exit_])
    books = [_week("2021-04-05", ("AAA", 1.0, 0.30)), _week("2021-04-12", ("AAA", 0.5, 0.30))]
    res = _run(books, mkt, config=POLICY_CFG, start="2021-04-05")
    held = res.final_state.holdings["AAA"]
    assert (held.held_since, held.entry_time) == (mkt.hours[24], mkt.hours[192])
    fills = _fills(res)
    after = fills[fills.time > mkt.hours[192]]
    assert len(after) and set(after.reason) == {"delisting_1h"}
    monday = fills[fills.time == mkt.hours[192]]
    assert monday.reason.tolist() == ["delisting_1h"]  # the capped reduction itself


def test_exit_price_requires_its_minute_window():
    """An exit price comes from the 1m bars (Task 11): it must be the open of the first traded 1m
    bar at or after exit_time, and it cannot exist without them."""

    with pytest.raises(ValueError, match="window"):
        _delisting_market(price=97.0)
    window = _minutes("n1", "2021-04-05 10:00", 120, {"10:31": {"open": 98.0}, "10:32": EXIT_BAR})
    with pytest.raises(ValueError, match="exit price"):
        _delisting_market(minutes=[window], price=98.0)  # the 10:31 bar opened before 10:31:13


def test_no_notice_termination_haircut():
    """Last real bar Saturday 12:00 (hour 132), no notice: close at the worst traded low since the
    position's Monday entry: 85, at hour 30."""

    n = 140
    o, h, lo, c = _flat(n)
    lo = [95.0] * n
    lo[30], lo[100], lo[132] = 85.0, 88.0, 92.0
    traded = [k <= 132 for k in range(n)]
    for k in range(133, n):
        o[k] = h[k] = lo[k] = c[k] = NAN
    mkt = _mkt(o, h, lo, c, traded=traded, terminations={"AAA": _hours("2021-04-05", n)[132]})
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.30))], mkt)
    fill = _fills(res, "no_notice").iloc[0]
    assert (fill.price, fill.quantity, fill.time) == (85.0, -1000.0, mkt.hours[132])
    # no extra on no_notice: 85000 * 7.5e-4 = 63.75 ; -75 + 85000 - 63.75 = 84861.25
    assert fill.cost == _close(63.75)
    assert res.hourly_equity.iloc[-1] == _close(84861.25)
    incident = res.events[res.events.kind == "SETTLEMENT_WITHOUT_NOTICE"]
    assert incident.time.tolist() == [mkt.hours[132]] and incident.symbol.tolist() == ["AAA"]


def test_no_notice_lookback_is_seven_days():
    # short 1000 at 100 (stop 150) held 9 days: the 140 high on day 1 is outside [h-7d, h]
    n = 230
    o, h, lo, c = _flat(n)
    h[24], h[100] = 140.0, 120.0
    traded = [k <= 216 for k in range(n)]
    for k in range(217, n):
        o[k] = h[k] = lo[k] = c[k] = NAN
    mkt = _mkt(o, h, lo, c, traded=traded, terminations={"AAA": _hours("2021-04-05", n)[216]})
    res = _run([_week("2021-04-05", ("AAA", -1.0, 0.5))], mkt)
    fill = _fills(res, "no_notice").iloc[0]
    assert (fill.price, fill.quantity) == (120.0, 1000.0)  # the max high over [day 2, day 9]
    # 199925 - 120000 - 120000*7.5e-4 (90) = 79835
    assert res.hourly_equity.iloc[-1] == _close(79835.0)


# ruling R-NO-NOTICE-WINDOW: the no-notice window starts at the continuous holding, never at the
# Monday that re-based the entry


def _ended(
    n: int, last: int, lows: dict, highs: dict | None = None, *, start: str = "2021-04-05", qv=1e12
):
    """AAA flat at 100 (low 95, high 105) with ``lows``/``highs`` overrides, terminated without
    notice at hour ``last`` (no real bar after it)."""

    o, h, lo, c = _flat(n)
    lo, h = [95.0] * n, [105.0] * n
    for k, value in lows.items():
        lo[k] = value
    for k, value in (highs or {}).items():
        h[k] = value
    traded = [k <= last for k in range(n)]
    for k in range(last + 1, n):
        o[k] = h[k] = lo[k] = c[k] = NAN
    ended = {"AAA": _hours(start, n)[last]}
    return _mkt(o, h, lo, c, start=start, qv=qv, traded=traded, terminations=ended)


def test_no_notice_window_is_not_shortened_by_a_monday_that_keeps_the_position():
    """Held long since Monday 1; Monday 2 (hour 168) keeps it -- and adds to it -- and it is
    terminated at that very rebalance hour, its last real bar. Monday 2 re-bases the entry, the
    entry price and the stop (spec §4: the stop reference is the Monday open), but the window is
    still the last 7 days of real bars it was held: the low 85 at hour 30, not the rebalance bar's
    95 (the 63.60 -> 41.50 case of the paper desk's probe B)."""

    mkt = _ended(176, 168, {30: 85.0})
    books = [_week("2021-04-05", ("AAA", 0.5, 0.30)), _week("2021-04-12", ("AAA", 0.8, 0.30))]
    res = _run(books, mkt)
    fills = res.fills
    assert fills[fills.reason == "rebalance"].time.tolist() == [mkt.hours[0], mkt.hours[168]]
    fill = _fills(res, "no_notice").iloc[0]
    assert (fill.time, fill.price) == (mkt.hours[168], 85.0)
    event = res.events[res.events.kind == "SETTLEMENT_WITHOUT_NOTICE"].iloc[0]
    assert event.detail.endswith(f"since {mkt.hours[0]}")


def test_no_notice_window_starts_when_a_mid_week_position_opened():
    """A position opened by a book at Wednesday 00:00 (hour 48): the window starts there, so the
    low 80 on Monday (hour 10, before it was held) is not in it; 88 at hour 60 is."""

    mkt = _ended(120, 100, {10: 80.0, 60: 88.0})
    res = _run([_week("2021-04-07", ("AAA", 1.0, 0.30))], mkt)
    fill = _fills(res, "no_notice").iloc[0]
    assert (fill.time, fill.price) == (mkt.hours[100], 88.0)
    assert res.final_state.holdings == {}


def test_no_notice_window_restarts_when_the_position_flips_side():
    """Long from Monday 1, flipped short at Monday 2 (hour 168), terminated at hour 200: the short
    is held since the flip, so the window is [168, 200] -- the high 120 at hour 180, not the 130 of
    hour 100 when the position was long."""

    mkt = _ended(220, 200, {}, {100: 130.0, 180: 120.0})
    books = [_week("2021-04-05", ("AAA", 0.5, 0.40)), _week("2021-04-12", ("AAA", -0.5, 0.40))]
    res = _run(books, mkt)
    fill = _fills(res, "no_notice").iloc[0]
    assert (fill.time, fill.price) == (mkt.hours[200], 120.0)
    assert fill.quantity > 0  # a short closed


def test_held_since_survives_a_flip_still_closing():
    """A flip the participation cap cannot start closing keeps the old side and its
    ``held_since``: Monday 2 (hour 192) books AAA short, but the cap is 0 from then on, so the long
    stays (its reduction pending, the short not opened) and is neither re-based nor restarted.
    Terminated at hour 224, its window is [224 - 7d, 224] = [56, 224]: the low 85 at hour 120, not
    the 90 of hour 210 a window restarted at Monday 2 would give."""

    n = 244
    volume = [1e12] * 168 + [0.0] * (n - 168)  # the cap is 0 from hour 192 on
    mkt = _ended(n, 224, {120: 85.0, 210: 90.0}, start="2021-04-04", qv=volume)
    books = [_week("2021-04-05", ("AAA", 1.0, 0.40)), _week("2021-04-12", ("AAA", -1.0, 0.40))]
    monday1, monday2 = mkt.hours[24], mkt.hours[192]
    part = _run(books, mkt, config=POLICY_CFG, start=monday1, end=monday2 + HOUR)
    held = part.final_state.holdings["AAA"]
    assert held.quantity > 0 and part.final_state.pending["AAA"] < 0  # still long, closing
    assert held.held_since == held.entry_time == monday1
    full = _run(books, mkt, config=POLICY_CFG, start=monday1)
    fill = _fills(full, "no_notice").iloc[0]
    assert (fill.time, fill.price) == (mkt.hours[224], 85.0)


def test_held_since_is_checkpointed():
    """A checkpoint between the re-basing Monday and the termination carries ``held_since``: the
    resumed run fills as the uninterrupted one -- the low 85 at hour 40, inside [200 - 7d, 200]
    and before Monday 2."""

    mkt = _ended(220, 200, {40: 85.0})
    books = [_week("2021-04-05", ("AAA", 0.5, 0.30)), _week("2021-04-12", ("AAA", 0.8, 0.30))]
    whole = _run(books, mkt)
    first = _run(books, mkt, end=mkt.hours[169])
    held = first.final_state.holdings["AAA"]
    assert (held.held_since, held.entry_time) == (mkt.hours[0], mkt.hours[168])
    payload = json.loads(json.dumps(first.final_state.to_json()))
    assert payload["holdings"]["AAA"]["held_since"] == mkt.hours[0].isoformat()
    rest = _run(books, mkt, start=mkt.hours[169], state=EngineState.from_json(payload))
    assert _fills(rest, "no_notice").price.tolist() == [85.0]
    assert _fills(whole, "no_notice").price.tolist() == [85.0]


def test_forced_closures_ignore_the_participation_cap():
    """A no-notice termination and a settlement are not trades the market can refuse: they close in
    full even when the cap is 0 (otherwise the position would sit marked at its last close forever,
    which flatters it). Conservative reading of the cap rule."""

    n = 80
    o, h, lo, c = _flat(n)
    lo = [95.0] * n
    lo[50] = 90.0
    volume = [1e9] * 24 + [0.0] * (n - 24)  # cap 0 from hour 48 on
    traded = [k <= 60 for k in range(n)]
    for k in range(61, n):
        o[k] = h[k] = lo[k] = c[k] = NAN
    mkt = _mkt(
        o,
        h,
        lo,
        c,
        start="2021-04-04",
        qv=volume,
        traded=traded,
        terminations={"AAA": _hours("2021-04-04", n)[60]},
    )
    res = _run(
        [_week("2021-04-05", ("AAA", 1.0, 0.30))], mkt, config=POLICY_CFG, start="2021-04-05"
    )
    fill = _fills(res, "no_notice").iloc[0]
    assert (fill.price, fill.quantity) == (90.0, -1000.0)
    assert res.final_state.holdings == {}


def test_settlement_residual_incident():
    """A delisting with no 1m data defers to the next open, but AAA never trades again (11:00 on).
    At the 13:30 settlement the residual is settled the V6 way: longs at 0, shorts at twice the last
    close (100), with a DELIVERY_RESIDUAL_POSITION incident."""

    n = 16
    traded = [k <= 10 for k in range(n)]
    bars = {k: (NAN, NAN, NAN, NAN) for k in range(11, n)}

    def run(weight):
        mkt = _delisting_market(
            low_10=95.0, settlement="2021-04-05 13:30", n=n, traded=traded, bars=bars
        )
        return _run([_week("2021-04-05", ("AAA", weight, 0.10))], mkt)

    long = run(0.5)
    fill = _fills(long, "settlement_residual").iloc[0]
    assert (fill.price, fill.quantity, fill.cost) == (0.0, -500.0, 0.0)
    assert fill.time == utc("2021-04-05 13:30")
    # 500 at 100 (cost 37.5): cash 49962.5 ; marked at the last close until settled at 0
    assert long.hourly_equity.iloc[12] == _close(99962.5)
    assert long.hourly_equity.iloc[-1] == _close(49962.5)
    incident = long.events[long.events.kind == "DELIVERY_RESIDUAL_POSITION"]
    assert incident.time.tolist() == [utc("2021-04-05 13:30")]

    short = run(-0.5)
    fill = _fills(short, "settlement_residual").iloc[0]
    assert (fill.price, fill.quantity) == (200.0, 500.0)
    # cash 150000 - 37.5 ; buy 500 at 200 + 100000*7.5e-4 (75) -> 49887.5
    assert short.hourly_equity.iloc[-1] == _close(49887.5)


# --------------------------------------------------------------------------------------------------
# the Monday rebalance


def test_untraded_symbol_at_monday_open():
    """Review Focus 3: at the 02:00 rebalance neither AAA nor BBB trades. AAA's reduction (500 ->
    249.8125) goes pending and fills at the next traded open; BBB's increase (500 -> 749.4375) is
    dropped and stays in cash."""

    o, h, lo, c = _flat(5)
    o[2] = h[2] = lo[2] = c[2] = NAN
    mkt = _panel(
        {"AAA": (o, h, lo, c), "BBB": (o, h, lo, c)},
        traded={"AAA": [True, True, False, True, True], "BBB": [True, True, False, True, True]},
    )
    books = [
        _week("2021-04-05", ("AAA", 0.5, 0.2), ("BBB", 0.5, 0.2)),
        _week("2021-04-05 02:00", ("AAA", 0.25, 0.2), ("BBB", 0.75, 0.2)),
    ]
    res = _run(books, mkt)
    fills = _fills(res)
    assert fills.time.tolist() == [mkt.hours[0], mkt.hours[0], mkt.hours[3]]
    late = fills.iloc[2]
    # E at 02:00 = -75 + 500*100 + 500*100 = 99925 ; AAA 0.25*99925/100 = 249.8125
    assert (late.symbol, late.reason, late.quantity, late.price) == (
        "AAA",
        "pending",
        -250.1875,
        100.0,
    )
    at_two = res.events[res.events.time == mkt.hours[2]]
    assert set(zip(at_two.symbol, at_two.kind, strict=True)) == {
        ("AAA", "pending"),
        ("BBB", "no_fill"),
    }
    week = res.weekly_positions[res.weekly_positions.week == mkt.hours[2]]
    # the new stops reference the last traded close (100): 100*(1-0.2) = 80
    assert week.quantity.tolist() == [500.0, 500.0]
    assert week.stop_price.tolist() == [80.0, 80.0] and week.entry_price.tolist() == [100.0, 100.0]
    held = res.final_state.holdings
    assert (held["AAA"].quantity, held["BBB"].quantity) == (249.8125, 500.0)
    assert held["AAA"].entry_time == mkt.hours[2]
    # cost 25018.75 * 7.5e-4 = 18.7640625 ; 99925 - 18.7640625 = 99906.2359375
    assert res.hourly_equity.iloc[-1] == _close(99906.2359375)


def test_invalid_week_is_cash_week():
    """Review Focus 5: an invalid, failed or timed-out week is a cash week: everything is sold at
    the open and the book stays in cash, whatever the market does next."""

    o, h, lo, c = _flat(6)
    o[2], h[2], lo[2], c[2] = 110.0, 111.0, 109.0, 110.0
    for k in (3, 4, 5):
        o[k], h[k], lo[k], c[k] = 50.0, 51.0, 49.0, 50.0
    mkt = _mkt(o, h, lo, c)
    for status in ("invalid", "error", "timeout"):
        books = [
            _week("2021-04-05", ("AAA", 1.0, 0.6)),
            _cash_week("2021-04-05 02:00", status, "TOO_FEW: 7 tradable names"),
        ]
        res = _run(books, mkt)
        sale = _fills(res).iloc[1]
        assert (sale.time, sale.quantity, sale.price) == (mkt.hours[2], -1000.0, 110.0)
        # -75 + 110000 - 110000*7.5e-4 (82.5) = 109842.5, then flat
        assert list(res.hourly_equity.iloc[2:]) == [_close(109842.5)] * 4
        event = res.events[res.events.kind == "invalid_week"].iloc[0]
        assert event.time == mkt.hours[2] and status in event.detail and "TOO_FEW" in event.detail


def test_net_rebalance_costs_only_on_delta():
    mkt = _panel({"AAA": _flat(3), "BBB": _flat(3)})
    books = [
        _week("2021-04-05", ("AAA", 1.0, 0.5)),
        _week("2021-04-05 01:00", ("AAA", 0.6, 0.5), ("BBB", 0.4, 0.5)),
        _week("2021-04-05 02:00", ("AAA", 0.6, 0.5), ("BBB", 0.4, 0.5)),
    ]
    res = _run(books, mkt)
    second = _fills(res)[lambda f: f.time == mkt.hours[1]]
    # E = 99925: AAA 1000 -> 599.55 (sell 400.45), BBB 0 -> 399.7; never a full round trip
    assert second.symbol.tolist() == ["AAA", "BBB"]
    assert second.quantity.tolist() == [pytest.approx(-400.45, abs=1e-12), 399.7]
    # 40045*7.5e-4 = 30.03375 + 39970*7.5e-4 = 29.9775 -> 60.01125 (a full exit + re-entry: ~150)
    assert second.cost.sum() == _close(60.01125)
    assert res.hourly_equity.iloc[1] == _close(99864.98875)
    # the same book again only trades the drift of equity: 36.00675 + 24.0045 of notional
    third = _fills(res)[lambda f: f.time == mkt.hours[2]]
    assert (third.quantity < 0).all() and third.notional.sum() == _close(60.01125)
    assert res.hourly_equity.iloc[-1] == _close(99864.98875 - 60.01125 * 7.5e-4)


def test_carried_position_gets_a_new_stop_from_the_new_open():
    """Every position in the new book, carried ones included, is re-based on the new open: the
    01:00 book keeps AAA long at d=0.1, so its stop moves from 90 to 120*0.9 = 108, and the 02:00
    low of 104 stops it out (the old 90 stop would not have fired)."""

    mkt = _mkt([100, 120, 110], [101, 121, 111], [99, 119, 104], [100, 120, 105])
    books = [_week("2021-04-05", ("AAA", 1.0, 0.1)), _week("2021-04-05 01:00", ("AAA", 1.0, 0.1))]
    res = _run(books, mkt)
    week = res.weekly_positions[res.weekly_positions.week == mkt.hours[1]].iloc[0]
    assert (week.entry_price, week.stop_price) == (120.0, 108.0)
    fills = _fills(res)
    # 01:00: E = -75 + 1000*120 = 119925 -> 999.375 units: sell 0.625 (cost 0.05625)
    assert fills.quantity.tolist() == [1000.0, -0.625, -999.375]
    stop = fills.iloc[2]
    assert (stop.reason, stop.price, stop.time) == ("stop", 108.0, mkt.hours[2])
    # cash -0.05625 + 999.375*108 (107932.5) - 107932.5*12.5e-4 (134.915625) = 107797.528125
    assert res.hourly_equity.iloc[-1] == _close(107797.528125)


def test_increases_are_scaled_so_post_trade_gross_stays_within_equity():
    """Reductions first, then increases scaled so post-trade gross <= E(1+1e-12). AAA cannot be
    sold (untraded, pending) and still counts at its full size."""

    o, h, lo, c = _flat(4)
    untraded = list(o), list(h), list(lo), list(c)
    for series in untraded:
        series[2] = NAN
    mkt = _panel(
        {"AAA": untraded, "BBB": _flat(4), "CCC": _flat(4)},
        traded={"AAA": [True, True, False, True]},
    )
    books = [
        _week("2021-04-05", ("AAA", 0.5, 0.5), ("BBB", 0.5, 0.5)),
        _week("2021-04-05 02:00", ("BBB", 0.25, 0.5), ("CCC", 0.75, 0.5)),
    ]
    res = _run(books, mkt)
    at_two = _fills(res)[lambda f: f.time == mkt.hours[2]]
    # E = 99925 ; AAA 500 pending (50000) ; BBB 500 -> 249.8125 (24981.25) ; room 24943.75
    assert at_two.symbol.tolist() == ["BBB", "CCC"]
    assert at_two.quantity.iloc[1] == pytest.approx(249.4375, abs=1e-9)  # 24943.75 / 100
    week = res.weekly_positions[res.weekly_positions.week == mkt.hours[2]]
    gross = (week.quantity.abs() * 100.0).sum()
    assert gross <= 99925.0 * (1 + 1e-12)
    assert gross == pytest.approx(99925.0, abs=1e-6)


def test_participation_cap_is_shared_within_the_hour():
    """A flip at the $10k cap: closing 100 long (10000) exhausts the symbol-hour, so the short open
    gets nothing. Per-fill caps would sell 100 more."""

    n = 52
    mkt = _mkt(*_flat(n, 100.0, 0.5), start="2021-04-04", qv=_periodic_volume(n))
    books = [_week("2021-04-05", ("AAA", 0.1, 0.5)), _week("2021-04-06", ("AAA", -1.0, 0.5))]
    res = _run(books, mkt, config=POLICY_CFG, start="2021-04-05")
    flip = _fills(res)[lambda f: f.time == mkt.hours[48]]
    assert flip.quantity.tolist() == [-100.0]
    assert res.final_state.holdings == {}
    dropped = res.events[(res.events.time == mkt.hours[48]) & (res.events.kind == "no_fill")]
    assert len(dropped) == 1
    # cash 100000 - 10000 - 7.5 ; sold 10000 - 7.5 -> 99985
    assert res.hourly_equity.iloc[-1] == _close(99985.0)


def test_finite_cap_with_no_prior_volume_fills_nothing():
    """Ruling R-CAP-INF: with a finite participation and no prior-24h volume the cap is 0, so the
    book stays in cash; only participation = inf (the golden cases above) disables the cap. Here
    the 24h prefix exists but the symbol never traded in it (it lists at the Monday open)."""

    o, h, lo, c = _flat(27)
    for series in (o, h, lo, c):
        series[:24] = [NAN] * 24
    traded = [k >= 24 for k in range(27)]
    mkt = _mkt(o, h, lo, c, start="2021-04-04", traded=traded, qv=[0.0] * 24 + [1e12] * 3)
    res = _run(
        [_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt, config=POLICY_CFG, start="2021-04-05"
    )
    assert res.fills.empty
    assert res.events.kind.tolist() == ["no_fill"]
    assert list(res.hourly_equity) == [100_000.0] * 3


def test_simulate_refuses_a_missing_participation_prefix():
    """A loader that forgets the 24h prefix would silently cap the first day at 0: with a finite
    participation, simulate needs participation_lookback_hours bars before start. An infinite cap
    needs none."""

    mkt = _mkt(*_flat(30), start="2021-04-04")
    book = [_week("2021-04-05", ("AAA", 1.0, 0.10))]
    with pytest.raises(ValueError, match="participation_lookback_hours"):
        _run(book, mkt, config=POLICY_CFG, start="2021-04-04 01:00")  # 1 bar before start
    with pytest.raises(ValueError, match="participation_lookback_hours"):
        _run(book, mkt, config=POLICY_CFG, start="2021-04-04 23:00")  # 23 bars
    assert len(_run(book, mkt, config=POLICY_CFG, start="2021-04-05").fills) == 1  # 24 bars
    assert len(_run(book, mkt, config=INF_CAP, start="2021-04-04").fills) == 1  # no cap: no prefix
    # a desk driving the hours itself is held to the same prefix on its first capped fill
    state = initial_state(mkt.hours[1], POLICY_CFG)
    early = _week("2021-04-04 01:00", ("AAA", 1.0, 0.10))
    with pytest.raises(ValueError, match="participation_lookback_hours"):
        rebalance(state, early, mkt, 1, m=1.0, config=POLICY_CFG, out=Recorder())


def test_partial_fill_and_pending_retry():
    """$10M of prior-24h volume at 0.1 % caps each symbol-hour at $10k (100 units at 100). A cash
    week at Tuesday 00:00 sells 100 and leaves 900 pending, retried 100 an hour until flat; the
    Wednesday re-entry fills 100 units and drops the rest (unfilled increases stay in cash)."""

    n = 84
    mkt = _mkt(*_flat(n, 100.0, 0.5), start="2021-04-04", qv=_periodic_volume(n))
    books = [
        _week("2021-04-05", ("AAA", 1.0, 0.5)),
        _cash_week("2021-04-06"),
        _week("2021-04-07", ("AAA", 1.0, 0.5)),
    ]
    res = _run(books, mkt, config=POLICY_CFG, start="2021-04-05")
    fills = _fills(res)
    assert fills.time.tolist() == [mkt.hours[24], *mkt.hours[48:58], mkt.hours[72]]
    assert fills.reason.tolist() == ["rebalance", "rebalance"] + ["pending"] * 9 + ["rebalance"]
    assert fills.quantity.tolist() == [1000.0] + [-100.0] * 10 + [100.0]
    assert fills.notional.tolist()[1:] == [10000.0] * 11
    pending_events = res.events[(res.events.kind == "pending")]
    assert pending_events.time.tolist() == list(mkt.hours[48:57])  # 900, 800, ..., 100 left
    dropped = res.events[res.events.kind == "no_fill"]
    assert dropped.time.tolist() == [mkt.hours[72]]
    assert res.final_state.holdings["AAA"].quantity == 100.0
    assert res.final_state.pending == {}
    # exit costs 10 * 7.5 = 75 -> 99850 ; re-entry 100 units (cost 7.5) -> 99842.5
    assert res.hourly_equity.loc[mkt.hours[57] + HOUR] == _close(99850.0)
    assert res.hourly_equity.iloc[-1] == _close(99842.5)


def test_flip_on_an_untraded_bar_keeps_the_close_pending_and_drops_the_open():
    o, h, lo, c = _flat(5)
    o[2] = h[2] = lo[2] = c[2] = NAN
    mkt = _mkt(o, h, lo, c, traded=[True, True, False, True, True])
    books = [_week("2021-04-05", ("AAA", 1.0, 0.2)), _week("2021-04-05 02:00", ("AAA", -1.0, 0.2))]
    res = _run(books, mkt)
    fills = _fills(res)
    assert fills.reason.tolist() == ["rebalance", "pending"]
    assert fills.quantity.tolist() == [1000.0, -1000.0] and fills.time.iloc[1] == mkt.hours[3]
    week = res.weekly_positions[res.weekly_positions.week == mkt.hours[2]]
    assert week.stop_price.tolist() == [80.0]  # the long being closed keeps its long stop
    assert res.final_state.holdings == {}  # no short re-entry before next Monday


def test_dust_snapped_to_zero():
    """V6's TURBOUSDT residue (2026-09-15): one unit in the last place of a ~123,049-contract
    quantity, 2**-36 = 1.455e-11. Here a short of 123046.63 units is closed against a cap one ulp
    below its 100000.0 notional: the capped close leaves exactly -1.455e-11 units, which the dust
    rule (|q|*px <= 1e-9 * E) must snap to zero."""

    price, n = 0.8127, 50
    target = -1.0 * 100_000.0 / price  # the short the engine opens: -123046.63467454165
    cap = float(np.nextafter(abs(target) * price, 0.0))  # 99999.99999999999
    assert target + cap / price == -(2.0**-36) == -1.4551915228366852e-11  # the V6 residue
    volume = [1e12] * 24 + [0.0] * 23 + [cap] + [0.0] * 2  # hour 47 is the 24h volume of hour 48
    mkt = _mkt(
        [price] * n,
        [price * 1.001] * n,
        [price * 0.999] * n,
        [price] * n,
        start="2021-04-04",
        qv=volume,
    )
    books = [_week("2021-04-05", ("AAA", -1.0, 0.30)), _cash_week("2021-04-06")]
    cfg = dataclasses.replace(POLICY_CFG, participation=1.0)  # cap = the 24h volume, exactly
    res = _run(books, mkt, config=cfg, start="2021-04-05", end="2021-04-06 01:00")
    close = _fills(res)[lambda f: f.time == utc("2021-04-06")]
    assert close.quantity.tolist() == [cap / price]  # clipped one ulp short of the position
    assert res.final_state.holdings == {} and res.final_state.pending == {}
    dust = res.events[res.events.kind == "dust"]
    assert dust.symbol.tolist() == ["AAA"] and "-1.4551915228366852e-11" in dust.detail.iloc[0]


def test_end_of_window_no_liquidation():
    mkt = _mkt([100, 100, 104], [101, 101, 106], [99, 99, 103], [100, 101, 105])
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt)
    assert _fills(res).reason.tolist() == ["rebalance"]  # nothing sold at the end
    assert res.final_state.holdings["AAA"].quantity == 1000.0
    assert res.final_state.time == utc("2021-04-05 03:00")
    assert res.hourly_equity.iloc[-1] == _close(104925.0)  # -75 + 1000*105


def test_ruin_zeroes_and_stays():
    """Short 1000 at 100; 01:00 gaps to 250 through the 130 stop: buy back at 250 costs 250000 +
    312.5, cash -50387.5 <= 0 -> ruin. Equity is 0 from then on and later books are ignored."""

    n = 72
    o, h, lo, c = _flat(n, 250.0)
    o[0], h[0], lo[0], c[0] = 100.0, 101.0, 99.0, 100.0
    mkt = _mkt(o, h, lo, c)
    books = [_week("2021-04-05", ("AAA", -1.0, 0.30)), _week("2021-04-06", ("AAA", 1.0, 0.3))]
    res = _run(books, mkt)
    assert _fills(res).reason.tolist() == ["rebalance", "stop_gap"]  # nothing after the ruin
    assert res.hourly_equity.iloc[0] == _close(99925.0)  # 199925 - 1000*100
    assert (res.hourly_equity.iloc[1:] == 0.0).all()
    assert res.events.kind.tolist() == ["stop", "ruin"]
    assert res.events.time.tolist() == [mkt.hours[1], mkt.hours[2]]  # ruin: at the 02:00 mark
    assert res.final_state.ruined and res.final_state.cash == 0.0
    assert res.final_state.holdings == {}
    assert res.daily_returns.tolist() == [-1.0, 0.0, 0.0]
    assert res.daily_returns.index.tolist() == list(
        pd.date_range("2021-04-05", periods=3, tz="UTC")
    )


# --------------------------------------------------------------------------------------------------
# a random multi-week scenario: the accounting identity and checkpoint continuation


def _scenario(seed: int, *, random_books: bool):
    """Three symbols, a 24h volume prefix and four weeks (Mondays at hours 24, 192, 360, 528),
    with gaps, missing and zero-volume bars, 8h funding (some marks missing), a CCC volume collapse
    that makes its week-2 flip a multi-day pending close, an AAA delisting with no 1m data whose
    halt leaves a residual for its settlement, a week-3 cash week, and a no-notice termination of
    BBB in week 4."""

    rng = np.random.default_rng(seed)
    n = 24 + 4 * 168
    hours = _hours("2021-04-04", n)
    o, h, lo, c = (np.empty((n, 3)) for _ in range(4))
    price = np.array([100.0, 50.0, 10.0])
    for k in range(n):
        jump = np.where(rng.random(3) < 0.01, rng.normal(0.0, 0.06, 3), 0.0)
        o[k] = price * np.exp(jump)
        c[k] = o[k] * np.exp(rng.normal(0.0, 0.01, 3))
        h[k] = np.maximum(o[k], c[k]) * np.exp(np.abs(rng.normal(0.0, 0.004, 3)))
        lo[k] = np.minimum(o[k], c[k]) * np.exp(-np.abs(rng.normal(0.0, 0.004, 3)))
        price = c[k]
    traded = rng.random((n, 3)) > 0.03
    traded[:25] = True
    traded[250, 0] = True  # AAA's announcement hour trades
    traded[251:, 0] = False  # AAA halts after the announcement (settled at hour 320)
    traded[612, 1], traded[613:, 1] = True, False  # BBB's last real bar: Thursday 12:00, week 4
    for k, s in zip(*np.nonzero(~traded), strict=True):
        if rng.random() < 0.5 or k >= 320:
            o[k, s] = h[k, s] = lo[k, s] = c[k, s] = np.nan
        else:  # a zero-volume placeholder at the previous close
            o[k, s] = h[k, s] = lo[k, s] = c[k, s] = c[k - 1, s]
    qv = rng.uniform(3e5, 3e6, (n, 3))
    qv[:24, 2] = 1e9
    qv[24:, 2] = rng.uniform(1e4, 3e4, n - 24)
    qv[~traded] = 0.0
    rows = []
    for k in range(0, n, 8):
        for s in range(3):
            if (s == 0 and k >= 320) or (s == 1 and k > 612):
                continue
            mark = o[k, s] * (1.0 + rng.normal(0.0, 5e-4)) if traded[k, s] else np.nan
            rows.append((k, s, rng.normal(0.0, 2e-4), mark))
    funding = np.asarray(rows)
    exits = (
        DelistingExit(
            "n-aaa",
            "AAA",
            utc("2021-04-14 10:26:13"),
            utc("2021-04-14 10:31:13"),
            None,
            hours[320],
        ),
    )
    mkt = MarketData(
        hours=hours,
        symbols=("AAA", "BBB", "CCC"),
        open=o,
        high=h,
        low=lo,
        close=c,
        quote_volume=qv,
        traded=traded,
        funding_hour=funding[:, 0].astype(int),
        funding_symbol=funding[:, 1].astype(int),
        funding_rate=funding[:, 2],
        funding_mark=funding[:, 3],
        exits=exits,
        minutes=(),
        terminations={"BBB": hours[612]},
    )
    mondays = [hours[k] for k in (24, 192, 360, 528)]
    if random_books:
        books = []
        for i, t in enumerate(mondays):
            names = ("AAA", "BBB", "CCC") if i < 2 else ("BBB", "CCC")
            raw = rng.uniform(0.2, 1.0, len(names)) * rng.choice([-1.0, 1.0], len(names))
            weights = raw / np.abs(raw).sum()
            stops = rng.uniform(0.02, 0.30, len(names))
            # wide stops on the names whose lifecycle paths the scenario exists to exercise: AAA
            # must still be held at its week-2 delisting, BBB at its week-4 termination
            if i in (1, 3):
                stops[names.index("AAA" if i == 1 else "BBB")] = 0.30
            positions = tuple(
                Position(s, float(w), float(d))
                for s, w, d in zip(names, weights, stops, strict=True)
            )
            books.append(WeekBook(t, "valid", Book(positions)))
        books[2] = WeekBook(mondays[2], "error", None, "worker crashed")
    else:
        books = [
            WeekBook(
                mondays[0],
                "valid",
                Book(
                    (
                        Position("AAA", 0.3, 0.10),
                        Position("BBB", -0.3, 0.15),
                        Position("CCC", -0.4, 0.20),
                    )
                ),
            ),
            WeekBook(
                mondays[1],
                "valid",
                Book(
                    (
                        Position("AAA", -0.5, 0.10),
                        Position("BBB", 0.2, 0.05),
                        Position("CCC", 0.3, 0.20),
                    )
                ),
            ),
            WeekBook(mondays[2], "error", None, "worker crashed"),
            WeekBook(
                mondays[3], "valid", Book((Position("BBB", 0.5, 0.25), Position("CCC", -0.5, 0.25)))
            ),
        ]
    return mkt, books


def _last_traded_close(mkt: MarketData, k: int, s: int) -> float:
    while not mkt.traded[k, s]:
        k -= 1
    return float(mkt.close[k, s])


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_accounting_identity(seed):
    """final equity - initial == price P&L + funding - costs, with funding recomputed from the
    market's events and the position path the fills imply (never from the engine's own record)."""

    mkt, books = _scenario(seed, random_books=True)
    res = _run(books, mkt, config=POLICY_CFG, m=2.0, start=mkt.hours[24])
    fills = res.fills
    assert set(fills.reason) >= {"rebalance", "pending", "no_notice", "settlement_residual"}
    last = len(mkt.hours) - 1
    marks = math.fsum(
        holding.quantity * _last_traded_close(mkt, last, mkt.symbol_index(s))
        for s, holding in res.final_state.holdings.items()
    )
    price_pnl = math.fsum(-fills.quantity * fills.price) + marks
    costs = math.fsum(fills.cost)
    funding = []
    for i in range(len(mkt.funding_hour)):
        k, s = int(mkt.funding_hour[i]), int(mkt.funding_symbol[i])
        held = fills[(fills.symbol == mkt.symbols[s]) & (fills.time < mkt.hours[k])].quantity
        q = math.fsum(held)
        if abs(q) < 1e-6:
            continue
        mark = mkt.funding_mark[i]
        if not np.isfinite(mark):
            mark = mkt.open[k, s] if mkt.traded[k, s] else _last_traded_close(mkt, k - 1, s)
        funding.append(-q * mark * mkt.funding_rate[i])
    assert len(res.funding) == len(funding)
    assert math.fsum(res.funding.amount) == pytest.approx(math.fsum(funding), abs=1e-6)
    change = res.hourly_equity.iloc[-1] - POLICY.costs.initial_equity
    assert change == pytest.approx(price_pnl + math.fsum(funding) - costs, abs=1e-6)
    assert costs > 0 and not res.final_state.ruined


@pytest.mark.parametrize(
    "cut",
    [
        "2021-04-13",  # Tuesday 00:00 of week 2: CCC's capped close is pending
        "2021-04-14 11:00",  # mid-day: AAA's no-1m delisting close is deferred, waiting for an open
    ],
)
def test_state_roundtrip_continues_identically(cut):
    """Simulating [a, c) equals simulating [a, b), checkpointing through JSON, then [b, c): the
    paper desk continues from checkpoints. Everything concatenates bit for bit, daily returns too
    when b is a midnight (a mid-day cut drops that day's return; see ``simulate``)."""

    mkt, books = _scenario(5, random_books=False)
    a, b, c = mkt.hours[24], utc(cut), mkt.hours[-1] + HOUR
    full = _run(books, mkt, config=POLICY_CFG, m=2.0, start=a)
    first = _run(books, mkt, config=POLICY_CFG, m=2.0, start=a, end=b)
    if b == b.normalize():
        assert "CCC" in first.final_state.pending and len(first.final_state.holdings) == 3
    else:
        assert first.final_state.deferred == {"AAA": "n-aaa"}  # the deferral crosses the cut
    payload = json.loads(json.dumps(first.final_state.to_json()))
    resumed = EngineState.from_json(payload)
    assert resumed == first.final_state
    second = _run(books, mkt, config=POLICY_CFG, m=2.0, start=b, end=c, state=resumed)
    assert resumed.to_json() == payload  # simulate never mutates the caller's state

    def joined(name):
        return pd.concat([getattr(first, name), getattr(second, name)], ignore_index=True)

    pd.testing.assert_series_equal(
        pd.concat([first.hourly_equity, second.hourly_equity]), full.hourly_equity, check_exact=True
    )
    if b == b.normalize():
        pd.testing.assert_series_equal(
            pd.concat([first.daily_returns, second.daily_returns]),
            full.daily_returns,
            check_exact=True,
        )
    for name in ("fills", "events", "funding", "weekly_positions"):
        expected = getattr(full, name).reset_index(drop=True)
        pd.testing.assert_frame_equal(joined(name), expected, check_exact=True)
    assert second.final_state.to_json() == full.final_state.to_json()
    assert set(full.fills.reason) >= {"pending", "settlement_residual", "no_notice"}


# --------------------------------------------------------------------------------------------------
# driving the engine hour by hour (the paper desk), state checkpoints, configuration


def test_hourly_driving_matches_simulate():
    """The desk drives rebalance + step_hour itself; it must take exactly simulate's path."""

    mkt, books = _scenario(4, random_books=True)
    batch = _run(books, mkt, config=POLICY_CFG, start=mkt.hours[24])
    due = {week.decision_time: week for week in books}
    state, out = initial_state(mkt.hours[24], POLICY_CFG), Recorder()
    for k, t in enumerate(mkt.hours):
        if k < 24:
            continue
        if t in due:
            rebalance(state, due[t], mkt, k, m=1.0, config=POLICY_CFG, out=out)
        step_hour(state, mkt, k, m=1.0, config=POLICY_CFG, out=out)
    pd.testing.assert_series_equal(out.equity_series(), batch.hourly_equity, check_exact=True)
    pd.testing.assert_frame_equal(out.fills_frame(), batch.fills, check_exact=True)
    assert state.to_json() == batch.final_state.to_json()


def test_hour_order_is_enforced():
    mkt = _mkt(*_flat(3))
    week = _week("2021-04-05", ("AAA", 1.0, 0.1))
    state, out = initial_state(mkt.hours[0], INF_CAP), Recorder()
    with pytest.raises(ValueError, match="hour"):
        step_hour(state, mkt, 1, m=1.0, config=INF_CAP, out=out)  # hour 0 not done yet
    step_hour(state, mkt, 0, m=1.0, config=INF_CAP, out=out)
    with pytest.raises(ValueError, match="hour"):
        rebalance(state, week, mkt, 0, m=1.0, config=INF_CAP, out=out)  # too late for hour 0
    later = _week("2021-04-05 01:00", ("AAA", 1.0, 0.1))
    rebalance(state, later, mkt, 1, m=1.0, config=INF_CAP, out=out)
    with pytest.raises(RuntimeError, match="rebalance"):
        rebalance(state, later, mkt, 1, m=1.0, config=INF_CAP, out=out)  # twice in one hour
    step_hour(state, mkt, 1, m=1.0, config=INF_CAP, out=out)
    assert state.time == mkt.hours[2] and state.holdings["AAA"].quantity == 1000.0


def test_checkpoint_is_refused_in_the_middle_of_an_hour():
    """An hour's rebalance and step share bookkeeping (funding charged, participation spent) that a
    checkpoint does not carry: a checkpoint between them would charge the 01:00 funding twice on
    resumption. So the state refuses to checkpoint mid-hour, another recorder cannot finish the
    hour, and simulate refuses such a state; between hours all is fine."""

    mkt = _mkt(*_flat(3), funding=[(1, 0, 1e-4, 100.0)])
    state, out = initial_state(mkt.hours[0], INF_CAP), Recorder()
    rebalance(state, LONG_WEEK[0], mkt, 0, m=1.0, config=INF_CAP, out=out)  # buys 1000 at 00:00
    step_hour(state, mkt, 0, m=1.0, config=INF_CAP, out=out)
    later = _week("2021-04-05 01:00", ("AAA", 0.5, 0.1))
    rebalance(state, later, mkt, 1, m=1.0, config=INF_CAP, out=out)  # funding charged, then sells
    with pytest.raises(RuntimeError, match="cannot checkpoint in the middle of the hour"):
        state.to_json()
    with pytest.raises(RuntimeError, match="opened by another recorder"):
        step_hour(state, mkt, 1, m=1.0, config=INF_CAP, out=Recorder())
    with pytest.raises(RuntimeError, match="middle of the hour at .*: finish it with step_hour"):
        simulate(
            [],
            mkt,
            start=mkt.hours[1],
            end=mkt.hours[2],
            cost_multiplier=1.0,
            config=INF_CAP,
            state=state,
        )
    step_hour(state, mkt, 1, m=1.0, config=INF_CAP, out=out)
    assert [row[5] for row in out.funding] == [_close(-10.0)]  # 1000 * 100 * 1e-4, charged once
    resumed = EngineState.from_json(json.loads(json.dumps(state.to_json())))
    # E at 01:00 = 100000 - 75 (entry) - 10 (funding) = 99915 -> 0.5 * 99915 / 100 = 499.575 units
    assert resumed == state and resumed.holdings["AAA"].quantity == pytest.approx(499.575, abs=1e-9)
    step_hour(resumed, mkt, 2, m=1.0, config=INF_CAP, out=Recorder())  # a fresh recorder is fine
    assert resumed.time == mkt.hours[2] + HOUR


def test_simulate_rejects_misaligned_inputs():
    mkt = _mkt(*_flat(4))
    week = _week("2021-04-05", ("AAA", 1.0, 0.1))
    with pytest.raises(ValueError, match="state"):
        _run([week], mkt, start="2021-04-05 01:00", state=initial_state(mkt.hours[0], INF_CAP))
    off_grid = WeekBook(utc("2021-04-05 01:30"), "valid", week.book)
    with pytest.raises(KeyError):
        _run([off_grid], mkt)
    with pytest.raises(ValueError, match="duplicate"):
        _run([week, week], mkt)
    with pytest.raises(KeyError):
        _run([week], mkt, end="2021-04-05 06:00")  # past the market's last hour


def test_events_are_time_ordered():
    """Events carry their own times (1m stops, exits, settlements) while symbols are processed in
    name order, so SimResult.events is sorted stably by (time, symbol, kind)."""

    window = _minutes("n1", "2021-04-05 10:00", 120, {"10:32": EXIT_BAR})
    o, h, lo, c = _flat(13)
    lo = [95.0] * 13
    bbb_low = list(lo)
    bbb_low[10] = 89.0  # BBB's 10:00 bar touches its 90 stop
    mkt = _panel(
        {"AAA": (o, h, lo, c), "BBB": (o, h, bbb_low, c)},
        exits=[_exit(price=97.0)],
        minutes=[window],
    )
    res = _run([_week("2021-04-05", ("AAA", 0.5, 0.10), ("BBB", 0.5, 0.10))], mkt)
    rows = list(zip(res.events.time, res.events.symbol, res.events.kind, strict=True))
    # AAA is processed first (its exit fills at 10:32), BBB second (stopped at 10:00)
    assert rows == [
        (utc("2021-04-05 10:00"), "BBB", "stop"),
        (utc("2021-04-05 10:32"), "AAA", "delisting"),
    ]
    assert res.events.index.tolist() == [0, 1]


def test_state_json_roundtrip_is_bit_exact():
    awkward = [0.1 + 0.2, 1.0 / 3.0, 5e-324, 123046.63467454165]
    state = EngineState(
        time=utc("2021-04-05 10:00"),
        cash=awkward[0],
        holdings={
            "BBB": Holding(
                -awkward[3],
                -1,
                awkward[1] * 300,
                awkward[1] * 250,
                utc("2021-04-12"),
                utc("2021-04-05"),
            ),
            "AAA": Holding(awkward[1], 1, 90.0, 100.0, utc("2021-04-05"), utc("2021-04-05")),
        },
        pending={"BBB": awkward[2]},  # the smallest subnormal survives the trip
        deferred={"BBB": "n-bbb"},
    )
    payload = json.loads(json.dumps(state.to_json()))
    back = EngineState.from_json(payload)
    assert back == state
    assert back.cash.hex() == state.cash.hex()
    assert back.holdings["BBB"].quantity.hex() == state.holdings["BBB"].quantity.hex()
    assert list(payload["holdings"]) == ["AAA", "BBB"]  # canonical order
    assert back.to_json() == state.to_json()


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d: d["holdings"]["AAA"].update(side=-1),  # side disagrees with the quantity
        lambda d: d["pending"].update(CCC="0x1.0p+0"),  # pending without a holding
        lambda d: d["deferred"].update(CCC="n1"),  # a deferred close without a holding
        lambda d: d["pending"].update(AAA="0x1.0p+0"),  # pending that would add to a long
        lambda d: d.update(cash=1.5),  # a float that did not go through float.hex
        lambda d: d.update(version=99),
        lambda d: d.update(version=1),  # a checkpoint from before held_since: refused
        lambda d: d["holdings"]["AAA"].pop("held_since"),  # a holding without held_since
        lambda d: d["holdings"]["AAA"].update(held_since="2021-04-19T00:00:00+00:00"),  # > entry
        lambda d: d.update(ruined=True),  # ruined with holdings
    ],
)
def test_from_json_rejects_a_corrupt_state(corrupt):
    state = EngineState(
        time=utc("2021-04-05"),
        cash=10.0,
        holdings={"AAA": Holding(5.0, 1, 90.0, 100.0, utc("2021-04-12"), utc("2021-04-05"))},
        pending={},
    )
    payload = state.to_json()
    corrupt(payload)
    with pytest.raises((ValueError, TypeError)):
        EngineState.from_json(payload)


def test_engine_config_from_policy():
    assert EngineConfig.from_policy() == EngineConfig(
        fee_bps=5.0,
        slippage_bps=2.5,
        stop_extra_bps=5.0,
        delisting_extra_bps=25.0,
        participation=0.001,
        participation_lookback_hours=24,
        dust_fraction=1e-9,
        initial_equity=100_000.0,
        no_notice_lookback_days=7,
        execution_delay_hours=3,
    )
    cheaper = dataclasses.replace(POLICY, costs=dataclasses.replace(POLICY.costs, fee_bps=4.0))
    assert EngineConfig.from_policy(cheaper).fee_bps == 4.0
    state = initial_state(utc("2021-04-05"), POLICY_CFG)
    assert (state.cash, state.holdings, state.pending, state.ruined) == (100_000.0, {}, {}, False)
    assert set(FILL_REASONS) == {
        "rebalance",
        "pending",
        "stop",
        "stop_gap",
        "delisting",
        "delisting_1h",
        "no_notice",
        "settlement_residual",
    }
    assert {"DELIVERY_RESIDUAL_POSITION", "SETTLEMENT_WITHOUT_NOTICE"} <= set(EVENT_KINDS)


def test_cost_multiplier_scales_every_cost():
    mkt = _mkt([100, 100, 100], [101, 101, 101], [99, 89, 95], [100, 90, 96])
    res = _run([_week("2021-04-05", ("AAA", 1.0, 0.10))], mkt, m=2.0)
    assert _fills(res).cost.tolist() == [_close(150.0), _close(225.0)]  # 2 x (75, 112.5)
    assert res.hourly_equity.iloc[-1] == _close(100000 - 150 - 100000 + 90000 - 225)
    assert res.cost_multiplier == 2.0


def test_market_rejects_inconsistent_traded_bars():
    o, h, lo, c = _flat(3)
    with pytest.raises(ValueError, match="traded"):
        _mkt(o, h, [99, 101.5, 99], c)  # low above the open on a traded bar
    with pytest.raises(ValueError, match="traded"):
        _mkt([100, NAN, 100], h, lo, c)  # a traded bar with no open
    _mkt([100, NAN, 100], h, lo, c, traded=[True, False, True])  # fine when untraded
    good = _mkt(o, h, lo, c)
    fields = {f.name: getattr(good, f.name) for f in dataclasses.fields(MarketData) if f.init}
    with pytest.raises(ValueError, match="UTC"):
        MarketData(
            **{**fields, "hours": pd.date_range("2021-04-05", periods=3, freq="h", unit="us")}
        )
    with pytest.raises(ValueError, match="hourly"):
        gapped = pd.DatetimeIndex(
            [utc("2021-04-05"), utc("2021-04-05 01:00"), utc("2021-04-05 03:00")]
        )
        MarketData(**{**fields, "hours": gapped})
