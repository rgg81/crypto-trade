"""Organizer-only actual engine transitions over explicitly unknown synthetic observations."""

import dataclasses
import json
import math
from types import MethodType, SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v9.test_host_and_workflow import service
from tests.tournament.v9.unobserved_fixture import make_unobserved_store

from crypto_trade.tournament.v9 import coupled, engine, platform, simulation
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.market import DelistingExit, MarketData, MinuteWindow
from crypto_trade.tournament.v9.sdk import Book, Position
from crypto_trade.tournament.v9.unobserved import UnobservedTradeDataError


def market(*, funding=False, delayed_exit=False):
    hours = pd.date_range("2026-01-05", periods=10, freq="h", tz="UTC", unit="us")
    values = np.full((10, 2), 100.0)
    values[4:6, 1] = np.nan
    volume = np.full((10, 2), 1e9)
    volume[4:6, 1] = np.nan
    traded = np.ones((10, 2), dtype=bool)
    traded[4:6, 1] = False
    exits, minutes = (), ()
    if delayed_exit:
        when = hours[6] + pd.Timedelta(minutes=5)
        exits = (
            DelistingExit(
                "notice", "ZZZ", hours[3], hours[3] + pd.Timedelta(minutes=30), 100.0, None
            ),
        )
        minutes = (
            MinuteWindow(
                "notice",
                "ZZZ",
                pd.DatetimeIndex([when]),
                np.array([100.0]),
                np.array([101.0]),
                np.array([99.0]),
                np.array([1.0]),
            ),
        )
    return MarketData(
        hours=hours,
        symbols=("AAA", "ZZZ"),
        open=values.copy(),
        high=values + 1,
        low=values - 1,
        close=values.copy(),
        quote_volume=volume,
        traded=traded,
        funding_hour=np.array([4], dtype=int) if funding else np.array([], dtype=int),
        funding_symbol=np.array([1], dtype=int) if funding else np.array([], dtype=int),
        funding_rate=np.array([0.01]) if funding else np.array([]),
        funding_mark=np.array([100.0]) if funding else np.array([]),
        exits=exits,
        minutes=minutes,
        terminations={},
        unobserved=(
            dict(
                symbol="ZZZ",
                start=hours[4].isoformat(),
                end=hours[6].isoformat(),
                active_end=(hours[5] + pd.Timedelta(minutes=30)).isoformat(),
            ),
        ),
    )


def configuration(*, participation=math.inf):
    return dataclasses.replace(
        engine.EngineConfig.from_policy(),
        execution_delay_hours=0,
        participation=participation,
        participation_lookback_hours=3,
    )


def account(data, *, k=4, quantity=10.0, held_since=None):
    cfg = configuration()
    state = engine.initial_state(data.hours[k], cfg)
    since = data.hours[0] if held_since is None else held_since
    state.cash -= quantity * 100
    state.holdings["ZZZ"] = engine.Holding(
        quantity,
        1 if quantity > 0 else -1,
        50 if quantity > 0 else 150,
        100,
        since,
        since,
    )
    return state


@pytest.mark.parametrize("quantity", [10.0, -10.0])
@pytest.mark.parametrize("multiplier", [1.0, 2.0])
def test_nonzero_long_and_short_cannot_mark_through_unknown_observations(quantity, multiplier):
    data = market()
    week = engine.WeekBook(data.hours[0], "valid", Book((Position("ZZZ", quantity / 100, 0.4),)))
    with pytest.raises(UnobservedTradeDataError) as held:
        engine.simulate(
            [week],
            data,
            start=data.hours[0],
            end=data.hours[8],
            cost_multiplier=multiplier,
            config=configuration(),
        )
    assert held.value.evidence["symbol"] == "ZZZ"
    assert held.value.evidence["dependency"] == "continuous_position_valuation"


@pytest.mark.parametrize("weight", [None, 0.0])
def test_actual_empty_or_explicit_zero_weight_account_continues_without_fake_prices(weight):
    data = market()
    positions = () if weight is None else (Position("ZZZ", weight, 0.1),)
    week = engine.WeekBook(data.hours[4], "valid", Book(positions))
    result = engine.simulate(
        [week],
        data,
        start=data.hours[4],
        end=data.hours[6],
        cost_multiplier=1.0,
        config=configuration(),
    )
    assert result.fills.empty and result.final_state.holdings == {}
    assert result.hourly_equity.eq(configuration().initial_equity).all()
    assert np.isnan(data.close[4:6, 1]).all() and np.isnan(data.quote_volume[4:6, 1]).all()


