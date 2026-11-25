"""The causal store: the only path from frozen data to a strategy (spec §4, §6; plan Task 12).

At a decision time ``t0`` the store serves only what was final and available before ``t0``:

- a 1h bar opened at ``h`` when ``h < t0`` (it closes, and becomes available, at ``h + 1h``);
- a funding event when ``funding_time < t0``;
- an open-interest bucket when ``available_time = h + 1h + lag < t0``, so the bucket
  ``[t0 - 1h, t0)`` is never served;
- the universe of week ``t0`` and the membership of weeks ``<= t0``;
- a notice when ``announced_at < t0``;

and only for symbols exposed at ``t0``: the universe, past members, noticed symbols and the two
benchmarks. A request at or after the store's horizon (a mount's cut, a generation's end) is a
``CausalityError``. The checks below compare the store against the canonical frames themselves,
across every Monday and a sweep of intra-week hours, and against stores built from data that
differs only in the future.
"""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v9_fixtures import (
    fixture_facts,
    fixture_frames,
    make_fixture_mount,
    make_fixture_store,
    write_canonical,
)

from crypto_trade.tournament.v9 import store as store_module
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.sdk import BAR_FIELDS, OI_FIELDS, Member
from crypto_trade.tournament.v9.snapshot import build_generation
from crypto_trade.tournament.v9.store import (
    CausalityError,
    CausalStore,
    GenerationError,
    LookbackError,
    StoreTransform,
)

SMALL = {"n_symbols": 10, "weeks": 8}
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
WEEK = pd.Timedelta(weeks=1)
LAG = pd.Timedelta(minutes=POLICY.lifecycle.oi_available_lag_minutes)
PRICES = ("open", "high", "low", "close")
# R-FIXED-LOOKBACK: the longest windows a request may ask for (the fixture spans far less)
MAX_HOURS = POLICY.runtime.max_lookback_hours
MAX_DAYS = POLICY.runtime.max_lookback_days
MAX_WEEKS = POLICY.runtime.max_lookback_weeks


@pytest.fixture(scope="module")
def gen(tmp_path_factory) -> Path:
    return make_fixture_store(tmp_path_factory.mktemp("store"), **SMALL)


@pytest.fixture(scope="module")
def store(gen) -> CausalStore:
    return CausalStore.open(gen)


@pytest.fixture(scope="module")
def frames() -> dict[str, pd.DataFrame]:
    return fixture_frames(**SMALL)


@pytest.fixture(scope="module")
def facts():
    return fixture_facts(**SMALL)


def _wide(frame: pd.DataFrame, time: str, field: str, index, columns) -> pd.DataFrame:
    """What a wide store answer must be: ``index`` x ``columns``, NaN where there is no row."""

    wide = frame.pivot(index=time, columns="symbol", values=field)
    wide = wide.reindex(index=index, columns=pd.Index(list(columns), name="symbol"))
    wide = wide.astype(np.float64)
    wide.index.name = time
    return wide


def _instants(store: CausalStore) -> list[pd.Timestamp]:
    """Every Monday plus every 7th hour of the grid (all hours of the day and week get visited)."""

    hours = store.hours
    return [*store.weeks, *hours[::7], hours[-1]]


def _first_week(frames, symbol) -> pd.Timestamp:
    members = frames["membership"]
    return members.loc[members["symbol"] == symbol, "week"].min()


# --------------------------------------------------------------------------------------------------
# bars


def test_bars_serve_exactly_the_bars_closed_before_t0(store, frames):
    grid = store.hours
    for t0 in _instants(store):
        exposed = sorted(store.exposed_symbols(t0))
        for field in BAR_FIELDS if t0 in store.weeks else ("close", "trades"):
            frame = store.bars(field, t0, 72, exposed)
            window = pd.date_range(end=t0 - HOUR, periods=72, freq="h")  # whatever the grid holds
            assert frame.index.equals(window) and (frame.index < t0).all()
            assert frame.index.name == "open_time" and list(frame.columns) == exposed
            expected = _wide(frames["bars_1h"], "open_time", field, window, exposed)
            pd.testing.assert_frame_equal(frame, expected, check_exact=True, check_freq=False)
            assert frame.index[-1] == t0 - HOUR  # the bar that closed at t0 is served
            assert frame.loc[frame.index < grid[0]].isna().all().all()  # before the data: NaN


