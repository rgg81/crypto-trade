"""Task 8: the point-in-time weekly universe.

The first half ports V6's seasoned-membership tests (``tests/tournament/test_v6_universe.py``
@ 0490bfd7) to V8's interface. One V6 behaviour is gone on purpose: V6 exempted from persistence
the first weeks of whatever grid it was passed, and V8 arms every week's window instead (the V5
lesson), so the V6 exemption test became ``test_nothing_is_exempt_from_persistence``.

The second half covers what V8 adds: exclusions after persistence and before the top 40, pending
delistings, the lives of relisted tickers under either naming scheme (rulings R-RELISTED-LIVES,
R-LIFE-NAMES), the full-versus-incremental check, the V6 diff and the build script's ``universe``
subcommand.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import datasets, universe
from crypto_trade.tournament.v9.bars import aggregate_8h
from crypto_trade.tournament.v9.datasets import STRING, TIMESTAMP
from crypto_trade.tournament.v9.lifecycle import (
    Notice,
    canonical_notices,
    life_ticker,
    notices_from_frame,
)
from crypto_trade.tournament.v9.policy import POLICY, UniverseRule

BARS_PER_DAY = 3
FIRST_MONDAY = pd.Timestamp("2021-01-04", tz="UTC").as_unit("us")
ONBOARD = pd.Timestamp("2019-01-01", tz="UTC").as_unit("us")
DAY = pd.Timedelta(days=1)
WEEK = pd.Timedelta(weeks=1)

# Small parameters keep the fixtures readable; every rule under test is the production rule.
SMALL = UniverseRule(
    size=3,
    trailing_days=10,
    minimum_history_days=10,
    persistence_rank=5,
    persistence_window_weeks=3,
    persistence_minimum_weeks=2,
    minimum_completeness=1.0,
)

Volume = float | Callable[[pd.Timestamp], float]


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC").as_unit("us")


def no_exclusions(t: pd.Timestamp) -> frozenset[str]:
    return frozenset()


def excluding(spans: Mapping[str, Sequence[pd.Timestamp]]) -> universe.Exclusions:
    """Exclusions naming each symbol at the listed Mondays."""

    def exclusions(t: pd.Timestamp) -> frozenset[str]:
        return frozenset(symbol for symbol, weeks in spans.items() if t in set(weeks))

    return exclusions


def _bars(
    listings: Mapping[str, tuple[pd.Timestamp, Volume]],
    *,
    through: pd.Timestamp,
    skip_days: Mapping[str, Sequence[pd.Timestamp]] | None = None,
    ends: Mapping[str, pd.Timestamp] | None = None,
) -> pd.DataFrame:
    """Continuous 8h bars per symbol from its listing date through ``through`` (or its own end)
    inclusive.

    Daily volume may be a constant or a function of the day, which lets a test give a
    long-listed contract a late volume spike — the only way to make pool entry late while
    leaving maturity and completeness trivially satisfied.
    """

    skipped = {symbol: set(days) for symbol, days in (skip_days or {}).items()}
    rows: list[dict[str, object]] = []
    for symbol, (listed, volume) in listings.items():
        last = (ends or {}).get(symbol, through)
        for day in pd.date_range(listed, last, freq="D"):
            if day in skipped.get(symbol, ()):
                continue
            daily = volume(day) if callable(volume) else volume
            for slot in range(BARS_PER_DAY):
                rows.append(
                    {
                        "open_time": day + pd.Timedelta(hours=8 * slot),
                        "symbol": symbol,
                        "quote_volume": daily / BARS_PER_DAY,
                    }
                )
    frame = pd.DataFrame(rows, columns=["open_time", "symbol", "quote_volume"])
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True).astype(TIMESTAMP)
    frame["symbol"] = frame["symbol"].astype(STRING)
    frame["quote_volume"] = frame["quote_volume"].astype(np.float64)
    return frame


def _contracts(
    symbols: Iterable[str],
    *,
    ineligible: Iterable[str] = (),
    onboard: Mapping[str, pd.Timestamp] | None = None,
) -> pd.DataFrame:
    """A canonical ``contracts`` table: each symbol onboarded long ago and eligible, unless
    told otherwise."""

    rejected = set(ineligible)
    rows = [
        {
            "symbol": symbol,
            "base": symbol,
            "onboard_time": (onboard or {}).get(symbol, ONBOARD),
            "first_bar": (onboard or {}).get(symbol, ONBOARD),
            "last_real_bar": pd.NaT,
            "eligible": symbol not in rejected,
            "reasons": "stablecoin-base" if symbol in rejected else "",
            "archive_only": False,
        }
        for symbol in sorted(set(symbols))
    ]
    frame = pd.DataFrame(
        rows, columns=[column for column, _ in datasets.SPECS["contracts"].columns]
    )
    for column in ("onboard_time", "first_bar", "last_real_bar"):
        frame[column] = pd.to_datetime(frame[column], utc=True).astype(TIMESTAMP)
    for column in ("symbol", "base", "reasons"):
        frame[column] = frame[column].astype(STRING)
    for column in ("eligible", "archive_only"):
        frame[column] = frame[column].astype(bool)
    return datasets.validate_frame("contracts", frame)


def _weeks(count: int, start: pd.Timestamp = FIRST_MONDAY) -> pd.DatetimeIndex:
    return pd.date_range(start, periods=count, freq="7D", unit="us")


def _members(membership: pd.DataFrame, week: pd.Timestamp) -> list[str]:
    rows = membership[membership["week"] == week]
    return list(rows.sort_values("rank")["symbol"])


def _run(
    listings: Mapping[str, tuple[pd.Timestamp, Volume]],
    weeks: pd.DatetimeIndex,
    *,
    rule: UniverseRule = SMALL,
    exclusions: universe.Exclusions = no_exclusions,
    skip_days: Mapping[str, Sequence[pd.Timestamp]] | None = None,
    ends: Mapping[str, pd.Timestamp] | None = None,
) -> pd.DataFrame:
    through = weeks[-1] - DAY
    bars = _bars(listings, through=through, skip_days=skip_days, ends=ends)
    return universe.seasoned_membership(
        bars, _contracts(listings), weeks, rule=rule, exclusions=exclusions
    )


def _notice(symbol: str, announced: pd.Timestamp, settlement: pd.Timestamp | None) -> Notice:
    return Notice(
        notice_id=f"n-{symbol}-{announced:%Y%m%d}",
        symbol=symbol,
        kind="delist",
        announced_at=announced,
        settlement_at=settlement,
        source="cms",
        title=f"Binance Futures Will Delist {symbol}",
        url="",
        raw_sha256="",
    )


# -- completeness arithmetic ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("trailing", "completeness", "expected"),
    [(90, 0.95, 86), (90, 1.0, 90), (30, 0.95, 29), (10, 0.95, 10), (100, 0.5, 50)],
)
def test_required_complete_days(trailing: int, completeness: float, expected: int) -> None:
    assert universe.required_complete_days(trailing, completeness) == expected


def test_required_complete_days_rejects_impossible_settings() -> None:
    with pytest.raises(universe.SeasonedUniverseError, match="trailing_days must be positive"):
        universe.required_complete_days(0, 0.95)
    with pytest.raises(universe.SeasonedUniverseError, match="minimum_completeness"):
        universe.required_complete_days(90, 0.0)
    with pytest.raises(universe.SeasonedUniverseError, match="minimum_completeness"):
        universe.required_complete_days(90, 1.5)


def test_the_policy_rule_is_the_charter_rule() -> None:
    rule = POLICY.universe
    universe.check_rule(rule)
    assert (rule.size, rule.trailing_days, rule.minimum_history_days) == (40, 90, 90)
    assert (rule.persistence_rank, rule.persistence_window_weeks) == (60, 10)
    assert (rule.persistence_minimum_weeks, rule.minimum_completeness) == (8, 0.95)
    assert universe.required_complete_days(rule.trailing_days, rule.minimum_completeness) == 86
    assert universe.BARS_PER_DAY == BARS_PER_DAY


# -- the three named rules ------------------------------------------------------------------


def test_a_mature_complete_persistent_contract_is_admitted() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "DDDUSDT": (listed, 600.0),
    }
    weeks = _weeks(5)
    membership = _run(listings, weeks)
    assert _members(membership, weeks[-1]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
    datasets.validate_frame("membership", membership)


def test_a_brand_new_high_volume_contract_is_excluded_by_maturity() -> None:
    """The RIVER case: entering the liquidity ranking at the top must not buy membership.

    The newcomer is listed early enough to clear completeness and to sit in the pool on two of the
    three prior Mondays, so that maturity is the *only* rule standing between it and the top of
    the book. A shorter listing would be rejected by completeness or persistence first and the
    test would prove nothing.
    """

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    newcomer_listed = weeks[-1] - pd.Timedelta(days=24)
    listings = {
        "AAAUSDT": (listed, 500.0),
        "BBBUSDT": (listed, 400.0),
        "CCCUSDT": (listed, 300.0),
        "NEWUSDT": (newcomer_listed, 99_000.0),
    }
    strict = _run(listings, weeks, rule=dataclasses.replace(SMALL, minimum_history_days=30))
    assert "NEWUSDT" not in _members(strict, weeks[-1])

    # Mutation: drop maturity below the newcomer's age and it takes rank 1 on volume alone.
    relaxed = _run(listings, weeks, rule=dataclasses.replace(SMALL, minimum_history_days=20))
    assert _members(relaxed, weeks[-1])[0] == "NEWUSDT"


def test_an_incomplete_contract_is_excluded_by_the_completeness_rule() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    gaps = [weeks[-1] - pd.Timedelta(days=offset) for offset in (2, 4, 6)]
    listings = {
        "AAAUSDT": (listed, 500.0),
        "BBBUSDT": (listed, 400.0),
        "CCCUSDT": (listed, 300.0),
        "GAPUSDT": (listed, 99_000.0),
    }
    strict = _run(listings, weeks, skip_days={"GAPUSDT": gaps})
    assert "GAPUSDT" not in _members(strict, weeks[-1])

    # Mutation: relaxing completeness admits it, so the rule is doing the work.
    relaxed = _run(
        listings,
        weeks,
        rule=dataclasses.replace(SMALL, minimum_completeness=0.6),
        skip_days={"GAPUSDT": gaps},
    )
    assert _members(relaxed, weeks[-1])[0] == "GAPUSDT"


def test_persistence_excludes_a_contract_that_only_just_entered_the_liquid_pool() -> None:
    """Volume that arrives in one week must not be enough; the pool membership must persist."""

    listed = FIRST_MONDAY - pd.Timedelta(days=200)
    weeks = _weeks(8)

    def listings(spike_from: pd.Timestamp) -> dict[str, tuple[pd.Timestamp, Volume]]:
        books: dict[str, tuple[pd.Timestamp, Volume]] = {
            f"SYM{index:02d}USDT": (listed, 1_000.0 - index) for index in range(6)
        }
        # SPIKE has been listed as long as everyone else, so maturity and completeness are
        # trivially satisfied. It is dormant until ``spike_from``; six spike days lift its
        # trailing *median* above the field.
        books["SPIKEUSDT"] = (listed, lambda day: 99_000.0 if day >= spike_from else 1.0)
        return books

    # Six days before the final Monday: in the pool there and nowhere earlier.
    late = _run(listings(weeks[-1] - pd.Timedelta(days=6)), weeks)
    assert "SPIKEUSDT" not in _members(late, weeks[-1])

    # Control: the same spike two weeks earlier is in the pool on two of the three prior Mondays
    # and takes rank 1, so late pool entry, not any other rule, is what rejected it above.
    early = _run(listings(weeks[-1] - pd.Timedelta(days=20)), weeks)
    assert _members(early, weeks[-1])[0] == "SPIKEUSDT"


def test_nothing_is_exempt_from_persistence() -> None:
    """V6 exempted the first weeks of the grid it was passed; V8 judges every week on its own
    prior Mondays, so a week without enough history is short, not exempt (the 2020 warm-up)."""

    weeks = _weeks(3)
    listings = {"AAAUSDT": (weeks[0] - pd.Timedelta(days=12), 900.0)}
    membership = _run(listings, weeks)
    # In the pool from weeks[0] only: one prior pool at weeks[1], two at weeks[2].
    assert _members(membership, weeks[0]) == []
    assert _members(membership, weeks[1]) == []
    assert _members(membership, weeks[2]) == ["AAAUSDT"]

    # Where the grid starts changes nothing: weeks[1] alone is still short, weeks[2] alone is not.
    bars = _bars(listings, through=weeks[-1] - DAY)
    contracts = _contracts(listings)
    for week, expected in ((weeks[1], []), (weeks[2], ["AAAUSDT"])):
        alone = universe.seasoned_membership(
            bars, contracts, [week], rule=SMALL, exclusions=no_exclusions
        )
        assert _members(alone, week) == expected


# -- shape and determinism ------------------------------------------------------------------


def test_missing_slots_are_never_backfilled() -> None:
    """A short universe is a truthful statement about the venue; padding it looks ahead."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    listings = {"AAAUSDT": (listed, 900.0), "BBBUSDT": (listed, 800.0)}
    weeks = _weeks(5)
    rule = dataclasses.replace(SMALL, size=10, persistence_rank=20)
    membership = _run(listings, weeks, rule=rule)
    assert _members(membership, weeks[-1]) == ["AAAUSDT", "BBBUSDT"]
    shape = universe.membership_shape(membership, weeks, size=10)
    assert shape["short_weeks"] == len(weeks)
    assert shape["full_weeks"] == 0