def test_known_pre_gap_close_leaves_real_flat_state_that_can_continue():
    data = market()
    books = [
        engine.WeekBook(data.hours[0], "valid", Book((Position("ZZZ", 0.1, 0.4),))),
        engine.WeekBook(data.hours[3], "valid", Book(())),
    ]
    result = engine.simulate(
        books,
        data,
        start=data.hours[0],
        end=data.hours[8],
        cost_multiplier=1.0,
        config=configuration(),
    )
    assert len(result.fills) == 2 and result.fills.time.max() == data.hours[3]
    assert not result.final_state.holdings
    assert (
        result.final_state.cash < configuration().initial_equity
    )  # Actual paid fills, not0PnL fallback.


@pytest.mark.parametrize("weight", [0.1, -0.1])
def test_actual_known_mandatory_minute_exit_before_gap_leaves_account_flat(weight):
    data = market()
    announced = data.hours[3]
    exit_time = announced + pd.Timedelta(minutes=30)
    fill_time = announced + pd.Timedelta(minutes=35)
    window = MinuteWindow(
        "known-notice",
        "ZZZ",
        pd.DatetimeIndex([fill_time]),
        np.array([100.0]),
        np.array([101.0]),
        np.array([99.0]),
        np.array([1.0]),
    )
    data = dataclasses.replace(
        data,
        minutes=(window,),
        exits=(DelistingExit("known-notice", "ZZZ", announced, exit_time, 100.0, None),),
    )
    week = engine.WeekBook(data.hours[0], "valid", Book((Position("ZZZ", weight, 0.4),)))
    result = engine.simulate(
        [week],
        data,
        start=data.hours[0],
        end=data.hours[8],
        cost_multiplier=1.0,
        config=configuration(),
    )
    assert list(result.fills.reason) == ["rebalance", "delisting"]
    assert result.fills.iloc[-1].time == fill_time < data.hours[4]
    assert not result.final_state.holdings and not result.final_state.pending
    assert result.final_state.cash < configuration().initial_equity


def test_flat_pending_checkpoint_is_not_a_reachable_account_state():
    data = market()
    state = engine.initial_state(data.hours[4], configuration())
    state.pending["ZZZ"] = 1.0
    with pytest.raises(ValueError, match="without a holding"):
        engine.EngineState.from_json(state.to_json())


@pytest.mark.parametrize("kind", ["holding", "pending", "deferred", "governor", "funding"])
def test_hour_refusal_preserves_account_cash_pending_state_and_recorder(kind):
    data = market(funding=kind == "funding")
    state = account(data)
    if kind == "pending":
        state.pending["ZZZ"] = -5.0
    elif kind == "deferred":
        state.deferred["ZZZ"] = "notice"
    elif kind == "governor":
        state.halted, state.maximum_drawdown = True, 0.2
    before = state.to_json()
    out = engine.Recorder()
    with pytest.raises(UnobservedTradeDataError):
        engine.step_hour(state, data, 4, m=1.0, config=configuration(), out=out)
    assert state.to_json() == before
    assert not out.fills and not out.funding and not out.events and not out.equity
    assert out._hour is None and not state.hour_open


def test_previous_valuation_endpoint_cannot_be_replaced_by_an_older_close():
    data = market()
    state = account(data, k=6, held_since=data.hours[6])
    before = state.to_json()
    with pytest.raises(UnobservedTradeDataError) as held:
        engine.simulate(
            [],
            data,
            start=data.hours[6],
            end=data.hours[8],
            cost_multiplier=1.0,
            config=configuration(),
            state=state,
        )
    assert held.value.evidence["dependency"] == "last_traded_close"
    assert state.to_json() == before


def test_known_funding_mark_does_not_substitute_for_unknown_trade_dependency():
    data = market(funding=True)
    state = engine.initial_state(data.hours[4], configuration())
    hour = engine._Hour(state, data, 4, configuration(), 1.0)
    before = state.cash
    out = engine.Recorder()
    with pytest.raises(UnobservedTradeDataError) as held:
        engine._charge_funding(state, "ZZZ", 10.0, 100.0, 0.01, hour, out)
    assert held.value.evidence["dependency"] == "funding_notional"
    assert state.cash == before and out.funding == []