def test_bars_window_has_the_requested_length_whatever_the_grid_holds(store, facts):
    """R-FIXED-LOOKBACK: the length of an answer is the request's, never the data's -- or it
    would count the hours since the data began."""

    frame = store.bars("close", facts.start + 5 * HOUR, 48, ["BTCUSDT"])
    assert len(frame) == 48 and frame.index[-1] == facts.start + 4 * HOUR
    assert frame.iloc[:43].isna().all().all() and frame.iloc[43:].notna().all().all()
    before = store.bars("close", facts.start, 48, ["BTCUSDT", "ETHUSDT"])
    assert len(before) == 48 and before.isna().all().all()
    assert list(before.columns) == ["BTCUSDT", "ETHUSDT"]
    early = store.bars("close", facts.start + 5 * HOUR, MAX_HOURS, ["BTCUSDT"])
    late = store.bars("close", facts.end - HOUR, MAX_HOURS, ["BTCUSDT"])
    assert len(early) == len(late) == MAX_HOURS  # the same length at the start and the end
    assert late.iloc[-(len(store.hours) - 1) :].notna().all().all()
    for too_far in (MAX_HOURS + 1, 10**9):
        with pytest.raises(LookbackError, match="lookback cap"):
            store.bars("close", facts.end - HOUR, too_far, ["BTCUSDT"])
        with pytest.raises(LookbackError, match="lookback cap"):
            store.open_interest("oi", facts.end - HOUR, too_far, ["BTCUSDT"])
    with pytest.raises(LookbackError, match="lookback cap"):
        store.funding(facts.end - HOUR, MAX_DAYS + 1, ["BTCUSDT"])
    with pytest.raises(LookbackError, match="lookback cap"):
        store.membership_history(store.weeks[-1], MAX_WEEKS + 1)
    assert len(store.funding(facts.end - HOUR, MAX_DAYS, ["BTCUSDT"]))  # the caps themselves
    assert len(store.membership_history(store.weeks[-1], MAX_WEEKS))


def test_bars_are_detached_copies(store, facts):
    t0 = facts.start + 3 * WEEK
    frame = store.bars("close", t0, 100, ["BTCUSDT", "ETHUSDT"])
    values = frame.to_numpy()
    raw = store.raw_array("bars/close")
    assert not np.shares_memory(values, raw)
    base = values
    while base is not None:
        assert not isinstance(base, np.memmap)
        base = base.base
    frame.iloc[:, :] = -1.0
    assert (store.bars("close", t0, 100, ["BTCUSDT", "ETHUSDT"]).to_numpy() > 0).all()


def test_benchmark_is_a_bar_series_named_by_its_role(store, facts):
    t0 = facts.start + 2 * WEEK
    series = store.benchmark("BTC", "close", t0, 24)
    assert series.name == "BTC" and series.index.name == "open_time"
    pd.testing.assert_series_equal(
        series, store.bars("close", t0, 24, ["BTCUSDT"])["BTCUSDT"].rename("BTC")
    )
    assert store.benchmark("ETH", "volume", t0, 3).index[-1] == t0 - HOUR
    with pytest.raises(ValueError, match="role"):
        store.benchmark("SOL", "close", t0, 24)


# --------------------------------------------------------------------------------------------------
# open interest, funding, membership, notices


def test_open_interest_waits_for_its_available_time(store, frames):
    grid = store.hours
    oi = frames["open_interest_1h"]
    for t0 in _instants(store):
        exposed = sorted(store.exposed_symbols(t0))
        for field in OI_FIELDS:
            frame = store.open_interest(field, t0, 72, exposed)
            window = pd.date_range(end=t0 - 2 * HOUR, periods=72, freq="h")  # the lag is < 1h
            assert frame.index.equals(window) and frame.index.name == "hour"
            assert (frame.index + HOUR + LAG < t0).all()
            assert t0 - HOUR not in frame.index  # the last hour's bucket is not yet available
            assert frame.loc[frame.index < grid[0]].isna().all().all()  # before the data: NaN
            expected = _wide(oi, "hour", field, window, exposed)
            pd.testing.assert_frame_equal(frame, expected, check_exact=True, check_freq=False)
    # Cross-check against the canonical available_time column itself, not the formula.
    for t0 in store.weeks[1:]:
        exposed = sorted(store.exposed_symbols(t0))
        stacked = store.open_interest("oi", t0, MAX_HOURS, exposed).stack()
        served = stacked[stacked.notna()].index
        rows = oi.set_index(["hour", "symbol"]).loc[list(served), "available_time"]
        assert len(rows) and (rows < t0).all()  # nothing served is unavailable at t0 ...
        visible = oi[(oi["available_time"] < t0) & oi["symbol"].isin(exposed) & oi["oi"].notna()]
        assert len(visible) == len(rows)  # ... and nothing available at t0 is withheld