def test_ties_resolve_by_symbol_so_membership_is_deterministic() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    listings = {name: (listed, 500.0) for name in ("CCCUSDT", "AAAUSDT", "BBBUSDT", "DDDUSDT")}
    weeks = _weeks(5)
    first = _run(listings, weeks)
    second = _run(dict(reversed(list(listings.items()))), weeks)
    assert _members(first, weeks[-1]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
    pd.testing.assert_frame_equal(first, second)


def test_ties_at_the_pool_cut_resolve_by_symbol() -> None:
    """Six equal contracts and a pool of five: the pool cut, like the membership cut, keeps the
    first five by symbol, so the sixth is never persistent."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    names = ("FFFUSDT", "EEEUSDT", "DDDUSDT", "CCCUSDT", "BBBUSDT", "AAAUSDT")
    listings = {name: (listed, 500.0) for name in names}
    weeks = _weeks(4)
    rule = dataclasses.replace(SMALL, size=5, persistence_rank=5)
    membership = _run(listings, weeks, rule=rule)
    assert _members(membership, weeks[-1]) == sorted(names)[:5]


def test_ranks_are_contiguous_and_ordered_by_volume() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    listings = {
        "AAAUSDT": (listed, 300.0),
        "BBBUSDT": (listed, 900.0),
        "CCCUSDT": (listed, 600.0),
    }
    weeks = _weeks(5)
    membership = _run(listings, weeks)
    week = membership[membership["week"] == weeks[-1]].sort_values("rank")
    assert list(week["rank"]) == [1, 2, 3]
    assert list(week["symbol"]) == ["BBBUSDT", "CCCUSDT", "AAAUSDT"]
    assert list(week["median_quote_volume"]) == [900.0, 600.0, 300.0]


def test_membership_shape_reports_an_empty_universe_without_raising() -> None:
    empty = universe.seasoned_membership(
        _bars({}, through=FIRST_MONDAY),
        _contracts([]),
        _weeks(3),
        rule=SMALL,
        exclusions=no_exclusions,
    )
    assert empty.empty
    shape = universe.membership_shape(empty, _weeks(3), size=40)
    assert shape["weeks"] == 3
    assert shape["empty_weeks"] == 3
    assert shape["short_weeks"] == 3
    assert shape["first_week_with_members"] is None
    assert universe.membership_shape(empty, [], size=40)["weeks"] == 0


def test_membership_shape_counts_members_per_week_including_empty_weeks() -> None:
    weeks = _weeks(3)
    listings = {"AAAUSDT": (weeks[0] - pd.Timedelta(days=12), 900.0)}
    shape = universe.membership_shape(_run(listings, weeks), weeks, size=3)
    assert shape["empty_weeks"] == 2
    assert shape["first_week_with_members"] == weeks[2].isoformat()
    assert shape["short"] == {
        weeks[0].isoformat(): 0,
        weeks[1].isoformat(): 0,
        weeks[2].isoformat(): 1,
    }
    assert shape["members"] == {"min": 0, "max": 1, "mean": 1 / 3, "median": 0.0}


# -- configuration and input validation -----------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"size": 0}, "size must be positive"),
        ({"persistence_rank": 2}, "persistence_rank must be at least"),
        ({"minimum_history_days": 0}, "minimum_history_days must be positive"),
        ({"persistence_window_weeks": 0}, "persistence_window_weeks must be positive"),
        ({"persistence_minimum_weeks": 0}, "persistence_minimum_weeks must lie"),
        ({"persistence_minimum_weeks": 99}, "persistence_minimum_weeks must lie"),
        ({"trailing_days": 0}, "trailing_days must be positive"),
        ({"minimum_completeness": 0.0}, "minimum_completeness"),
    ],
)
def test_invalid_settings_are_rejected(overrides: dict[str, object], match: str) -> None:
    listings = {"AAAUSDT": (FIRST_MONDAY - pd.Timedelta(days=60), 500.0)}
    with pytest.raises(universe.SeasonedUniverseError, match=match):
        _run(listings, _weeks(3), rule=dataclasses.replace(SMALL, **overrides))


def test_inputs_the_rule_cannot_read_are_refused() -> None:
    listings = {"AAAUSDT": (FIRST_MONDAY - pd.Timedelta(days=60), 500.0)}
    bars = _bars(listings, through=FIRST_MONDAY)
    contracts = _contracts(listings)
    weeks = _weeks(1)

    def run(frame: pd.DataFrame, table: pd.DataFrame = contracts, grid: object = weeks) -> None:
        universe.seasoned_membership(frame, table, grid, rule=SMALL, exclusions=no_exclusions)

    with pytest.raises(universe.SeasonedUniverseError, match="lack the columns"):
        run(bars.drop(columns="quote_volume"))
    naive = bars.assign(open_time=bars["open_time"].dt.tz_localize(None))
    with pytest.raises(universe.SeasonedUniverseError, match="open_time is"):
        run(naive)
    with pytest.raises(universe.SeasonedUniverseError, match="open_time is"):
        run(bars.assign(open_time=bars["open_time"].astype("datetime64[ns, UTC]")))
    shifted = bars.assign(open_time=bars["open_time"] + pd.Timedelta(hours=1))
    with pytest.raises(universe.SeasonedUniverseError, match="bucket boundaries"):
        run(shifted)
    with pytest.raises(universe.SeasonedUniverseError, match="two bars"):
        run(pd.concat([bars, bars.iloc[:1]], ignore_index=True))
    with pytest.raises(universe.SeasonedUniverseError, match="lacks 1 symbol"):
        run(bars, _contracts(["BBBUSDT"]))
    with pytest.raises(datasets.DatasetError):
        run(bars, contracts.drop(columns="reasons"))
    with pytest.raises(ValueError, match="not a Monday"):
        run(bars, grid=[FIRST_MONDAY + DAY])
    with pytest.raises(ValueError, match="not a UTC timestamp"):
        run(bars, grid=[FIRST_MONDAY.tz_localize(None)])
    with pytest.raises(universe.SeasonedUniverseError, match="listed twice"):
        run(bars, grid=[FIRST_MONDAY, FIRST_MONDAY])


def test_exclusions_must_return_a_set_of_symbols() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    listings = {"AAAUSDT": (listed, 900.0)}
    with pytest.raises(universe.SeasonedUniverseError, match="must return a set"):
        _run(listings, _weeks(3), exclusions=lambda t: "AAAUSDT")  # type: ignore[arg-type,return-value]


def test_mondays_may_come_in_any_order() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    listings = {"AAAUSDT": (listed, 900.0), "BBBUSDT": (listed, 800.0)}
    weeks = _weeks(4)
    bars = _bars(listings, through=weeks[-1] - DAY)
    forward = universe.seasoned_membership(
        bars, _contracts(listings), weeks, rule=SMALL, exclusions=no_exclusions
    )
    backward = universe.seasoned_membership(
        bars, _contracts(listings), list(reversed(weeks)), rule=SMALL, exclusions=no_exclusions
    )
    pd.testing.assert_frame_equal(forward, backward)


# -- placeholder bars ------------------------------------------------------------------------


def test_traded_bars_only_drops_zero_volume_rows() -> None:
    frame = pd.DataFrame(
        {
            "open_time": pd.date_range("2021-01-01", periods=4, freq="8h", tz="UTC", unit="us"),
            "symbol": ["AAAUSDT"] * 4,
            "quote_volume": [10.0, 0.0, 5.0, 0.0],
        }
    )
    kept = universe.traded_bars_only(frame)
    assert list(kept["quote_volume"]) == [10.0, 5.0]


def test_traded_bars_only_requires_quote_volume() -> None:
    frame = pd.DataFrame({"open_time": [], "symbol": []})
    with pytest.raises(universe.SeasonedUniverseError, match="quote_volume"):
        universe.traded_bars_only(frame)


def test_a_dormant_contract_loses_membership_to_a_live_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Binance publishes a placeholder bar for a dormant contract: prices carry forward and
    volume is zero. Counting those as observations let ICPUSDT hold real membership for six
    weeks in mid-2022 while it was not trading at all."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "DORMUSDT": (listed, 950.0),
        "LIVEUSDT": (listed, 700.0),
    }
    bars = _bars(listings, through=weeks[-1] - DAY)
    # DORMUSDT goes quiet for a minority of the ranking window while still publishing bars.
    # A minority matters: the ranking statistic is a median, so zeroing the whole window would
    # sink it under either rule and the test would prove nothing about completeness.
    dormant = bars["symbol"].eq("DORMUSDT") & bars["open_time"].ge(weeks[-1] - pd.Timedelta(days=3))
    bars.loc[dormant, "quote_volume"] = 0.0

    def run() -> pd.DataFrame:
        return universe.seasoned_membership(
            bars, _contracts(listings), weeks, rule=SMALL, exclusions=no_exclusions
        )

    filtered = run()
    assert "DORMUSDT" not in _members(filtered, weeks[-1])
    assert "LIVEUSDT" in _members(filtered, weeks[-1])

    # Mutation: counting placeholder bars puts the dormant contract back at the top of the book.
    monkeypatch.setattr(universe, "traded_bars_only", lambda frame: frame)
    assert _members(run(), weeks[-1])[0] == "DORMUSDT"


# -- the pool's own conditions --------------------------------------------------------------


def test_a_contract_without_a_complete_day_before_the_monday_drops_out() -> None:
    """The day before the Monday must be complete: a contract that stopped trading leaves the
    pool at once, even while its other days still clear completeness."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "HALTUSDT": (listed, 950.0),
    }
    loose = dataclasses.replace(SMALL, minimum_completeness=0.9)  # 9 of 10 days suffice
    halted = _run(listings, weeks, rule=loose, skip_days={"HALTUSDT": [weeks[-1] - DAY]})
    assert "HALTUSDT" not in _members(halted, weeks[-1])

    # Control: the same single missing day two days earlier keeps it at the top.
    earlier = _run(
        listings, weeks, rule=loose, skip_days={"HALTUSDT": [weeks[-1] - pd.Timedelta(days=2)]}
    )
    assert _members(earlier, weeks[-1])[0] == "HALTUSDT"