def test_unknown_volume_in_actual_cap_lookback_rolls_back_prior_known_symbol_fill():
    data = market()
    cfg = configuration(participation=0.01)
    state = engine.initial_state(data.hours[6], cfg)
    before = state.to_json()
    book = engine.WeekBook(
        data.hours[6], "valid", Book((Position("AAA", 0.1, 0.4), Position("ZZZ", 0.1, 0.4)))
    )
    out = engine.Recorder()
    with pytest.raises(UnobservedTradeDataError) as held:
        engine.rebalance(state, book, data, 6, m=1.0, config=cfg, out=out)
    assert held.value.evidence["dependency"] == "participation_quote_volume"
    assert state.to_json() == before and out.fills == [] and out._hour is None


def test_exempt_cap_does_not_invent_a_volume_dependency_for_known_post_gap_price():
    data = market()
    week = engine.WeekBook(data.hours[6], "valid", Book((Position("ZZZ", 0.1, 0.4),)))
    result = engine.simulate(
        [week],
        data,
        start=data.hours[6],
        end=data.hours[8],
        cost_multiplier=1.0,
        config=configuration(),
    )
    assert len(result.fills) == 1 and result.fills.iloc[0].time == data.hours[6]


def test_first_known_future_minute_is_not_first_possible_fill_across_unknown_interval():
    data = market(delayed_exit=True)
    state = account(data, k=3)
    before = state.to_json()
    out = engine.Recorder()
    with pytest.raises(UnobservedTradeDataError) as held:
        engine.step_hour(state, data, 3, m=1.0, config=configuration(), out=out)
    assert held.value.evidence["dependency"] == "first_traded_minute_exit"
    assert state.to_json() == before and out.fills == []


@pytest.mark.parametrize("reason", ["no_notice", "settlement_residual"])
@pytest.mark.parametrize("quantity", [10.0, -10.0])
def test_forced_fill_cannot_bypass_observation_guard_even_at_zero_price(reason, quantity):
    data = market()
    state = engine.initial_state(data.hours[4], configuration())
    hour = engine._Hour(state, data, 4, configuration(), 1.0)
    before = state.to_json()
    with pytest.raises(UnobservedTradeDataError):
        engine._fill(state, "ZZZ", quantity, 0.0, reason, hour=hour, out=engine.Recorder())
    assert state.to_json() == before


def test_worst_price_search_cannot_omit_unknown_extrema_in_a_past_window():
    data = market()
    state = engine.initial_state(data.hours[6], configuration())
    hour = engine._Hour(state, data, 6, configuration(), 1.0)
    holding = account(data, k=6).holdings["ZZZ"]
    with pytest.raises(UnobservedTradeDataError) as held:
        engine._worst_price(data, 1, holding, hour)
    assert held.value.evidence["dependency"] == "forced_worst_price_extrema"


def test_explicit_unknown_mask_rejects_supplied_or_zero_filled_observations():
    data = market()
    prices = data.close.copy()
    prices[4:6, 1] = 100
    with pytest.raises(ValueError, match="contains supplied"):
        dataclasses.replace(data, close=prices)
    volumes = data.quote_volume.copy()
    volumes[4:6, 1] = 0
    with pytest.raises(ValueError, match="contains supplied"):
        dataclasses.replace(data, quote_volume=volumes)


def test_verified_generation_loads_real_missing_mask_and_known_mandatory_exit(tmp_path):
    fixture = make_unobserved_store(tmp_path)
    notice = fixture.store.raw_table("notices").iloc[0]
    start = notice.announced_at.floor("h") - pd.Timedelta(hours=1)
    end = pd.Timestamp(fixture.interval["end"]) + pd.Timedelta(hours=1)
    data = simulation.load_market(fixture.store, start, end, [fixture.symbol])
    missing = (data.hours >= fixture.start) & (data.hours < fixture.active_end.ceil("h"))
    assert missing.any() and not data.traded[missing].any()
    for name in simulation.BAR_ARRAYS:
        assert np.isnan(getattr(data, name)[missing]).all()
    assert tuple(
        {key: value if key == "symbol" else value.isoformat() for key, value in entry.items()}
        for entry in data.unobserved
    ) == (fixture.interval,)
    k = data.hours.get_loc(fixture.start)
    with pytest.raises(UnobservedTradeDataError, match="last_traded_close"):
        data.last_traded_close(k, 0)

    for weight in (0.1, -0.1):
        book = engine.WeekBook(start, "valid", Book((Position(fixture.symbol, weight, 0.4),)))
        result = engine.simulate(
            [book], data, start=start, end=end, cost_multiplier=1.0, config=configuration()
        )
        exits = result.fills.loc[result.fills.reason == "delisting"]
        assert len(exits) == 1 and exits.iloc[0].time < fixture.start
        assert exits.iloc[0].price > 0 and exits.iloc[0].cost > 0
        assert not result.final_state.holdings

    benchmark = simulation.load_market(fixture.store, start, end, [fixture.store.benchmarks["BTC"]])
    assert benchmark.unobserved == ()