def test_funding_is_strictly_before_t0_in_time_then_request_order(store, frames):
    funding = frames["funding"]
    btc = funding[(funding["symbol"] == "BTCUSDT") & (funding["funding_time"] > funding["hour"])]
    event = btc.iloc[3]  # an event at hh:00:00.001 or .005
    hour = event["hour"]
    request = ["ETHUSDT", "BTCUSDT"]  # not name order
    at = store.funding(hour, 2, request)
    assert event["funding_time"] not in set(at["funding_time"])  # 08:00:00.005 >= t0 08:00
    after = store.funding(hour + HOUR, 2, request)
    assert event["funding_time"] in set(after["funding_time"])

    for t0 in [*store.weeks, hour + HOUR]:
        frame = store.funding(t0, 3, request)
        assert list(frame.columns) == [
            "funding_time",
            "symbol",
            "rate",
            "mark_price",
            "interval_hours",
        ]
        expected = funding[
            funding["symbol"].isin(request)
            & (funding["funding_time"] >= t0 - 3 * DAY)
            & (funding["funding_time"] < t0)
        ].copy()
        expected["position"] = expected["symbol"].map({s: i for i, s in enumerate(request)})
        expected = expected.sort_values(["funding_time", "position"], kind="mergesort")
        expected = expected[list(frame.columns)].reset_index(drop=True)
        pd.testing.assert_frame_equal(frame, expected, check_exact=True)


def test_membership_is_this_week_and_history_is_up_to_this_week(store, frames, facts):
    members = frames["membership"]
    for t0 in store.weeks:
        week = members[members["week"] == t0]
        expected = tuple(
            Member(row.symbol, int(row.rank), float(row.median_quote_volume))
            for row in week.itertuples()
        )
        assert store.membership(t0) == expected
        history = store.membership_history(t0, 3)
        rows = members[(members["week"] <= t0) & (members["week"] > t0 - 3 * WEEK)]
        pd.testing.assert_frame_equal(history, rows.reset_index(drop=True), check_exact=True)
        assert (history["week"] <= t0).all()
    assert store.membership(facts.start) == ()  # the first Monday has no history, so no members
    with pytest.raises(ValueError, match="week"):
        store.membership(facts.start + WEEK + HOUR)
    with pytest.raises(ValueError, match="week"):
        store.membership_history(facts.start + 2 * DAY, 2)


def test_notices_are_strictly_before_t0(store, facts):
    hour = facts.announced_at.floor("h")
    assert store.notices(hour).empty
    frame = store.notices(hour + HOUR)  # announced 10:26:13 < 11:00
    assert list(frame.columns) == ["notice_id", "symbol", "kind", "announced_at", "settlement_at"]
    assert frame.to_dict("records") == [
        {
            "notice_id": facts.notice_id,
            "symbol": facts.delisted,
            "kind": "delisting",
            "announced_at": facts.announced_at,
            "settlement_at": facts.settlement_at,
        }
    ]
    assert str(frame["announced_at"].dtype) == "datetime64[us, UTC]"


# --------------------------------------------------------------------------------------------------
# exposure and the horizon


def test_a_symbol_is_served_only_once_it_is_exposed(store, frames, facts):
    late = max(facts.listings, key=facts.listings.get)  # listed mid-week 4, first member week 6
    first = _first_week(frames, late)
    before = first - WEEK
    assert facts.listings[late] < before  # it has bars before it is exposed
    assert late not in store.exposed_symbols(before)
    for request in (
        lambda: store.bars("close", before, 24, [late]),
        lambda: store.open_interest("oi", before, 24, ["BTCUSDT", late]),
        lambda: store.funding(before, 7, [late]),
    ):
        with pytest.raises(CausalityError) as error:
            request()
        message = str(error.value)
        for leak in (str(first.date()), str(facts.listings[late].date())):
            assert leak not in message  # the refusal must not say when it will be exposed
    assert late in store.exposed_symbols(first)
    assert store.bars("close", first, 24, [late]).notna().all().all()
    assert late in store.exposed_symbols(first + 3 * DAY)

    assert store.exposed_symbols(facts.start) == frozenset({"BTCUSDT", "ETHUSDT"})
    assert facts.terminated in store.exposed_symbols(facts.end - HOUR)  # past members stay
    with pytest.raises(CausalityError):
        store.bars("close", facts.start + 3 * WEEK, 24, ["GHOSTUSDT"])


def test_a_noticed_symbol_is_exposed_from_its_announcement(tmp_path, facts):
    frames = fixture_frames(**SMALL)
    notice = frames["notices"].iloc[[0]].copy()
    notice["notice_id"] = pd.array(["adj-NEWCOINUSDT-202101201000"], dtype="str")
    notice["symbol"] = pd.array(["NEWCOINUSDT"], dtype="str")
    notice["announced_at"] = pd.DatetimeIndex([facts.start + 16 * DAY + 10 * HOUR]).as_unit("us")
    frames["notices"] = (
        pd.concat([frames["notices"], notice], ignore_index=True)
        .sort_values(["notice_id", "symbol"])
        .reset_index(drop=True)
    )
    canonical = write_canonical(tmp_path / "canonical", frames)
    gen_id = build_generation(canonical, tmp_path / "gen", end=facts.end, start=facts.start)
    store = CausalStore.open(tmp_path / "gen" / gen_id)
    announced = facts.start + 16 * DAY + 10 * HOUR
    assert "NEWCOINUSDT" in store.names and "NEWCOINUSDT" not in store.symbols
    assert "NEWCOINUSDT" not in store.exposed_symbols(announced)
    assert "NEWCOINUSDT" in store.exposed_symbols(announced + HOUR)
    assert "NEWCOINUSDT" not in set(store.notices(announced)["symbol"])  # announced == t0
    assert "NEWCOINUSDT" in set(store.notices(announced + HOUR)["symbol"])
    frame = store.bars("close", announced + HOUR, 5, ["NEWCOINUSDT"])
    assert len(frame) == 5 and frame["NEWCOINUSDT"].isna().all()  # exposed, but no bars held