def test_a_contract_that_has_not_onboarded_by_the_monday_stays_out_of_the_pool() -> None:
    """Onboarding bounds the pool, as V6's contract metadata did (onboard_date <= Monday)."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "LATEUSDT": (listed, 950.0),
    }
    bars = _bars(listings, through=weeks[-1] - DAY)
    late = _contracts(listings, onboard={"LATEUSDT": weeks[2] + pd.Timedelta(hours=1)})
    membership = universe.seasoned_membership(
        bars, late, weeks, rule=SMALL, exclusions=no_exclusions
    )
    assert "LATEUSDT" not in _members(membership, weeks[2])
    # In the pool from weeks[3]; two prior pools only at weeks[5], beyond this grid.
    assert "LATEUSDT" not in _members(membership, weeks[4])
    on_time = universe.seasoned_membership(
        bars, _contracts(listings), weeks, rule=SMALL, exclusions=no_exclusions
    )
    assert _members(on_time, weeks[4])[0] == "LATEUSDT"


def test_maturity_counts_whole_days_from_the_first_complete_day() -> None:
    """At least ``minimum_history_days``: a first complete day exactly that many days before the
    Monday is mature, one day later is not. Completeness and persistence are loosened so that
    maturity is the only rule in play."""

    week = _weeks(2)[-1]
    rule = dataclasses.replace(
        SMALL, minimum_completeness=0.2, persistence_window_weeks=1, persistence_minimum_weeks=1
    )
    listed = FIRST_MONDAY - pd.Timedelta(days=60)

    def members(edge_listed: pd.Timestamp) -> list[str]:
        listings = {
            "AAAUSDT": (listed, 900.0),
            "BBBUSDT": (listed, 800.0),
            "EDGEUSDT": (edge_listed, 99_000.0),
        }
        return _members(_run(listings, _weeks(2), rule=rule), week)

    assert members(week - pd.Timedelta(days=10))[0] == "EDGEUSDT"
    assert "EDGEUSDT" not in members(week - pd.Timedelta(days=9))


def test_a_day_missing_one_8h_bucket_is_not_complete() -> None:
    """``aggregate_8h`` keeps complete buckets only, so an exchange halt removes a bucket; the day
    it belongs to no longer counts toward completeness."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "HALFUSDT": (listed, 99_000.0),
    }
    bars = _bars(listings, through=weeks[-1] - DAY)
    afternoons = [weeks[-1] - pd.Timedelta(days=days, hours=-16) for days in (2, 4, 6)]
    halted = bars["symbol"].eq("HALFUSDT") & bars["open_time"].isin(afternoons)
    assert int(halted.sum()) == 3
    bars = bars.loc[~halted].reset_index(drop=True)

    def run(rule: UniverseRule) -> pd.DataFrame:
        return universe.seasoned_membership(
            bars, _contracts(listings), weeks, rule=rule, exclusions=no_exclusions
        )

    assert "HALFUSDT" not in _members(run(SMALL), weeks[-1])
    relaxed = run(dataclasses.replace(SMALL, minimum_completeness=0.6))
    assert _members(relaxed, weeks[-1])[0] == "HALFUSDT"


