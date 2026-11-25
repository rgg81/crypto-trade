"""Task 20: the simulation glue -- the market a stage trades on, and the engine at every cost.

``load_market`` slices the frozen arrays over ``[start - 24h, end)`` (the participation cap reads
the 24 hours before the first one) and carries the funding events, the delisting exits with their
1m windows and the no-notice terminations of the symbols it is asked for, and of no other.
``evaluate_stream`` runs the engine over a stage window, flat at the policy's initial equity, at
every policy cost multiplier, and refuses a stream whose decisions in that window are not exactly
the stage's Mondays (ruling R-STAGE-MONDAYS).
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import fixture_facts, make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8.books import BookStream, load_strategy, run_in_process
from crypto_trade.tournament.v8.engine import EngineConfig, WeekBook, simulate
from crypto_trade.tournament.v8.market import MarketData
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk.api import BookLimits
from crypto_trade.tournament.v8.simulation import (
    evaluate_stream,
    in_force_settlements,
    load_market,
    stage_weeks,
    strict_json,
)
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, mondays, stage_bounds, stage_mondays, utc

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
HOUR = pd.Timedelta(hours=1)
PREFIX = pd.Timedelta(hours=POLICY.costs.participation_lookback_hours)
LIMITS = BookLimits(**dataclasses.asdict(POLICY.limits))
# A generation from 2020-01-06 (the warm-up) through 2026-05-11: the whole IS stage, the holdout
# and one catch-up Monday (2026-05-04), with the IS mount cut at the holdout start beside it.
LONG_START = "2020-01-06"
LONG_WEEKS = 331
CATCHUP_END = utc("2026-05-11")
IS_START, IS_END = stage_bounds(Stage.IS)


@pytest.fixture(scope="module")
def short(tmp_path_factory) -> CausalStore:
    return CausalStore.open(make_fixture_store(tmp_path_factory.mktemp("simulation-short")))


@pytest.fixture(scope="module")
def generation_root(tmp_path_factory) -> Path:
    return make_fixture_store(
        tmp_path_factory.mktemp("simulation-long"), weeks=LONG_WEEKS, start=LONG_START
    )


@pytest.fixture(scope="module")
def generation(generation_root) -> CausalStore:
    return CausalStore.open(generation_root)


@pytest.fixture(scope="module")
def mount(generation_root) -> CausalStore:
    return CausalStore.open(make_fixture_mount(generation_root, IS_END))


@pytest.fixture(scope="module")
def honest_is(mount) -> BookStream:
    """The kit's in-process pass of the honest fixture over the IS Mondays, on the IS mount."""

    strategy = load_strategy(FIXTURES / "honest_rank.py")
    return run_in_process(
        strategy, mount, stage_mondays(Stage.IS), limits=LIMITS, run_seed=POLICY.runtime.run_seed
    )


@pytest.fixture(scope="module")
def honest_eval(honest_is, mount):
    return evaluate_stream(honest_is, mount, stage=Stage.IS)


def _symbols(stream: BookStream) -> list[str]:
    return sorted(
        {p.symbol for week in stream.weeks if week.status == "valid" for p in week.book.positions}
    )


# --------------------------------------------------------------------------------------------------
# load_market


def test_load_market_slices_the_prefix_and_the_window(short) -> None:
    start, end = utc("2021-08-02"), utc("2021-11-01")
    symbols = ["BTCUSDT", fixture_facts().delisted, fixture_facts().terminated]
    market = load_market(short, start, end, symbols)
    assert isinstance(market, MarketData)
    assert market.hours[0] == start - PREFIX  # exactly the 24 h the cap reads, not 23 or 25
    assert market.hours[-1] == end - HOUR
    assert market.hours.unit == "us" and str(market.hours.tz) == "UTC"
    assert len(market.hours) == (end - start + PREFIX) // HOUR
    assert market.symbols == tuple(symbols)
    lo = int(short.hours.get_loc(start - PREFIX))
    hi = int(short.hours.get_loc(end))
    columns = [short.symbols.index(symbol) for symbol in symbols]
    for field in ("open", "high", "low", "close", "quote_volume"):
        raw = np.asarray(short.raw_array(f"bars/{field}"))[lo:hi][:, columns]
        np.testing.assert_array_equal(getattr(market, field), raw)
    traded = np.asarray(short.raw_array("traded"))[lo:hi][:, columns]
    assert market.traded.dtype == np.bool_
    np.testing.assert_array_equal(market.traded, traded)