def test_requests_at_or_after_the_generation_end_are_refused(store, facts):
    for t0 in (facts.end, facts.end + HOUR):
        with pytest.raises(CausalityError):
            store.bars("close", t0, 24, ["BTCUSDT"])
        with pytest.raises(CausalityError):
            store.notices(t0)
        with pytest.raises(CausalityError):
            store.exposed_symbols(t0)
    assert store.bars("close", facts.end - HOUR, 1, ["BTCUSDT"]).index[-1] == facts.end - 2 * HOUR


def test_arguments_are_checked(store, facts):
    t0 = facts.start + 2 * WEEK
    with pytest.raises(ValueError, match="naive"):
        store.bars("close", t0.tz_localize(None), 24, ["BTCUSDT"])
    with pytest.raises(TypeError):
        store.bars("close", "2021-01-18", 24, ["BTCUSDT"])
    with pytest.raises(ValueError, match="whole hour"):
        store.bars("close", t0 + pd.Timedelta(minutes=1), 24, ["BTCUSDT"])
    with pytest.raises(ValueError, match="field"):
        store.bars("vwap", t0, 24, ["BTCUSDT"])
    with pytest.raises(ValueError, match="field"):
        store.open_interest("close", t0, 24, ["BTCUSDT"])
    for bad in (0, -3):
        with pytest.raises(ValueError, match="hours"):
            store.bars("close", t0, bad, ["BTCUSDT"])
    for bad in (1.5, True, "24"):
        with pytest.raises(TypeError, match="hours"):
            store.bars("close", t0, bad, ["BTCUSDT"])
    with pytest.raises(ValueError, match="days"):
        store.funding(t0, 0, ["BTCUSDT"])
    with pytest.raises(ValueError, match="weeks"):
        store.membership_history(t0, 0)
    with pytest.raises(TypeError, match="sequence"):
        store.bars("close", t0, 24, "BTCUSDT")
    with pytest.raises(ValueError, match="twice"):
        store.bars("close", t0, 24, ["BTCUSDT", "BTCUSDT"])
    in_other_zone = t0.tz_convert("America/New_York")
    pd.testing.assert_frame_equal(
        store.bars("close", in_other_zone, 24, ["BTCUSDT"]),
        store.bars("close", t0, 24, ["BTCUSDT"]),
    )


# --------------------------------------------------------------------------------------------------
# the future cannot change the past


def _every_answer(store: CausalStore, t0: pd.Timestamp) -> list[object]:
    exposed = sorted(store.exposed_symbols(t0))
    answers: list[object] = [store.exposed_symbols(t0), store.notices(t0)]
    answers += [store.bars(field, t0, MAX_HOURS, exposed) for field in BAR_FIELDS]
    answers += [store.open_interest(field, t0, MAX_HOURS, exposed) for field in OI_FIELDS]
    answers.append(store.funding(t0, MAX_DAYS, exposed))
    if t0 in store.weeks:
        answers += [store.membership(t0), store.membership_history(t0, MAX_WEEKS)]
    return answers


def _assert_same(left: list[object], right: list[object]) -> None:
    assert len(left) == len(right)
    for a, b in zip(left, right, strict=True):
        if isinstance(a, pd.DataFrame):
            pd.testing.assert_frame_equal(a, b, check_exact=True)
        else:
            assert a == b