def test_the_pool_is_wider_than_the_membership() -> None:
    """Persistence is judged on the top ``persistence_rank``, not the top ``size``: a contract that
    ranked just below the members for weeks was in the pool, so it joins as soon as it climbs."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    climb_from = weeks[-1] - pd.Timedelta(days=6)
    listings: dict[str, tuple[pd.Timestamp, Volume]] = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "CLIMBUSDT": (listed, lambda day: 99_000.0 if day >= climb_from else 650.0),
    }
    membership = _run(listings, weeks)
    assert _members(membership, weeks[-2]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
    assert _members(membership, weeks[-1]) == ["CLIMBUSDT", "AAAUSDT", "BBBUSDT"]


def test_the_ranking_volume_is_the_median_of_the_trailing_complete_days() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(4)

    def rising(day: pd.Timestamp) -> float:
        return 100.0 + ((day - listed) / DAY) ** 2  # convex, so the median is not the mean

    membership = _run({"AAAUSDT": (listed, rising)}, weeks)
    # The ten days before the last Monday are days n-10 .. n-1 of the listing: the median is the
    # mean of the fifth and sixth, days n-6 and n-5.
    n = (weeks[-1] - listed) / DAY
    median = 100.0 + ((n - 6) ** 2 + (n - 5) ** 2) / 2
    last = membership[membership["week"] == weeks[-1]]
    assert last["median_quote_volume"].tolist() == [pytest.approx(median, rel=1e-12)]


def test_a_week_reads_nothing_at_or_after_its_monday() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {name: (listed, volume) for name, volume in (("AAAUSDT", 900.0), ("BBBUSDT", 800.0))}
    listings["CCCUSDT"] = (listed, 700.0)
    listings["DDDUSDT"] = (listed, 600.0)
    bars = _bars(listings, through=weeks[-1] + pd.Timedelta(days=30))
    contracts = _contracts(listings)
    before = universe.seasoned_membership(
        bars[bars["open_time"] < weeks[-1]], contracts, weeks, rule=SMALL, exclusions=no_exclusions
    )
    # From the last Monday on, the smallest contract trades a hundred times the field.
    future = bars["symbol"].eq("DDDUSDT") & bars["open_time"].ge(weeks[-1])
    bars.loc[future, "quote_volume"] *= 1_000.0
    after = universe.seasoned_membership(
        bars, contracts, weeks, rule=SMALL, exclusions=no_exclusions
    )
    pd.testing.assert_frame_equal(before, after)


# -- exclusions (after persistence, before the top size) ------------------------------------


def test_an_exclusion_removes_a_top_ranked_name_and_the_next_name_fills_its_rank() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "DDDUSDT": (listed, 600.0),
    }
    membership = _run(listings, weeks, exclusions=excluding({"AAAUSDT": [weeks[-1]]}))
    assert _members(membership, weeks[-2]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
    last = membership[membership["week"] == weeks[-1]].sort_values("rank")
    assert list(last["symbol"]) == ["BBBUSDT", "CCCUSDT", "DDDUSDT"]
    assert list(last["rank"]) == [1, 2, 3]
    assert list(last["median_quote_volume"]) == [800.0, 700.0, 600.0]


def test_an_exclusion_does_not_break_the_excluded_contract_s_persistence() -> None:
    """Exclusions apply after persistence: a contract excluded for two weeks (a delisting notice
    that was later withdrawn, a relisting) keeps its pool record and returns at once."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(6)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "DDDUSDT": (listed, 600.0),
    }
    excluded = excluding({"AAAUSDT": [weeks[-3], weeks[-2]]})
    membership = _run(listings, weeks, exclusions=excluded)
    assert "AAAUSDT" not in _members(membership, weeks[-2])
    assert _members(membership, weeks[-1]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]