def test_load_market_carries_the_exits_windows_terminations_and_funding_of_its_symbols(short):
    facts = fixture_facts()
    start, end = utc("2021-08-02"), utc("2021-11-01")
    assert start <= facts.announced_at < end and start <= facts.last_real_bar < end
    symbols = [facts.delisted, facts.terminated, facts.funding_switch[0], "BTCUSDT"]
    market = load_market(short, start, end, symbols)

    (exit_,) = market.exits
    assert (exit_.notice_id, exit_.symbol) == (facts.notice_id, facts.delisted)
    assert exit_.announced_at == facts.announced_at
    assert exit_.exit_time == facts.exit_time
    assert exit_.exit_price == facts.exit_price
    assert exit_.settlement_at == facts.settlement_at
    window = market.window(exit_)
    assert window is not None and window.symbol == facts.delisted
    assert market.exit_fill_time(exit_) == facts.exit_fill_minute
    assert dict(market.terminations) == {facts.terminated: facts.last_real_bar}

    funding = short.raw_table("funding")
    expected = funding.loc[
        funding["symbol"].isin(symbols)
        & (funding["funding_time"] >= start - PREFIX)
        & (funding["funding_time"] < end)
    ]
    assert len(market.funding_hour) == len(expected) > 0
    floors = pd.DatetimeIndex(expected["funding_time"]).floor("h")
    assert list(market.hours[market.funding_hour]) == list(floors)  # jitter: the floor hour
    named = [market.symbols[i] for i in market.funding_symbol]
    assert named == expected["symbol"].tolist()
    np.testing.assert_array_equal(market.funding_rate, expected["rate"].to_numpy())
    np.testing.assert_array_equal(market.funding_mark, expected["mark_price"].to_numpy())


def test_load_market_carries_nothing_for_other_symbols(short) -> None:
    start, end = utc("2021-08-02"), utc("2021-11-01")
    market = load_market(short, start, end, ["BTCUSDT"])
    assert market.exits == () and market.minutes == () and dict(market.terminations) == {}
    assert {market.symbols[i] for i in market.funding_symbol} == {"BTCUSDT"}


def test_load_market_keeps_an_event_only_inside_its_hours(short) -> None:
    facts = fixture_facts()
    after = load_market(short, utc("2021-11-08"), utc("2021-12-06"), [facts.terminated])
    assert dict(after.terminations) == {}  # the termination is before this market
    before = load_market(short, utc("2021-06-07"), utc("2021-07-05"), [facts.delisted])
    assert before.exits == () and before.minutes == ()  # the notice is after this market


def test_load_market_refuses_what_it_cannot_serve(short) -> None:
    with pytest.raises(ValueError, match="24"):
        load_market(short, short.start, short.start + pd.Timedelta(weeks=1), ["BTCUSDT"])
    with pytest.raises(ValueError, match="horizon"):
        load_market(short, utc("2021-06-07"), short.end + pd.Timedelta(weeks=1), ["BTCUSDT"])
    with pytest.raises(KeyError, match="NOTLISTEDUSDT"):
        load_market(short, utc("2021-06-07"), utc("2021-07-05"), ["BTCUSDT", "NOTLISTEDUSDT"])
    with pytest.raises(ValueError, match="whole hour"):
        load_market(short, utc("2021-06-07 00:30"), utc("2021-07-05"), ["BTCUSDT"])
    with pytest.raises(ValueError, match="after"):
        load_market(short, utc("2021-07-05"), utc("2021-07-05"), ["BTCUSDT"])
    with pytest.raises(ValueError, match="symbol"):
        load_market(short, utc("2021-06-07"), utc("2021-07-05"), [])
    with pytest.raises(ValueError, match="twice"):
        load_market(short, utc("2021-06-07"), utc("2021-07-05"), ["BTCUSDT", "BTCUSDT"])
    with pytest.raises(TypeError):
        load_market(short, utc("2021-06-07"), utc("2021-07-05"), "BTCUSDT")


def test_load_market_ends_at_the_horizon(short) -> None:
    market = load_market(short, short.end - pd.Timedelta(weeks=1), short.end, ["BTCUSDT"])
    assert market.hours[-1] == short.end - HOUR