def _corrupt_after(frames: dict[str, pd.DataFrame], cut: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """Every row not yet visible at ``cut`` multiplied by noise (and the universe after it
    shuffled), the way a careless store would leak it."""

    rng = np.random.default_rng(5)
    out = {name: frame.copy() for name, frame in frames.items()}
    bars = out["bars_1h"]
    late = bars["open_time"] >= cut
    factor = rng.uniform(0.2, 5.0, late.sum())  # one per bar: a traded bar must stay a real bar
    for field in BAR_FIELDS:
        if field == "trades":
            bars.loc[late, field] = bars.loc[late, field] * 3
        else:
            bars.loc[late, field] = bars.loc[late, field] * factor
    oi = out["open_interest_1h"]
    late = oi["available_time"] >= cut
    for field in OI_FIELDS:
        oi.loc[late, field] = oi.loc[late, field] * rng.uniform(0.2, 5.0, late.sum())
    funding = out["funding"]
    late = funding["funding_time"] >= cut
    funding.loc[late, "rate"] = rng.normal(0.0, 0.01, late.sum())
    members = out["membership"]
    late = members["week"] > cut
    members.loc[late, "median_quote_volume"] = members.loc[late, "median_quote_volume"] * 7.0
    notices = out["notices"]
    notices.loc[notices["announced_at"] >= cut, "kind"] = "corrupted"
    return out


@pytest.mark.parametrize("weeks_in", [3, 4])
def test_rows_not_yet_visible_cannot_change_any_answer(tmp_path, store, facts, weeks_in):
    cut = facts.start + weeks_in * WEEK
    frames = _corrupt_after(fixture_frames(**SMALL), cut)
    canonical = write_canonical(tmp_path / "canonical", frames)
    gen_id = build_generation(canonical, tmp_path / "gen", end=facts.end, start=facts.start)
    corrupted = CausalStore.open(tmp_path / "gen" / gen_id)
    for t0 in [*store.weeks[store.weeks <= cut], *(cut - k * HOUR for k in (0, 1, 2, 9, 30))]:
        _assert_same(_every_answer(corrupted, t0), _every_answer(store, t0))
    later = cut + WEEK
    assert not corrupted.bars("close", later, 24, ["BTCUSDT"]).equals(
        store.bars("close", later, 24, ["BTCUSDT"])
    )


def test_a_longer_generation_answers_the_past_identically(tmp_path, store, facts):
    end = facts.start + 5 * WEEK
    canonical = write_canonical(tmp_path / "canonical", fixture_frames(**SMALL))
    short = CausalStore.open(
        tmp_path / "gen" / build_generation(canonical, tmp_path / "gen", end=end, start=facts.start)
    )
    for t0 in [*short.weeks, *(end - k * HOUR for k in (1, 2, 5, 26))]:
        _assert_same(_every_answer(short, t0), _every_answer(store, t0))


# --------------------------------------------------------------------------------------------------
# transforms


def _pseudonyms(store: CausalStore) -> dict[str, str]:
    names = sorted(store.names)
    return {name: f"P{(7 * i + 3) % len(names):03d}USDT" for i, name in enumerate(names)}


def test_rename_is_consistent_across_every_answer(store, facts):
    mapping = _pseudonyms(store)
    renamed = store.with_transform(StoreTransform(rename=mapping))
    assert renamed.symbols == tuple(mapping[s] for s in store.symbols)
    assert renamed.names == frozenset(mapping.values())
    assert dict(renamed.benchmarks) == {"BTC": mapping["BTCUSDT"], "ETH": mapping["ETHUSDT"]}
    for t0 in store.weeks[1:]:
        assert renamed.exposed_symbols(t0) == {mapping[s] for s in store.exposed_symbols(t0)}
        universe = store.membership(t0)
        assert renamed.membership(t0) == tuple(
            dataclasses.replace(member, symbol=mapping[member.symbol]) for member in universe
        )
        symbols = [member.symbol for member in universe]
        aliases = [mapping[s] for s in symbols]
        for field in BAR_FIELDS:
            base = store.bars(field, t0, 200, symbols)
            mine = renamed.bars(field, t0, 200, aliases)
            assert list(mine.columns) == aliases
            np.testing.assert_array_equal(mine.to_numpy(), base.to_numpy())
        oi = renamed.open_interest("oi_value", t0, 50, aliases)
        np.testing.assert_array_equal(
            oi.to_numpy(), store.open_interest("oi_value", t0, 50, symbols).to_numpy()
        )
        funding = renamed.funding(t0, 3, aliases)
        base = store.funding(t0, 3, symbols)
        assert list(funding["symbol"]) == [mapping[s] for s in base["symbol"]]
        pd.testing.assert_frame_equal(funding.drop(columns="symbol"), base.drop(columns="symbol"))
        history = renamed.membership_history(t0, 2)
        assert list(history["symbol"]) == [
            mapping[s] for s in store.membership_history(t0, 2)["symbol"]
        ]
        notices = renamed.notices(t0)
        assert list(notices["symbol"]) == [mapping[s] for s in store.notices(t0)["symbol"]]
        assert list(notices["notice_id"]) == list(store.notices(t0)["notice_id"])  # a CMS code
        pd.testing.assert_series_equal(
            renamed.benchmark("BTC", "close", t0, 10), store.benchmark("BTC", "close", t0, 10)
        )
    t0 = store.weeks[-1]
    with pytest.raises(CausalityError):
        renamed.bars("close", t0, 24, ["BTCUSDT"])  # the real name is gone
    with pytest.raises(ValueError, match="every"):
        store.with_transform(StoreTransform(rename={"BTCUSDT": "P001USDT"}))
    with pytest.raises(ValueError, match="unique"):
        store.with_transform(StoreTransform(rename=dict.fromkeys(store.names, "PUSDT")))


def test_shift_moves_every_timestamp_and_the_horizon(store, facts):
    shift = 7 * DAY
    shifted = store.with_transform(StoreTransform(shift=shift))
    assert shifted.hours.equals(store.hours + shift)
    assert shifted.weeks.equals(store.weeks + shift)
    assert shifted.end == store.end + shift and shifted.start == store.start + shift
    for t0 in [*store.weeks[1:], facts.announced_at.ceil("h")]:
        exposed = sorted(store.exposed_symbols(t0))
        assert shifted.exposed_symbols(t0 + shift) == store.exposed_symbols(t0)
        for field in ("close", "quote_volume"):
            mine = shifted.bars(field, t0 + shift, 100, exposed)
            base = store.bars(field, t0, 100, exposed)
            assert mine.index.equals(base.index + shift)
            np.testing.assert_array_equal(mine.to_numpy(), base.to_numpy())
        oi = shifted.open_interest("oi", t0 + shift, 30, exposed)
        assert oi.index.equals(store.open_interest("oi", t0, 30, exposed).index + shift)
        funding = shifted.funding(t0 + shift, 2, exposed)
        base = store.funding(t0, 2, exposed)
        assert (funding["funding_time"] == base["funding_time"] + shift).all()
        notices = shifted.notices(t0 + shift)
        base = store.notices(t0)
        assert (notices["announced_at"] == base["announced_at"] + shift).all()
        assert (notices["settlement_at"] == base["settlement_at"] + shift).all()
        if t0 in store.weeks:
            assert shifted.membership(t0 + shift) == store.membership(t0)
            history = shifted.membership_history(t0 + shift, 2)
            assert (history["week"] == store.membership_history(t0, 2)["week"] + shift).all()
    with pytest.raises(CausalityError):
        shifted.bars("close", store.end + shift, 1, ["BTCUSDT"])
    assert not shifted.bars("close", store.end + shift - HOUR, 1, ["BTCUSDT"]).empty
    with pytest.raises(ValueError, match="whole hour"):
        StoreTransform(shift=pd.Timedelta(minutes=90))


def test_adjudicated_notice_ids_follow_the_rename_and_the_shift(tmp_path, facts):
    """Valid Unicode and numeric names must disappear from adjudicated IDs when renamed.

    Keeping a real name would undo pseudonymisation (originally limited to ASCII tickers).
    """

    frames = fixture_frames(**SMALL)
    stamp = facts.start + 9 * DAY + 13 * HOUR + 47 * pd.Timedelta(minutes=1)
    tickers = (facts.by_volume[3], "ＢＴＣUSDT", "币安人生USDT", "1000SHIBUSDT")
    rows = []
    for symbol in tickers:
        notice = frames["notices"].iloc[[0]].copy()
        notice["notice_id"] = pd.array([f"adj-{symbol}-{stamp:%Y%m%d%H%M}"], dtype="str")
        notice["symbol"] = pd.array([symbol], dtype="str")
        notice["announced_at"] = pd.DatetimeIndex([stamp]).as_unit("us")
        notice["settlement_at"] = pd.DatetimeIndex([pd.NaT]).as_unit("us").tz_localize("UTC")
        rows.append(notice)
    frames["notices"] = (
        pd.concat([frames["notices"], *rows], ignore_index=True)
        .sort_values(["notice_id", "symbol"])
        .reset_index(drop=True)
    )
    canonical = write_canonical(tmp_path / "canonical", frames)
    gen_id = build_generation(canonical, tmp_path / "gen", end=facts.end, start=facts.start)
    base = CausalStore.open(tmp_path / "gen" / gen_id)
    mapping = _pseudonyms(base)
    shift = 364 * DAY + 5 * HOUR
    moved = base.with_transform(StoreTransform(rename=mapping, shift=shift))
    t0 = facts.end - HOUR
    ids = list(moved.notices(t0 + shift)["notice_id"])
    later = stamp + shift
    for symbol in tickers:
        assert f"adj-{mapping[symbol]}-{later:%Y%m%d%H%M}" in ids, symbol
        assert not any(symbol in notice_id for notice_id in ids), symbol  # no real name left
    assert facts.notice_id in ids  # a CMS code carries no name and no date


def test_one_rename_serves_a_generation_and_its_mounts(gen, store):
    """A mapping may name more symbols than a store holds (extra keys are ignored), so the
    generation's mapping renames its mounts too; every name a store holds must be mapped."""

    mapping = _pseudonyms(store)
    mount = CausalStore.open(make_fixture_mount(gen, store.weeks[5]))
    assert mount.names < store.names  # a symbol listed later is not in the mount
    renamed_mount = mount.with_transform(StoreTransform(rename=mapping))
    renamed_full = store.with_transform(StoreTransform(rename=mapping))
    assert renamed_mount.names == {mapping[name] for name in mount.names}
    for t0 in mount.weeks[1:]:
        _assert_same(_every_answer(renamed_mount, t0), _every_answer(renamed_full, t0))
    extra = store.with_transform(StoreTransform(rename={**mapping, "NOTHEREUSDT": "P999USDT"}))
    assert "P999USDT" not in extra.names and extra.names == renamed_full.names
    with pytest.raises(CausalityError):
        extra.bars("close", store.weeks[5], 5, ["P999USDT"])  # an ignored key serves nothing
    missing = dict(mapping)
    missing.pop("BTCUSDT")
    with pytest.raises(ValueError, match="missing.*BTCUSDT"):
        store.with_transform(StoreTransform(rename=missing))


def test_scale_multiplies_prices_and_base_volumes_only(store):
    scaled = store.with_transform(StoreTransform(price_scale=10.0, volume_scale=0.1))
    t0 = store.weeks[3]
    symbols = sorted(store.exposed_symbols(t0))
    for field in BAR_FIELDS:
        mine = scaled.bars(field, t0, 100, symbols).to_numpy()
        base = store.bars(field, t0, 100, symbols).to_numpy()
        factor = {"volume": 0.1, "taker_buy_volume": 0.1}.get(field, 10.0 if field in PRICES else 1)
        np.testing.assert_array_equal(mine, base * factor if factor != 1 else base)
    np.testing.assert_array_equal(
        scaled.open_interest("oi", t0, 50, symbols).to_numpy(),
        store.open_interest("oi", t0, 50, symbols).to_numpy() * 0.1,
    )
    np.testing.assert_array_equal(
        scaled.open_interest("oi_value", t0, 50, symbols).to_numpy(),
        store.open_interest("oi_value", t0, 50, symbols).to_numpy(),
    )
    mine, base = scaled.funding(t0, 3, symbols), store.funding(t0, 3, symbols)
    np.testing.assert_array_equal(mine["mark_price"], base["mark_price"] * 10.0)
    np.testing.assert_array_equal(mine["rate"], base["rate"])
    with pytest.raises(ValueError, match="scale"):
        StoreTransform(price_scale=0.0)


def test_corruption_spares_everything_visible_at_its_cut(store):
    cut = store.weeks[4]
    transform = StoreTransform(corrupt_after=cut, corrupt_seed=11)
    corrupted = store.with_transform(transform)
    for t0 in [*store.weeks[store.weeks <= cut], cut - HOUR, cut - 7 * HOUR]:
        _assert_same(_every_answer(corrupted, t0), _every_answer(store, t0))
    later = store.weeks[6]
    symbols = sorted(store.exposed_symbols(later))
    mine = corrupted.bars("close", later, 24 * 21, symbols)
    base = store.bars("close", later, 24 * 21, symbols)
    early, late = mine.index < cut, mine.index >= cut
    np.testing.assert_array_equal(mine[early].to_numpy(), base[early].to_numpy())
    finite = np.isfinite(base[late].to_numpy())
    assert (mine[late].to_numpy() != base[late].to_numpy())[finite].all()
    ratio = mine[late].to_numpy() / base[late].to_numpy()
    assert np.nanmin(ratio) >= 0.2 and np.nanmax(ratio) <= 5.0
    oi_mine = corrupted.open_interest("oi", later, 24 * 21, symbols)
    oi_base = store.open_interest("oi", later, 24 * 21, symbols)
    hidden = oi_mine.index + HOUR + LAG >= cut
    np.testing.assert_array_equal(oi_mine[~hidden].to_numpy(), oi_base[~hidden].to_numpy())
    assert (oi_mine[hidden].to_numpy() != oi_base[hidden].to_numpy())[
        np.isfinite(oi_base[hidden].to_numpy())
    ].all()
    funding = corrupted.funding(later, 21, symbols)
    base_funding = store.funding(later, 21, symbols)
    hidden = funding["funding_time"] >= cut
    assert (funding.loc[~hidden, "rate"] == base_funding.loc[~hidden, "rate"]).all()
    assert (funding.loc[hidden, "rate"] != base_funding.loc[hidden, "rate"]).all()
    assert corrupted.membership(later) != store.membership(later)
    assert {m.symbol for m in corrupted.membership(later)} == {
        m.symbol for m in store.membership(later)
    }
    # The noise is a fixed function of the cell: any window, any store with the same seed.
    again = store.with_transform(transform).bars("close", later, 24, symbols)
    pd.testing.assert_frame_equal(again, mine.iloc[-24:], check_freq=False)
    with pytest.raises(ValueError, match="seed"):
        StoreTransform(corrupt_after=cut)


def test_perturbation_is_tiny_deterministic_and_keeps_bars_whole(store):
    transform = StoreTransform(perturb_sigma=1e-6, perturb_seed=3)
    perturbed = store.with_transform(transform)
    t0 = store.weeks[5]
    symbols = sorted(store.exposed_symbols(t0))
    prices = {f: perturbed.bars(f, t0, 500, symbols).to_numpy() for f in PRICES}
    base = {f: store.bars(f, t0, 500, symbols).to_numpy() for f in PRICES}
    ratio = prices["close"] / base["close"]
    finite = np.isfinite(ratio)
    assert (ratio[finite] != 1.0).mean() > 0.99 and np.abs(ratio[finite] - 1.0).max() < 1e-4
    for field in ("open", "high", "low"):  # one factor per bar: the OHLC shape survives
        np.testing.assert_allclose(prices[field] / base[field], ratio, rtol=0, atol=1e-15)
    np.testing.assert_array_equal(
        perturbed.bars("volume", t0, 500, symbols).to_numpy(),
        store.bars("volume", t0, 500, symbols).to_numpy(),
    )
    again = store.with_transform(transform).bars("close", t0, 500, symbols).to_numpy()
    np.testing.assert_array_equal(again, prices["close"])
    with pytest.raises(ValueError, match="seed"):
        StoreTransform(perturb_sigma=1e-6)


def test_a_mount_and_its_generation_transform_alike(gen, store):
    """Noise follows the hour and the symbol, not a column number: the kit's mount and the
    organizer's generation see the same corrupted, perturbed data."""

    cut = store.weeks[6]
    mount = CausalStore.open(make_fixture_mount(gen, cut))
    assert mount.symbols != store.symbols  # different columns, same cells
    transform = StoreTransform(
        corrupt_after=store.weeks[3], corrupt_seed=4, perturb_sigma=1e-6, perturb_seed=9
    )
    for t0 in (store.weeks[4], store.weeks[5], cut - HOUR):
        _assert_same(
            _every_answer(mount.with_transform(transform), t0),
            _every_answer(store.with_transform(transform), t0),
        )


def test_transforms_leave_the_files_untouched(gen, store):
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in gen.rglob("*") if p.is_file()}
    t0 = store.weeks[5]
    for transform in (
        StoreTransform(rename=_pseudonyms(store)),
        StoreTransform(shift=7 * DAY, price_scale=3.0, volume_scale=0.5),
        StoreTransform(
            corrupt_after=store.weeks[2], corrupt_seed=1, perturb_sigma=1e-3, perturb_seed=2
        ),
    ):
        other = store.with_transform(transform)
        moved = t0 + (transform.shift or pd.Timedelta(0))
        exposed = sorted(other.exposed_symbols(moved))
        other.bars("close", moved, 1000, exposed)
        other.funding(moved, 30, exposed)
        other.membership_history(moved, 10)
        with pytest.raises(RuntimeError, match="transform"):
            other.raw_array("bars/close")
        with pytest.raises(RuntimeError, match="transform"):
            other.raw_table("funding")
        with pytest.raises(ValueError, match="transform"):
            other.with_transform(StoreTransform())
    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in gen.rglob("*") if p.is_file()}
    assert before == after