def test_an_excluded_contract_keeps_its_place_in_the_pool() -> None:
    """A time-varying exclusion (a pending delisting) applies after persistence: the excluded
    contract still holds its pool rank, so the contract just below the pool stays outside it and
    cannot become persistent."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "BIGUSDT": (listed, 5_000.0),
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
    }
    rule = dataclasses.replace(SMALL, size=3, persistence_rank=3)
    always = excluding({"BIGUSDT": list(_weeks(12, FIRST_MONDAY - 6 * WEEK))})
    membership = _run(listings, weeks, rule=rule, exclusions=always)
    assert _members(membership, weeks[-1]) == ["AAAUSDT", "BBBUSDT"]


def test_an_ineligible_contract_never_takes_a_pool_slot() -> None:
    """Ruling R-UNIVERSE-ELIGIBLE-FIRST: the static classification applies before ranking, as in
    V6. A stablecoin with the top volume would otherwise hold one of the three pool slots, push
    CCC out of the pool and keep it from ever becoming persistent."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(5)
    listings = {
        "USDCUSDT": (listed, 50_000.0),
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
    }
    rule = dataclasses.replace(SMALL, size=3, persistence_rank=3)
    bars = _bars(listings, through=weeks[-1] - DAY)
    contracts = _contracts(listings, ineligible=["USDCUSDT"])
    for exclusions in (no_exclusions, universe.exclusions_for(contracts, [])):
        membership = universe.seasoned_membership(
            bars, contracts, weeks, rule=rule, exclusions=exclusions
        )
        assert _members(membership, weeks[-1]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
        assert "USDCUSDT" not in set(membership["symbol"])
        diff = universe.incremental_equals_full(
            bars, contracts, weeks, rule=rule, exclusions=exclusions
        )
        assert diff.empty

    # Contrast: classified eligible, the stablecoin's volume buys it the top of the pool.
    eligible = _contracts(listings)
    loose = universe.seasoned_membership(bars, eligible, weeks, rule=rule, exclusions=no_exclusions)
    assert _members(loose, weeks[-1]) == ["USDCUSDT", "AAAUSDT", "BBBUSDT"]


def test_exclusions_for_unions_the_ineligible_classification_and_pending_delistings() -> None:
    contracts = _contracts(["AAAUSDT", "BBBUSDT", "USDCUSDT"], ineligible=["USDCUSDT"])
    notices = [_notice("AAAUSDT", utc("2021-02-03 10:00"), utc("2021-02-17 09:00"))]
    exclusions = universe.exclusions_for(contracts, notices)
    assert exclusions(utc("2021-02-01")) == {"USDCUSDT"}
    assert exclusions(utc("2021-02-08")) == {"USDCUSDT", "AAAUSDT"}
    assert exclusions(utc("2021-02-15")) == {"USDCUSDT", "AAAUSDT"}
    assert exclusions(utc("2021-02-22")) == {"USDCUSDT"}
    with pytest.raises(TypeError, match="Notice"):
        universe.exclusions_for(contracts, [{"symbol": "AAAUSDT"}])  # type: ignore[list-item]


def test_build_membership_drops_ineligible_contracts_and_pending_delistings() -> None:
    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(6)
    listings = {
        "USDCUSDT": (listed, 50_000.0),
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "DDDUSDT": (listed, 600.0),
    }
    bars = _bars(listings, through=weeks[-1] - DAY)
    contracts = _contracts(listings, ineligible=["USDCUSDT"])
    # Announced on the Wednesday before weeks[3], settling on the Thursday after weeks[4].
    notices = [_notice("AAAUSDT", weeks[3] - pd.Timedelta(days=5), weeks[4] + pd.Timedelta(days=3))]
    membership = universe.build_membership(bars, contracts, notices, weeks, rule=SMALL)
    assert "USDCUSDT" not in set(membership["symbol"])
    assert _members(membership, weeks[2]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
    assert _members(membership, weeks[3]) == ["BBBUSDT", "CCCUSDT", "DDDUSDT"]
    assert _members(membership, weeks[4]) == ["BBBUSDT", "CCCUSDT", "DDDUSDT"]
    # The settlement passed and the contract kept trading (a postponed delisting): eligible again.
    assert _members(membership, weeks[5]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]


# -- relisted tickers (rulings R-RELISTED-LIVES, R-LIFE-NAMES) -----------------------------

# How the lives split names a relisted ticker's two lives. The rule must not care: it never reads a
# name, so every test below runs under both schemes, and ties names to tickers only through
# lifecycle.life_ticker.
LIFE_SCHEMES: dict[str, Callable[[str, pd.Timestamp, pd.Timestamp], tuple[str, str]]] = {
    # R-RELISTED-LIVES as first applied: the earlier life is named for the day it settled.
    "earlier-named-at-settlement": lambda ticker, settled, resumed: (
        f"{ticker}@{settled:%Y%m%d}",
        ticker,
    ),
    # R-LIFE-NAMES: the first life keeps the ticker; a later life is named for its resumption.
    "later-named-at-resumption": lambda ticker, settled, resumed: (
        ticker,
        f"{ticker}@{resumed:%Y%m%d}",
    ),
}


def _relisted(
    scheme: str,
) -> tuple[str, str, pd.DatetimeIndex, dict[str, tuple[pd.Timestamp, Volume]], dict]:
    """OLDUSDT trades from long before the grid, settles on the Wednesday after weeks[4] and
    resumes as a new contract on weeks[6]: the two lives under ``scheme``, the grid, the listings
    and the end of the earlier life's bars."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(12)
    settled, resumed = utc("2021-02-03 09:00"), weeks[6]
    earlier, later = LIFE_SCHEMES[scheme]("OLDUSDT", settled, resumed)
    assert life_ticker(earlier) == life_ticker(later) == "OLDUSDT"
    listings: dict[str, tuple[pd.Timestamp, Volume]] = {
        earlier: (listed, 950.0),
        later: (resumed, 990.0),
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 100.0),
    }
    return earlier, later, weeks, listings, {earlier: settled.floor("D") - DAY}


@pytest.mark.parametrize("scheme", sorted(LIFE_SCHEMES))
def test_each_life_of_a_relisted_ticker_is_a_contract_like_any_other(scheme: str) -> None:
    """A life name ``<TICKER>@<YYYYMMDD>`` is not a USDT name a classifier would accept; the rule
    must not read names at all. The earlier life ranks while it trades, its own delisting notice
    excludes it, and it leaves the pool the first Monday after its last complete day. The later
    life is a new contract: it seasons from its own first complete day, 35 days here."""

    earlier, later, weeks, listings, ends = _relisted(scheme)
    rule = dataclasses.replace(SMALL, minimum_history_days=35)
    bars = _bars(listings, through=weeks[-1] - DAY, ends=ends)
    contracts = _contracts(listings, onboard={later: weeks[6]})
    settled = utc("2021-02-03 09:00")
    notices = [_notice(earlier, weeks[4] - pd.Timedelta(days=3), settled)]
    membership = universe.build_membership(bars, contracts, notices, weeks, rule=rule)
    for week in weeks[:4]:
        assert _members(membership, week) == [earlier, "AAAUSDT", "BBBUSDT"]
    assert _members(membership, weeks[4]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]  # pending
    for week in weeks[5:11]:
        assert _members(membership, week) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]  # ended; seasoning
    assert _members(membership, weeks[11]) == [later, "AAAUSDT", "BBBUSDT"]  # 35 days old


@pytest.mark.parametrize("scheme", sorted(LIFE_SCHEMES))
def test_one_name_across_both_lives_would_season_the_new_token_early(scheme: str) -> None:
    """The contrast that makes the split matter: merged under the ticker, the old life's history
    seasons the new token on weeks[10], a week before its own 35 days."""

    earlier, later, weeks, listings, ends = _relisted(scheme)
    rule = dataclasses.replace(SMALL, minimum_history_days=35)
    bars = _bars(listings, through=weeks[-1] - DAY, ends=ends)
    split = universe.seasoned_membership(
        bars, _contracts(listings), weeks, rule=rule, exclusions=no_exclusions
    )
    assert later not in _members(split, weeks[10])

    merged_bars = bars.assign(symbol=bars["symbol"].astype(object).map(life_ticker).astype(STRING))
    merged_bars = merged_bars.sort_values(["symbol", "open_time"], ignore_index=True)
    merged = universe.seasoned_membership(
        merged_bars,
        _contracts({life_ticker(name) for name in listings}),
        weeks,
        rule=rule,
        exclusions=no_exclusions,
    )
    assert _members(merged, weeks[10])[0] == "OLDUSDT"


# -- full versus incremental (the V5 lesson) ------------------------------------------------

PANEL_WEEKS = 30
PANEL_RULE = UniverseRule(
    size=5,
    trailing_days=14,
    minimum_history_days=21,
    persistence_rank=7,
    persistence_window_weeks=4,
    persistence_minimum_weeks=3,
    minimum_completeness=0.9,
)


def _panel() -> tuple[pd.DataFrame, pd.DataFrame, tuple[Notice, ...], pd.DatetimeIndex]:
    """Thirty weeks in which the universe keeps changing: crossing volumes, a newcomer, a contract
    that dies, a gappy one, a dormant spell, a late spike, an ineligible giant, a pending
    delisting and a relisted ticker."""

    weeks = _weeks(PANEL_WEEKS)
    start = weeks[0]
    listed = start - pd.Timedelta(days=90)
    span = (weeks[-1] - start) / DAY

    def ramp(lo: float, hi: float) -> Callable[[pd.Timestamp], float]:
        return lambda day: lo + (hi - lo) * min(1.0, max(0.0, ((day - start) / DAY) / span))

    def dormant(volume: float, quiet: tuple[int, int]) -> Callable[[pd.Timestamp], float]:
        lo, hi = start + quiet[0] * WEEK, start + quiet[1] * WEEK
        return lambda day: 0.0 if lo <= day < hi else volume

    listings: dict[str, tuple[pd.Timestamp, Volume]] = {
        "AAAUSDT": (listed, 1_000.0),
        "BBBUSDT": (listed, 900.0),
        "CCCUSDT": (listed, ramp(800.0, 100.0)),
        "DDDUSDT": (listed, ramp(300.0, 1_500.0)),
        "EEEUSDT": (listed, 500.0),
        "FFFUSDT": (start + 5 * WEEK, 2_000.0),
        "GGGUSDT": (listed, 650.0),
        "HHHUSDT": (listed, dormant(700.0, (18, 20))),
        "IIIUSDT": (listed, lambda day: 3_000.0 if day >= start + 25 * WEEK else 1.0),
        "JJJUSDT": (listed, 400.0),
        "KKKUSDT": (listed, 350.0),
        "STABLEUSDT": (listed, 90_000.0),
        "OLDUSDT": (listed, 1_100.0),  # the first life keeps the ticker (R-LIFE-NAMES)
        "OLDUSDT@20210607": (start + 22 * WEEK, 1_200.0),
    }
    gaps = {"EEEUSDT": [start + 10 * WEEK + offset * DAY for offset in (1, 3, 5, 8, 12)]}
    ends = {"GGGUSDT": start + 15 * WEEK + 2 * DAY, "OLDUSDT": start + 20 * WEEK + 2 * DAY}
    bars = _bars(listings, through=weeks[-1] - DAY, skip_days=gaps, ends=ends)
    contracts = _contracts(
        listings,
        ineligible=["STABLEUSDT"],
        onboard={"FFFUSDT": start + 5 * WEEK, "OLDUSDT@20210607": start + 22 * WEEK},
    )
    notices = (
        _notice("BBBUSDT", start + 8 * WEEK - 2 * DAY, start + 10 * WEEK - 3 * DAY),
        _notice("OLDUSDT", start + 19 * WEEK + 3 * DAY, start + 20 * WEEK + 3 * DAY),
    )
    return bars, contracts, notices, weeks


def test_incremental_equals_full_on_a_thirty_week_panel() -> None:
    bars, contracts, notices, weeks = _panel()
    exclusions = universe.exclusions_for(contracts, notices)
    full = universe.seasoned_membership(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions
    )

    # The panel is not trivially stable, so agreement means something.
    sets = full.groupby("week")["symbol"].apply(frozenset)
    assert sets.nunique() >= 8
    counts = full.groupby("week").size().reindex(weeks, fill_value=0)
    assert (counts == PANEL_RULE.size).any() and (counts < PANEL_RULE.size).any()
    assert "STABLEUSDT" not in set(full["symbol"])
    assert "BBBUSDT" not in _members(full, weeks[8])
    assert "BBBUSDT" in _members(full, weeks[10])
    assert "GGGUSDT" in set(full["symbol"]) and "GGGUSDT" not in _members(full, weeks[16])
    assert "OLDUSDT" in set(full["symbol"]) and "OLDUSDT@20210607" in set(full["symbol"])
    assert "FFFUSDT" in set(full["symbol"])

    diff = universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions
    )
    assert diff.empty
    assert list(diff.columns) == list(universe.INCREMENTAL_DIFF_COLUMNS)
    # The same with each append building its exclusions from the notices it has seen.
    known_at = universe.exclusions_known_at(contracts, notices)
    assert universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions, exclusions_as_of=known_at
    ).empty


def test_skipping_the_persistence_arming_makes_incremental_differ_from_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The V5 failure: an append that computes only the new weeks never arms persistence, so
    the weeks it builds run a different rule from the canonical rebuild. The check must see it."""

    bars, contracts, notices, weeks = _panel()
    exclusions = universe.exclusions_for(contracts, notices)
    monkeypatch.setattr(universe, "_armed_grid", lambda grid, window: grid)
    diff = universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions
    )
    assert not diff.empty
    assert diff["symbol_incremental"].isna().all()  # the unarmed append admits nobody
    assert set(diff["week"]) >= set(weeks[PANEL_RULE.persistence_window_weeks + 1 :])


def test_incremental_equals_full_reports_each_differing_row() -> None:
    """A rule whose answer depends on how it is called (here a stateful exclusion) shows up as
    rows, keyed by week and rank."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(4)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "DDDUSDT": (listed, 600.0),
    }
    bars = _bars(listings, through=weeks[-1] - DAY)
    contracts = _contracts(listings)
    seen: list[int] = []

    def leaky(t: pd.Timestamp) -> frozenset[str]:
        # Excludes AAAUSDT only when called with the full history in view: a stand-in for any
        # rule that reads data it should not have.
        seen.append(len(seen))
        return frozenset({"AAAUSDT"}) if len(seen) <= len(weeks) else frozenset()

    diff = universe.incremental_equals_full(bars, contracts, weeks, rule=SMALL, exclusions=leaky)
    assert set(diff["week"]) == set(weeks)
    first = diff[diff["week"] == weeks[0]].sort_values("rank")
    assert list(first["symbol_full"]) == ["BBBUSDT", "CCCUSDT", "DDDUSDT"]
    assert list(first["symbol_incremental"]) == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]


def test_incremental_builds_see_only_what_came_before_their_monday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bars, contracts, notices, weeks = _panel()
    exclusions = universe.exclusions_for(contracts, notices)
    real = universe.seasoned_membership
    calls: list[tuple[list[pd.Timestamp], pd.Timestamp, pd.Timestamp, int]] = []

    def spy(
        bars_8h: pd.DataFrame,
        table: pd.DataFrame,
        mondays: pd.DatetimeIndex,
        *,
        rule: UniverseRule,
        exclusions: universe.Exclusions,
    ) -> pd.DataFrame:
        calls.append(
            (list(mondays), bars_8h["open_time"].max(), table["onboard_time"].max(), len(table))
        )
        return real(bars_8h, table, mondays, rule=rule, exclusions=exclusions)

    monkeypatch.setattr(universe, "seasoned_membership", spy)
    assert universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions
    ).empty
    full, *incremental = calls
    assert full[0] == list(weeks) and full[3] == len(contracts)
    assert [call[0] for call in incremental] == [[week] for week in weeks]
    for (_, last_open, last_onboard, _), week in zip(incremental, weeks, strict=True):
        assert last_open == week - pd.Timedelta(hours=8)
        assert last_onboard <= week
    # The newcomer's contract is unknown to every append before it onboards (weeks[5]).
    assert [count for *_, count in incremental[:5]] == [len(contracts) - 2] * 5
    assert incremental[5][3] == len(contracts) - 1


def test_bars_before_onboarding_keep_full_equal_to_incremental() -> None:
    """A contract with bars before its ``onboard_time`` (a mis-split life, an exchangeInfo date
    later than the first archive bar): the full build accepts it and keeps it out of the pool
    until it onboards; each append knows the contract from its onboarding Monday on, and sees its
    earlier bars then, so the two agree instead of the append refusing the bars."""

    listed = FIRST_MONDAY - pd.Timedelta(days=60)
    weeks = _weeks(8)
    listings = {
        "AAAUSDT": (listed, 900.0),
        "BBBUSDT": (listed, 800.0),
        "CCCUSDT": (listed, 700.0),
        "LATEUSDT": (listed, 950.0),
    }
    bars = _bars(listings, through=weeks[-1] - DAY)
    contracts = _contracts(listings, onboard={"LATEUSDT": weeks[3]})
    full = universe.seasoned_membership(
        bars, contracts, weeks, rule=SMALL, exclusions=no_exclusions
    )
    assert "LATEUSDT" not in _members(full, weeks[4])  # in the pool from weeks[3] only
    assert _members(full, weeks[5])[0] == "LATEUSDT"  # two prior pools: weeks[3], weeks[4]
    diff = universe.incremental_equals_full(
        bars, contracts, weeks, rule=SMALL, exclusions=no_exclusions
    )
    assert diff.empty


def test_a_look_ahead_through_the_notices_makes_incremental_differ_from_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``exclusions_as_of``, each append builds its exclusions from the notices announced
    before its Monday, so a pending set that reads a week ahead differs from the full build. With
    one shared callable the check cannot see it: it trusts the exclusions."""

    bars, contracts, notices, weeks = _panel()
    real = universe.pending_at
    monkeypatch.setattr(universe, "pending_at", lambda acting, t: real(acting, t + WEEK))
    exclusions = universe.exclusions_for(contracts, notices)
    known_at = universe.exclusions_known_at(contracts, notices)

    blind = universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions
    )
    assert blind.empty
    seen = universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions, exclusions_as_of=known_at
    )
    # BBB's notice is announced two days before weeks[8]: the peeking pending set drops BBB at
    # weeks[7], which no append at weeks[7] could know.
    assert weeks[7] in set(seen["week"])
    assert "BBBUSDT" in set(seen.loc[seen["week"] == weeks[7], "symbol_incremental"])