def test_a_revision_supersedes_the_settlement_it_was_announced_before() -> None:
    t = utc("2024-01-01")
    day = pd.Timedelta(days=1)
    rows = [
        # A names X and Y, settling on day 10; B, on day 5, moves X to day 20.
        ("A", "XUSDT", t, t + 10 * day),
        ("A", "YUSDT", t, t + 10 * day),
        ("B", "XUSDT", t + 5 * day, t + 20 * day),
        # C has no settlement time.
        ("C", "ZUSDT", t, pd.NaT),
        # D settles W on day 3; E names W again on day 30, after D settled (a relisting).
        ("D", "WUSDT", t, t + 3 * day),
        ("E", "WUSDT", t + 30 * day, t + 40 * day),
        # F and G name V at the same instant: the later settlement is the one in force.
        ("F", "VUSDT", t, t + 6 * day),
        ("G", "VUSDT", t, t + 9 * day),
    ]
    frame = pd.DataFrame(rows, columns=["notice_id", "symbol", "announced_at", "settlement_at"])
    frame["settlement_at"] = pd.to_datetime(frame["settlement_at"], utc=True).dt.as_unit("us")
    assert in_force_settlements(frame) == {
        ("A", "XUSDT"): None,
        ("A", "YUSDT"): t + 10 * day,
        ("B", "XUSDT"): t + 20 * day,
        ("C", "ZUSDT"): None,
        ("D", "WUSDT"): t + 3 * day,
        ("E", "WUSDT"): t + 40 * day,
        ("F", "VUSDT"): None,
        ("G", "VUSDT"): t + 9 * day,
    }


# --------------------------------------------------------------------------------------------------
# evaluate_stream


def test_evaluate_stream_runs_every_cost_multiplier_flat_over_the_stage(honest_eval) -> None:
    results, summaries = honest_eval
    multipliers = tuple(float(m) for m in POLICY.costs.cost_multipliers)
    assert tuple(results) == multipliers == tuple(summaries)
    for m in multipliers:
        res, summary = results[m], summaries[m]
        assert res.cost_multiplier == m
        assert res.hourly_equity.index[0] == IS_START + HOUR
        assert res.hourly_equity.index[-1] == IS_END
        assert res.daily_returns.index[0] == IS_START
        assert res.daily_returns.index[-1] == IS_END - pd.Timedelta(days=1)
        assert res.fills["time"].min() >= IS_START  # starts flat: the first fill is the first book
        assert summary["stage"] == "is" and summary["cost_multiplier"] == m
        assert summary["weeks"] == len(stage_mondays(Stage.IS))
        assert summary["stops"]["counterfactual_no_stop_pnl"] is not None  # the market was passed
        assert summary["regime_cells"] is not None and len(summary["regime_cells"]) == 4
        json.dumps(strict_json(summary), allow_nan=False)
    assert summaries[2.0]["cost_drag"] > summaries[1.0]["cost_drag"] > 0.0


def test_evaluate_stream_is_the_engine_on_the_loaded_market(honest_is, honest_eval, mount):
    results, _ = honest_eval
    market = load_market(mount, IS_START, IS_END, _symbols(honest_is))
    direct = simulate(
        list(honest_is.weeks),
        market,
        start=IS_START,
        end=IS_END,
        cost_multiplier=1.0,
        config=EngineConfig.from_policy(),
    )
    pd.testing.assert_series_equal(results[1.0].daily_returns, direct.daily_returns)
    pd.testing.assert_series_equal(results[1.0].hourly_equity, direct.hourly_equity)
    first_fill = IS_START + POLICY.lifecycle.execution_delay_hours * HOUR
    assert results[1.0].fills["time"].min() == first_fill
    waiting = results[1.0].hourly_equity.loc[:first_fill]
    assert (waiting == POLICY.costs.initial_equity).all()  # cash before execution


def test_evaluate_stream_scores_only_the_stage_window_of_a_continuous_pass(
    honest_is, honest_eval, mount
):
    # A pass that starts before IS: the books before the stage are ignored and the run starts flat.
    strategy = load_strategy(FIXTURES / "honest_rank.py")
    earlier = run_in_process(
        strategy,
        mount,
        mondays(utc("2021-03-01"), IS_END),
        limits=LIMITS,
        run_seed=POLICY.runtime.run_seed,
    )
    assert earlier.weeks[0].decision_time < IS_START
    results, summaries = evaluate_stream(earlier, mount, stage=Stage.IS)
    reference, reference_summaries = honest_eval
    for m in results:
        pd.testing.assert_series_equal(results[m].daily_returns, reference[m].daily_returns)
        assert summaries[m] == reference_summaries[m]