# --------------------------------------------------------------------------------------------------
# the store itself


def test_store_attributes(store, gen, facts):
    assert store.id == gen.name and store.kind == "generation" and store.root == gen
    assert store.cut is None and store.end == facts.end and store.start == facts.start
    assert store.symbols == facts.symbols
    assert store.names == frozenset(facts.symbols)
    assert store.hours[0] == facts.start and store.hours[-1] == facts.end - HOUR
    assert str(store.hours.dtype) == "datetime64[us, UTC]"
    assert store.weeks.equals(pd.date_range(facts.start, facts.end - HOUR, freq="W-MON", unit="us"))
    assert dict(store.benchmarks) == {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
    assert store.transform is None
    assert store.manifest["kind"] == "generation"
    with pytest.raises(TypeError):
        store.manifest["kind"] = "mount"


def test_raw_accessors_serve_the_frozen_arrays_and_tables(store, frames):
    shape = (len(store.hours), len(store.symbols))
    for name in [*(f"bars/{f}" for f in BAR_FIELDS), "traded", *(f"oi/{f}" for f in OI_FIELDS)]:
        array = store.raw_array(name)
        assert array.shape == shape and not array.flags.writeable
    assert store.raw_array("traded").dtype == np.bool_
    with pytest.raises(KeyError):
        store.raw_array("bars/vwap")
    for name in (
        "funding",
        "membership",
        "notices",
        "contracts",
        "klines_1m_events",
        "exits",
        "terminations",
    ):
        table = store.raw_table(name)
        pd.testing.assert_frame_equal(table, frames[name], check_exact=True)
    first = store.raw_table("funding")
    first.loc[0, "rate"] = 99.0
    assert store.raw_table("funding").loc[0, "rate"] != 99.0
    with pytest.raises(KeyError):
        store.raw_table("bars_1h")


def test_open_refuses_a_policy_with_another_oi_lag(gen, monkeypatch):
    lifecycle = dataclasses.replace(POLICY.lifecycle, oi_available_lag_minutes=20)
    monkeypatch.setattr(store_module, "POLICY", dataclasses.replace(POLICY, lifecycle=lifecycle))
    with pytest.raises(GenerationError, match="lag"):
        CausalStore.open(gen, verify=False)