def test_exclusions_known_at_reads_only_notices_announced_before_the_monday() -> None:
    contracts = _contracts(["AAAUSDT", "USDCUSDT"], ineligible=["USDCUSDT"])
    notice = _notice("AAAUSDT", utc("2021-02-03 10:00"), utc("2021-03-03 09:00"))
    known_at = universe.exclusions_known_at(contracts, [notice])
    assert known_at(utc("2021-02-01"))(utc("2021-02-08")) == {"USDCUSDT"}  # not yet announced
    assert known_at(utc("2021-02-08"))(utc("2021-02-08")) == {"USDCUSDT", "AAAUSDT"}
    # A notice announced at the Monday itself is not known to that Monday's append.
    at_monday = _notice("AAAUSDT", utc("2021-02-08"), utc("2021-03-03 09:00"))
    on_the_dot = universe.exclusions_known_at(contracts, [at_monday])
    assert on_the_dot(utc("2021-02-08"))(utc("2021-02-15")) == {"USDCUSDT"}
    assert on_the_dot(utc("2021-02-15"))(utc("2021-02-15")) == {"USDCUSDT", "AAAUSDT"}


def test_a_pool_that_reads_past_its_monday_makes_incremental_differ_from_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bars, contracts, notices, weeks = _panel()
    exclusions = universe.exclusions_for(contracts, notices)
    real = universe._pool

    def peeking(
        days: pd.DataFrame, table: pd.DataFrame, monday: pd.Timestamp, rule: UniverseRule
    ) -> pd.DataFrame:
        return real(days, table, monday + WEEK, rule)  # the pool as of next Monday

    monkeypatch.setattr(universe, "_pool", peeking)
    diff = universe.incremental_equals_full(
        bars, contracts, weeks, rule=PANEL_RULE, exclusions=exclusions
    )
    assert not diff.empty


def test_membership_diff_reports_rows_symbols_and_volumes_that_differ() -> None:
    left = _ours(
        [
            ("2021-01-04", "AAAUSDT", 1, 900.0),
            ("2021-01-04", "BBBUSDT", 2, 800.0),
            ("2021-01-11", "AAAUSDT", 1, 900.0),
        ]
    )
    assert universe.membership_diff(left, left).empty
    right = _ours(
        [
            ("2021-01-04", "AAAUSDT", 1, 900.0),
            ("2021-01-04", "CCCUSDT", 2, 800.0),
            ("2021-01-11", "AAAUSDT", 1, 900.0 + 1e-9),
            ("2021-01-18", "AAAUSDT", 1, 1.0),
        ]
    )
    diff = universe.membership_diff(left, right)
    assert list(diff.columns) == list(universe.INCREMENTAL_DIFF_COLUMNS)
    assert list(zip(diff["week"], diff["rank"], strict=True)) == [
        (utc("2021-01-04"), 2),
        (utc("2021-01-11"), 1),
        (utc("2021-01-18"), 1),
    ]
    assert list(diff["symbol_incremental"]) == ["CCCUSDT", "AAAUSDT", "AAAUSDT"]
    assert diff["symbol_full"].iloc[0] == "BBBUSDT" and pd.isna(diff["symbol_full"].iloc[2])


# -- covered Mondays ------------------------------------------------------------------------


def test_covered_mondays_end_at_the_last_monday_the_bars_reach() -> None:
    listings = {"AAAUSDT": (utc("2021-01-01"), 900.0)}
    friday = _bars(listings, through=utc("2021-02-05"))  # last bar Friday 16:00
    covered = universe.covered_mondays(friday, utc("2021-01-04"))
    assert list(covered) == list(_weeks(5, utc("2021-01-04")))
    sunday = _bars(listings, through=utc("2021-02-07"))  # last bar Sunday 16:00
    assert universe.covered_mondays(sunday, utc("2021-01-04"))[-1] == utc("2021-02-08")
    assert universe.covered_mondays(_bars({}, through=FIRST_MONDAY), FIRST_MONDAY).empty


# -- the V6 diff ----------------------------------------------------------------------------