def test_evaluate_stream_honours_the_config(honest_is, mount) -> None:
    free = dataclasses.replace(
        EngineConfig.from_policy(),
        fee_bps=0.0,
        slippage_bps=0.0,
        stop_extra_bps=0.0,
        delisting_extra_bps=0.0,
        participation=math.inf,
    )
    _, summaries = evaluate_stream(honest_is, mount, stage=Stage.IS, config=free)
    assert all(summary["cost_drag"] == 0.0 for summary in summaries.values())


def _replace(stream: BookStream, index: int, week: WeekBook | None) -> BookStream:
    weeks = list(stream.weeks)
    if week is None:
        del weeks[index]
    else:
        weeks[index] = week
    return BookStream(tuple(weeks))


@pytest.mark.parametrize("index", [0, 40, -1])
def test_a_stream_missing_a_stage_monday_is_refused(honest_is, mount, index) -> None:
    gappy = _replace(honest_is, index, None)
    with pytest.raises(ValueError, match="Mondays"):
        stage_weeks(gappy, Stage.IS)
    with pytest.raises(ValueError, match="Mondays"):
        evaluate_stream(gappy, mount, stage=Stage.IS)


def test_a_stream_with_a_decision_off_the_stage_mondays_is_refused(honest_is, mount) -> None:
    moved = honest_is.weeks[40]
    tuesday = WeekBook(moved.decision_time + pd.Timedelta(days=1), "invalid", None, "moved")
    with pytest.raises(ValueError, match="Mondays"):
        evaluate_stream(_replace(honest_is, 40, tuesday), mount, stage=Stage.IS)


def test_stage_weeks_are_the_stage_mondays_of_the_stream(honest_is) -> None:
    weeks = stage_weeks(honest_is, Stage.IS)
    assert [week.decision_time for week in weeks] == list(stage_mondays(Stage.IS))


def test_evaluate_stream_runs_the_catchup_stage(generation) -> None:
    strategy = load_strategy(FIXTURES / "honest_rank.py")
    catchup = stage_mondays(Stage.CATCHUP, catchup_end=CATCHUP_END)
    stream = run_in_process(
        strategy, generation, catchup, limits=LIMITS, run_seed=POLICY.runtime.run_seed
    )
    results, summaries = evaluate_stream(
        stream, generation, stage=Stage.CATCHUP, catchup_end=CATCHUP_END
    )
    start, end = stage_bounds(Stage.CATCHUP, catchup_end=CATCHUP_END)
    for m, res in results.items():
        assert res.hourly_equity.index[0] == start + HOUR and res.hourly_equity.index[-1] == end
        assert summaries[m]["stage"] == "catchup" and summaries[m]["fold_sharpes"] == []
    with pytest.raises(ValueError, match="catchup_end"):
        evaluate_stream(stream, generation, stage=Stage.CATCHUP)


@pytest.mark.parametrize("stage", [Stage.WARMUP, Stage.PAPER])
def test_evaluate_stream_refuses_a_stage_it_does_not_score(honest_is, mount, stage) -> None:
    with pytest.raises(ValueError, match="stage"):
        evaluate_stream(honest_is, mount, stage=stage)


def test_a_cash_only_stream_still_runs(mount) -> None:
    cash = BookStream(
        tuple(WeekBook(t0, "invalid", None, "empty") for t0 in stage_mondays(Stage.IS))
    )
    results, summaries = evaluate_stream(cash, mount, stage=Stage.IS)
    for m, res in results.items():
        assert (res.hourly_equity == POLICY.costs.initial_equity).all()
        assert summaries[m]["invalid_weeks"] == len(cash.weeks)


def test_strict_json_turns_undefined_numbers_into_null() -> None:
    value = {
        "a": math.nan,
        "b": [math.inf, -math.inf, 1.5, np.float64(2.0), np.int64(3), np.bool_(True)],
        "c": (pd.Timestamp("2024-04-01", tz="UTC"), None, "x"),
    }
    assert strict_json(value) == {
        "a": None,
        "b": [None, None, 1.5, 2.0, 3, True],
        "c": ["2024-04-01T00:00:00+00:00", None, "x"],
    }
    with pytest.raises(TypeError):
        strict_json({"x": object()})