@pytest.mark.parametrize("multiplier", [1.0, 2.0])
def test_coupled_guard_retains_private_content_bound_failure_without_a_success_result(
    tmp_path, monkeypatch, multiplier
):
    data = market()
    source = tmp_path / "source.py"
    source.write_text("def build_strategy(configuration):\n    return None\n")
    store = SimpleNamespace(id="synthetic-only-store", symbols=data.symbols)
    worker = SimpleNamespace(configuration={})
    monkeypatch.setattr(coupled, "load_market", lambda *args, **kwargs: data)

    def decisions(*args, **kwargs):
        week = engine.WeekBook(data.hours[0], "valid", Book((Position("ZZZ", 0.1, 0.4),)))
        kwargs["on_week"](week)
        return BookStream((week,))

    monkeypatch.setattr(coupled, "run_strategy", decisions)
    root = tmp_path / "private-failures"
    with pytest.raises(UnobservedTradeDataError):
        coupled.run_coupled(
            source,
            store,
            start=data.hours[0],
            end=data.hours[8],
            worker=worker,
            cost_multiplier=multiplier,
            training_start=data.hours[0],
            warmup_start=data.hours[0],
            config=configuration(),
            failure_root=root,
        )
    files = list(root.glob("*.json"))
    assert len(files) == 1 and files[0].stat().st_mode & 0o222 == 0
    receipt = json.loads(files[0].read_bytes())
    assert receipt["successful_simulation"] is False
    assert receipt["context"]["cost_multiplier"] == multiplier
    assert receipt["dependency"]["dependency"] == "continuous_position_valuation"
    assert receipt["dependency"]["account_before_action"]["holdings"]["ZZZ"]["quantity"] != 0
    assert not (source.parent / "integrity-failures").exists()


@pytest.mark.parametrize("kind", ["baseline", "main", "robustness", "ablation"])
def test_failed_engine_dependency_consumes_ordinary_ticket_and_exact_cache_never_returns_pnl(
    tmp_path, monkeypatch, kind
):
    host, _, _ = service(tmp_path, monkeypatch)
    source = tmp_path / "strategy.py"
    source.write_text("def build_strategy(configuration):\n    return None\n")
    if kind in ("robustness", "ablation"):
        main = host.evaluate("team-01", source, {})
        host.freeze("team-01", main["identity"])
    host.store.exposed_symbols = lambda *args: []
    host._run = MethodType(platform.EvaluationService._run, host)
    calls = []

    def actual_engine(*args, **kwargs):
        calls.append(kwargs["cost_multiplier"])
        data = market()
        week = engine.WeekBook(data.hours[0], "valid", Book((Position("ZZZ", 0.1, 0.4),)))
        return engine.simulate(
            [week],
            data,
            start=data.hours[0],
            end=data.hours[8],
            cost_multiplier=1.0,
            config=configuration(),
        )

    monkeypatch.setattr(platform, "run_coupled", actual_engine)
    args = dict(kind=kind, automatic=kind in ("robustness", "ablation"))
    first = host.evaluate("team-01", source, {"span": 2}, **args)
    second = host.evaluate("team-01", source, {"span": 2}, **args)
    assert first == second and calls == [1.0]
    assert (
        first["status"] == "ineligible"
        and "qualification" not in first
        and "scenarios" not in first
    )
    assert host.ledger.status("team-01")["configurations"][kind] == 1
    public = platform.participant_feedback(first)
    assert set(public) == {"report_schema", "identity", "status"}
    assert "ZZZ" not in json.dumps(public) and "2026-01-05" not in json.dumps(public)
    receipts = list((host.root / "integrity-failures").glob("*.json"))
    assert (
        len(receipts) == 1
        and json.loads(receipts[0].read_bytes())["successful_simulation"] is False
    )