def _v6(rows: Sequence[tuple[str, str, int, float]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=list(universe.V6_MEMBERSHIP_COLUMNS))
    frame["reconstitution_time"] = pd.to_datetime(frame["reconstitution_time"], utc=True)
    return frame


def _ours(rows: Sequence[tuple[str, str, int, float]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=list(universe.MEMBERSHIP_COLUMNS))
    frame["week"] = pd.to_datetime(frame["week"], utc=True).astype(TIMESTAMP)
    frame["symbol"] = frame["symbol"].astype(STRING)
    frame["rank"] = frame["rank"].astype(np.int64)
    frame["median_quote_volume"] = frame["median_quote_volume"].astype(np.float64)
    return datasets.validate_frame("membership", frame)


def test_diff_vs_v6_is_empty_for_the_same_membership() -> None:
    rows = [
        ("2021-01-04", "AAAUSDT", 1, 900.0),
        ("2021-01-04", "BBBUSDT", 2, 800.0),
        ("2021-01-11", "AAAUSDT", 1, 910.0),
    ]
    diff = universe.diff_vs_v6(_ours(rows), _v6(rows))
    assert diff.empty
    assert list(diff.columns) == list(universe.V6_DIFF_COLUMNS)


def test_diff_vs_v6_names_each_kind_of_difference() -> None:
    ours = _ours(
        [
            ("2021-01-04", "AAAUSDT", 1, 900.0),  # same
            ("2021-01-04", "BBBUSDT", 2, 800.0),  # rank 3 in V6
            ("2021-01-04", "NEWUSDT", 3, 700.0),  # only ours
            ("2021-01-11", "AAAUSDT", 1, 905.0),  # volume differs
            ("2021-01-18", "AAAUSDT", 1, 900.0),  # outside V6's span: ignored
        ]
    )
    v6 = _v6(
        [
            ("2020-12-28", "ZZZUSDT", 1, 1.0),  # outside our span: ignored
            ("2021-01-04", "AAAUSDT", 1, 900.0 * (1 + 1e-12)),
            ("2021-01-04", "OLDUSDT", 2, 850.0),  # only V6
            ("2021-01-04", "BBBUSDT", 3, 800.0),
            ("2021-01-11", "AAAUSDT", 1, 900.0),
        ]
    )
    diff = universe.diff_vs_v6(ours, v6)
    got = {(row.week, row.symbol): row.issue for row in diff.itertuples()}
    assert got == {
        (utc("2021-01-04"), "BBBUSDT"): "rank",
        (utc("2021-01-04"), "NEWUSDT"): "only_ours",
        (utc("2021-01-04"), "OLDUSDT"): "only_v6",
        (utc("2021-01-11"), "AAAUSDT"): "volume",
    }
    only_v6 = diff[diff["issue"] == "only_v6"].iloc[0]
    assert pd.isna(only_v6["our_symbol"]) and only_v6["rank_v6"] == 2.0


def test_diff_vs_v6_maps_an_earlier_life_to_the_ticker_v6_used() -> None:
    ours = _ours([("2021-01-04", "OLDUSDT@20210203", 1, 950.0)])
    v6 = _v6([("2021-01-04", "OLDUSDT", 1, 950.0)])
    assert len(universe.diff_vs_v6(ours, v6)) == 2  # unmapped: two one-sided rows
    assert universe.diff_vs_v6(ours, v6, aliases={"OLDUSDT@20210203": "OLDUSDT"}).empty
    with pytest.raises(universe.SeasonedUniverseError, match="two of our members"):
        two = _ours(
            [("2021-01-04", "OLDUSDT", 1, 990.0), ("2021-01-04", "OLDUSDT@20210203", 2, 950.0)]
        )
        universe.diff_vs_v6(two, v6, aliases={"OLDUSDT@20210203": "OLDUSDT"})


# -- the build script's universe subcommand --------------------------------------------------

REPO = Path(__file__).resolve().parents[3]
CLI_START = utc("2020-10-05")
OLD_SETTLED = utc("2021-02-01 09:00")
OLD_RESUMED = utc("2021-02-10 00:00")
DDD_SETTLED = utc("2021-05-20 09:00")


def load_cli() -> ModuleType:
    path = REPO / "scripts" / "top40v9_build.py"
    spec = importlib.util.spec_from_file_location("top40v9_build_universe_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bars_1h(spans: Mapping[str, tuple[pd.Timestamp, pd.Timestamp, float]]) -> pd.DataFrame:
    """Canonical 1h bars: each symbol trades ``hourly`` quote volume every hour of [first, end)."""

    frames = []
    for symbol, (first, end, hourly) in sorted(spans.items()):
        hours = pd.date_range(first, end, freq="h", inclusive="left", unit="us")
        frames.append(
            pd.DataFrame(
                {
                    "open_time": hours,
                    "symbol": symbol,
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": hourly,
                    "quote_volume": hourly,
                    "trades": np.int64(10),
                    "taker_buy_volume": hourly / 2,
                    "taker_buy_quote_volume": hourly / 2,
                    "source": "monthly",
                }
            )
        )
    frame = pd.concat(frames, ignore_index=True)
    frame["open_time"] = frame["open_time"].astype(TIMESTAMP)
    for column in ("symbol", "source"):
        frame[column] = frame[column].astype(STRING)
    return datasets.validate_frame("bars_1h", frame)


def cli_inputs(
    tmp_path: Path,
    *,
    scheme: str = "later-named-at-resumption",
    candidates: Iterable[str] | None = None,
) -> tuple[Path, str, str]:
    """A canonical directory after ``lives`` (OLDUSDT's two lives named under ``scheme``) and a
    candidates file; returns the directory and the two lives' names, earlier first."""

    earlier, later = LIFE_SCHEMES[scheme]("OLDUSDT", OLD_SETTLED, OLD_RESUMED)
    start, end = utc("2020-06-01"), utc("2021-06-28")
    spans = {
        "AAAUSDT": (start, end, 9_000.0),
        "BBBUSDT": (start, end, 8_000.0),
        "CCCUSDT": (start, end, 7_000.0),
        "DDDUSDT": (start, DDD_SETTLED.floor("h"), 6_000.0),
        "USDCUSDT": (start, end, 90_000.0),
        earlier: (start, OLD_SETTLED.floor("h"), 9_500.0),
        later: (OLD_RESUMED, end, 9_900.0),
    }
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    _bars_1h(spans).to_parquet(canonical / "bars_1h.parquet", index=False)
    _contracts(
        spans, ineligible=["USDCUSDT"], onboard={later: OLD_RESUMED, earlier: start}
    ).to_parquet(canonical / "contracts.parquet", index=False)
    notices = [
        _notice(earlier, utc("2021-01-25 10:00"), OLD_SETTLED),
        _notice("DDDUSDT", utc("2021-05-12 10:00"), DDD_SETTLED),
    ]
    canonical_notices(notices).to_parquet(canonical / "notices.parquet", index=False)
    interval = [OLD_SETTLED.isoformat(), OLD_RESUMED.isoformat()]
    named = earlier if earlier != "OLDUSDT" else later  # the life with an @ name
    settlements = {
        "DDDUSDT": [[DDD_SETTLED.isoformat(), None]],
        "OLDUSDT": [interval],
        named: [interval],
    }
    (canonical / "settlements.json").write_text(json.dumps(settlements))
    tickers = ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT", "OLDUSDT", "USDCUSDT"]
    names = tickers if candidates is None else list(candidates)
    (tmp_path / "candidates.json").write_text(json.dumps({"symbols": names}))
    return canonical, earlier, later


def run_cli(tmp_path: Path, *extra: str, v6: Path | None = None) -> tuple[ModuleType, int]:
    cli = load_cli()
    assert "universe" in cli.COMMANDS
    code = cli.main(
        [
            "universe",
            "--canonical",
            str(tmp_path / "canonical"),
            "--candidates",
            str(tmp_path / "candidates.json"),
            "--start",
            CLI_START.strftime("%Y-%m-%d"),
            "--log",
            str(tmp_path / "universe.log"),
            *(["--v6", str(v6)] if v6 is not None else ["--no-v6"]),
            *extra,
        ]
    )
    return cli, code


def _v6_frame(rows: Sequence[tuple[pd.Timestamp, str, int, float]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=list(universe.V6_MEMBERSHIP_COLUMNS))
    frame["reconstitution_time"] = pd.to_datetime(frame["reconstitution_time"], utc=True).astype(
        "datetime64[ns, UTC]"
    )
    return frame


def test_cli_registry_has_the_universe_subcommand() -> None:
    commands = load_cli().COMMANDS
    summary, add_arguments, handler = commands["universe"]
    assert "Task 8" in summary and callable(add_arguments) and callable(handler)
    assert {"bars", "oracle", "lifecycle", "lives", "funding"} <= set(commands)


@pytest.mark.parametrize("scheme", sorted(LIFE_SCHEMES))
def test_cli_universe_writes_the_membership_and_its_report(tmp_path: Path, scheme: str) -> None:
    canonical, earlier, later = cli_inputs(tmp_path, scheme=scheme)
    december = utc("2020-12-07")
    v6 = tmp_path / "v6.parquet"
    _v6_frame(
        [
            (december, "OLDUSDT", 1, 228_000.0),  # V6 named every life by its ticker
            (december, "AAAUSDT", 2, 216_000.0),
            (december, "BBBUSDT", 3, 192_000.0),
            (december, "EEEUSDT", 4, 1.0),  # never one of ours
        ]
    ).to_parquet(v6)

    _, code = run_cli(tmp_path, v6=v6)

    assert code == 0
    membership = datasets.validate_frame(
        "membership", pd.read_parquet(canonical / "membership.parquet")
    )
    bars_8h = aggregate_8h(pd.read_parquet(canonical / "bars_1h.parquet"))
    contracts = pd.read_parquet(canonical / "contracts.parquet")
    notices = notices_from_frame(pd.read_parquet(canonical / "notices.parquet"))
    weeks = universe.covered_mondays(bars_8h, CLI_START)
    assert weeks[-1] == utc("2021-06-28")
    expected = universe.build_membership(bars_8h, contracts, notices, weeks, rule=POLICY.universe)
    pd.testing.assert_frame_equal(membership, expected)

    assert _members(membership, december)[:3] == [earlier, "AAAUSDT", "BBBUSDT"]
    assert earlier not in _members(membership, utc("2021-02-01"))  # pending its settlement
    assert later not in set(membership["symbol"])  # the new life is still seasoning
    assert "USDCUSDT" not in set(membership["symbol"])
    assert "DDDUSDT" in _members(membership, utc("2021-05-10"))
    assert "DDDUSDT" not in _members(membership, utc("2021-05-17"))

    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["status"] == 0
    assert report["rows"] == len(membership)
    assert report["weeks"]["count"] == len(weeks)
    assert report["incremental"] == {"weeks": len(weeks), "differing_rows": 0, "first": []}
    assert report["candidates"]["outside"] == []
    assert report["lives"] == {"OLDUSDT": sorted([earlier, later])}
    excluded = report["excluded_members"]
    assert [(row["week"][:10], row["symbol"]) for row in excluded["pending_delisting"]] == [
        ("2021-02-01", earlier),
        ("2021-05-17", "DDDUSDT"),
    ]
    assert set(excluded) == {"pending_delisting"}
    assert report["ineligible_contracts"] == ["USDCUSDT"]
    assert report["v6"]["aliases"] == ({earlier: "OLDUSDT"} if earlier != "OLDUSDT" else {})
    assert report["v6"]["weeks_compared"] == 1
    assert report["v6"]["one_sided"] == {
        december.isoformat(): {"only_ours": ["CCCUSDT", "DDDUSDT"], "only_v6": ["EEEUSDT"]}
    }
    assert report["inputs"]["bars_1h.parquet"]["sha256"]
    diff = pd.read_parquet(canonical / "membership_v6_diff.parquet")
    assert sorted(diff["issue"]) == ["only_ours", "only_ours", "only_v6"]


@pytest.mark.parametrize("scheme", sorted(LIFE_SCHEMES))
def test_cli_universe_refuses_a_member_outside_the_candidates(tmp_path: Path, scheme: str) -> None:
    candidates = ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]
    canonical, earlier, _ = cli_inputs(tmp_path, scheme=scheme, candidates=candidates)
    stale = canonical / "membership.parquet"
    stale.write_bytes(b"from an earlier build")

    _, code = run_cli(tmp_path)

    assert code == 3
    assert not stale.exists()
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["status"] == 3
    assert report["candidates"]["outside"] == [earlier]
    assert report["incremental"]["differing_rows"] == 0


def test_cli_universe_fails_closed_when_incremental_differs_from_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical, _, _ = cli_inputs(tmp_path)
    monkeypatch.setattr(universe, "_armed_grid", lambda grid, window: grid)

    _, code = run_cli(tmp_path)

    assert code == 3
    assert not (canonical / "membership.parquet").exists()
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["incremental"]["differing_rows"] > 0
    diff = pd.read_parquet(canonical / "universe_incremental_diff.parquet")
    assert len(diff) == report["incremental"]["differing_rows"]


@pytest.mark.parametrize("scheme", sorted(LIFE_SCHEMES))
def test_cli_universe_refuses_bars_whose_lives_are_not_split(tmp_path: Path, scheme: str) -> None:
    canonical, _, _ = cli_inputs(tmp_path, scheme=scheme)
    bars = pd.read_parquet(canonical / "bars_1h.parquet")
    merged = bars.assign(symbol=bars["symbol"].astype(object).map(life_ticker).astype(STRING))
    merged = merged.sort_values(["symbol", "open_time"], kind="stable", ignore_index=True)
    merged.to_parquet(canonical / "bars_1h.parquet", index=False)

    _, code = run_cli(tmp_path)

    assert code == 2
    assert not (canonical / "membership.parquet").exists()
    assert "run `lives` first" in (tmp_path / "universe.log").read_text()
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["status"] == 2 and "run `lives` first" in report["error"]


@pytest.mark.parametrize(
    "name", ["bars_1h.parquet", "contracts.parquet", "notices.parquet", "settlements.json"]
)
def test_cli_universe_needs_every_input(tmp_path: Path, name: str) -> None:
    """A refused run leaves no earlier output that would read as current, and records itself."""

    canonical, _, _ = cli_inputs(tmp_path)
    _, code = run_cli(tmp_path)
    assert code == 0 and (canonical / "membership.parquet").exists()
    (canonical / "membership_v6_diff.parquet").write_bytes(b"from an earlier build")
    (canonical / name).unlink()

    _, code = run_cli(tmp_path)

    assert code == 2
    assert not (canonical / "membership.parquet").exists()
    assert not (canonical / "membership_v6_diff.parquet").exists()
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["status"] == 2 and report["outputs"] == {}
    assert "missing" in report["error"] and name in report["error"]
    assert report["inputs"][name]["sha256"] is None
    assert report["removed_stale_outputs"] == [
        "membership.parquet",
        "membership_v6_diff.parquet",
        "universe_report.json",
    ]


def test_cli_universe_fails_closed_on_a_look_ahead_through_the_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subcommand gives each Monday's append only the notices announced before it, so a
    pending set that reads a week ahead cannot pass the check."""

    canonical, _, _ = cli_inputs(tmp_path)
    real = universe.pending_at
    monkeypatch.setattr(universe, "pending_at", lambda acting, t: real(acting, t + WEEK))

    _, code = run_cli(tmp_path)

    assert code == 3
    assert not (canonical / "membership.parquet").exists()
    report = json.loads((canonical / "universe_report.json").read_text())
    weeks = {row["week"][:10] for row in report["incremental"]["first"]}
    assert {"2021-01-25", "2021-05-10"} <= weeks


def test_cli_universe_exits_2_when_the_incremental_check_refuses_its_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical, _, _ = cli_inputs(tmp_path)

    def refuse(*args: object, **kwargs: object) -> pd.DataFrame:
        raise universe.SeasonedUniverseError("the contracts table lacks 1 symbol(s) of the bars")

    monkeypatch.setattr(universe, "incremental_equals_full", refuse)

    _, code = run_cli(tmp_path)

    assert code == 2
    assert not (canonical / "membership.parquet").exists()
    assert "incremental check refused" in (tmp_path / "universe.log").read_text()
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["status"] == 2 and "incremental check refused" in report["error"]


def test_cli_universe_accepts_bars_before_onboarding(tmp_path: Path) -> None:
    canonical, _, _ = cli_inputs(tmp_path)
    contracts = pd.read_parquet(canonical / "contracts.parquet")
    late = contracts["symbol"] == "CCCUSDT"
    contracts.loc[late, "onboard_time"] = utc("2021-03-01")
    contracts.to_parquet(canonical / "contracts.parquet", index=False)

    _, code = run_cli(tmp_path)

    assert code == 0
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["incremental"]["differing_rows"] == 0


def test_cli_universe_refuses_contracts_that_lack_a_symbol_of_the_bars(tmp_path: Path) -> None:
    canonical, _, _ = cli_inputs(tmp_path)
    contracts = pd.read_parquet(canonical / "contracts.parquet")
    trimmed = contracts[contracts["symbol"] != "CCCUSDT"].reset_index(drop=True)
    trimmed.to_parquet(canonical / "contracts.parquet", index=False)

    (canonical / "membership.parquet").write_bytes(b"from an earlier build")

    _, code = run_cli(tmp_path)

    assert code == 2
    assert "lacks 1 symbol" in (tmp_path / "universe.log").read_text()
    assert not (canonical / "membership.parquet").exists()
    report = json.loads((canonical / "universe_report.json").read_text())
    assert report["status"] == 2 and "lacks 1 symbol" in report["error"]
    assert report["removed_stale_outputs"] == ["membership.parquet"]
