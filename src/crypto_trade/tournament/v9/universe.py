"""Top-40 V9 point-in-time weekly universe (spec §5 step 6; plan Task 8).

Every Monday 00:00 UTC the universe is re-selected from data strictly before that Monday, and every
team places its book against it. The rule is V6's seasoned membership, forked:

1. **Pool.** Each Monday, contracts are ranked by the median daily quote volume of the complete UTC
   days in the ``trailing_days`` before it. Only eligible contracts rank (``contracts.eligible``,
   ruling R-UNIVERSE-ELIGIBLE-FIRST, as V6): a stablecoin, tokenised gold, a leveraged token or a
   TradFi or index perpetual never takes a pool slot from an eligible contract. A contract enters
   the ranking only when it has onboarded by the Monday, at least ``minimum_completeness`` of those
   days are complete (``required_complete_days``) and the day just before the Monday is one of
   them, so a contract that has stopped trading drops out at once. The pool is the top
   ``persistence_rank``.
2. **Maturity.** The contract's first complete day lies at least ``minimum_history_days`` before
   the Monday.
3. **Persistence.** The contract was in the pool on at least ``persistence_minimum_weeks`` of the
   ``persistence_window_weeks`` Mondays before this one, so one week of promotional volume cannot
   buy membership (RIVER, V4).
4. **Exclusions.** ``exclusions(t)`` removes contracts that may not be held at ``t``: the
   delistings pending at the Monday (``exclusions_for``; it also repeats the ineligible
   classification, which the pool has already applied). They apply *after* persistence: a contract
   excluded for a week keeps its place in the pool, so the exclusion neither breaks its own record
   nor moves anyone else's. And they apply *before* the top ``size`` is taken, so the next contract
   fills the excluded one's rank.
5. **Size.** The top ``size`` by median volume, ties broken by symbol, ranked from 1. A week with
   fewer eligible contracts keeps fewer: a short universe is a truthful statement about the venue,
   and padding it with an unseasoned contract would be a silent look-ahead. The missing slots are
   cash.

**Empty weeks have no rows.** ``membership`` is keyed by ``(week, rank)``, so a Monday without a
member (the 2020 warm-up) is absent from the frame. Consumers read an absent Monday as "no
universe": a cash week.

**Days.** A day is complete when all three 8h buckets of ``bars.aggregate_8h`` traded. Only traded
bars count (``traded_bars_only``): Binance keeps publishing a placeholder bar with zero volume for a
dormant contract, and counting those let ICPUSDT hold membership for six weeks of mid-2022 in which
it did not trade (V6).

**Arming persistence (the V5 lesson).** A Monday's persistence window is the calendar Mondays
before it, ``persistence_window_weeks`` of them. Their pools are computed whether or not the caller
asked for those Mondays: the grid is extended backwards by the window and the extension is
discarded. V5's live append recomputed only the new weeks, and V5's rule exempted any week without a
full window of prior weeks *in the grid it was passed*, so persistence silently never applied to an
appended week.
Here a Monday's membership depends on the data before it and on nothing else: not on where the grid
starts, nor on which other Mondays were requested. ``incremental_equals_full`` checks exactly that,
on the real data: each Monday rebuilt alone from the history before it must equal the full build.
At the start of the data the window's pools are empty, so persistence fails and the 2020 warm-up
weeks are short or empty; nothing is exempt.

**Names are opaque.** The rule never parses a symbol. The canonical tables give each life of a
relisted ticker its own name (rulings R-RELISTED-LIVES, R-LIFE-NAMES), and each life is a contract
like any other: a later life seasons from its own first complete day, never its ticker's history.

**Two kinds of exclusion.** The classification is static, so it applies before ranking, where V6
applied it (the name and metadata filters of ``point_in_time_top40``). Otherwise a liquid
stablecoin would push the 60th eligible contract out of the pool and break its persistence. A
pending delisting is time-varying, so it applies at the Monday, after persistence.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9.bars import BUCKET_HOURS, ORACLE_REL_TOL
from crypto_trade.tournament.v9.datasets import SPECS, STRING, TIMESTAMP, validate_frame
from crypto_trade.tournament.v9.lifecycle import Notice, pending_at
from crypto_trade.tournament.v9.policy import UniverseRule
from crypto_trade.tournament.v9.windows import assert_monday

Exclusions = Callable[[pd.Timestamp], frozenset[str]]

BARS_PER_DAY = 24 // BUCKET_HOURS  # complete 8h buckets in a complete UTC day
MEMBERSHIP_COLUMNS = tuple(column for column, _ in SPECS["membership"].columns)
INCREMENTAL_DIFF_COLUMNS = (
    "week",
    "rank",
    "symbol_full",
    "symbol_incremental",
    "median_quote_volume_full",
    "median_quote_volume_incremental",
)
V6_DIFF_ISSUES = ("only_ours", "only_v6", "rank", "volume")  # by priority, one per row
V6_DIFF_COLUMNS = (
    "week",
    "symbol",
    "issue",
    "our_symbol",
    "rank",
    "rank_v6",
    "median_quote_volume",
    "median_quote_volume_v6",
)
V6_MEMBERSHIP_COLUMNS = ("reconstitution_time", "symbol", "liquidity_rank", "trailing_quote_volume")
_BAR_COLUMNS = ("open_time", "symbol", "quote_volume")
_WEEK = pd.Timedelta(weeks=1)
_DAY = pd.Timedelta(days=1)
_BUCKET = pd.Timedelta(hours=BUCKET_HOURS)


class SeasonedUniverseError(ValueError):
    """Raised when a seasoned-universe request is internally inconsistent."""


# Forked from src/crypto_trade/tournament/v6/universe.py @ 0490bfd7 (required_complete_days L52,
# unchanged).
def required_complete_days(trailing_days: int, minimum_completeness: float) -> int:
    """Expected-bar threshold for the ranking window.

    The pool counts distinct dates on which a contract produced a *full* set of bars, so passing
    ``trailing_days`` itself would demand 100% completeness and drop any contract that saw a single
    venue outage. The completeness fraction is applied here instead.
    """

    if trailing_days < 1:
        raise SeasonedUniverseError("trailing_days must be positive")
    if not 0.0 < minimum_completeness <= 1.0:
        raise SeasonedUniverseError("minimum_completeness must lie in (0, 1]")
    return max(1, math.ceil(minimum_completeness * trailing_days))


# Forked from src/crypto_trade/tournament/v6/universe.py @ 0490bfd7 (traded_bars_only L67,
# unchanged).
def traded_bars_only(bars: pd.DataFrame) -> pd.DataFrame:
    """Drop bars in which nothing actually traded.

    Binance publishes a placeholder bar for a dormant contract: the row exists, the open and close
    carry forward, and ``quote_volume`` is zero. Counting those as observations lets a contract
    that has stopped trading keep its place in the universe on the strength of prices nobody
    transacted at, and the divergence that opens up between a frozen close and a still-moving mark
    is measured in orders of magnitude, not percent. A day that loses a bar to this filter is no
    longer complete, so it stops counting toward completeness.
    """

    if "quote_volume" not in bars.columns:
        raise SeasonedUniverseError("bars must carry quote_volume to identify placeholder bars")
    return bars[pd.to_numeric(bars["quote_volume"], errors="raise") > 0.0]


# Forked from src/crypto_trade/tournament/v6/universe.py @ 0490bfd7 (the checks opening
# seasoned_membership L127-138, unchanged, on a UniverseRule).
def check_rule(rule: UniverseRule) -> None:
    """Raise ``SeasonedUniverseError`` unless ``rule`` is internally consistent."""

    if rule.size < 1:
        raise SeasonedUniverseError("size must be positive")
    if rule.persistence_rank < rule.size:
        raise SeasonedUniverseError("persistence_rank must be at least the membership size")
    if rule.minimum_history_days < 1:
        raise SeasonedUniverseError("minimum_history_days must be positive")
    if rule.persistence_window_weeks < 1:
        raise SeasonedUniverseError("persistence_window_weeks must be positive")
    if not 1 <= rule.persistence_minimum_weeks <= rule.persistence_window_weeks:
        raise SeasonedUniverseError(
            "persistence_minimum_weeks must lie in [1, persistence_window_weeks]"
        )
    required_complete_days(rule.trailing_days, rule.minimum_completeness)


# Forked from src/crypto_trade/tournament/v6/universe.py @ 0490bfd7 (seasoned_membership L103-199:
# a UniverseRule replaces the keyword settings; the pool is forked in from data.py's
# point_in_time_top40 (``_pool``); persistence reads the calendar Mondays before each week from a
# grid armed backwards by the window, instead of exempting the first weeks of the grid it was
# passed; ``exclusions`` apply after persistence and before the top ``size``; maturity counts from
# the first complete day of the traded bars the pool ranks; the columns are V9's ``membership``).
def seasoned_membership(
    bars_8h: pd.DataFrame,
    contracts: pd.DataFrame,
    mondays: Sequence[pd.Timestamp] | pd.DatetimeIndex,
    *,
    rule: UniverseRule,
    exclusions: Exclusions,
    unobserved=None,
) -> pd.DataFrame:
    """The seasoned Top-``rule.size`` of every Monday in ``mondays``, from the data before it.

    ``bars_8h`` are 8h buckets (``bars.aggregate_8h``) with at least ``open_time`` (µs UTC, on the
    00/08/16 boundaries), ``symbol`` and ``quote_volume``, once per symbol and bucket.
    ``contracts`` is the canonical ``contracts`` table, which must list every symbol of the bars.
    ``exclusions(t)`` names the contracts that may not be members at Monday ``t``.

    Returns the canonical ``membership`` frame (``week``, ``symbol``, ``rank``,
    ``median_quote_volume``), sorted by week then rank. A Monday without an eligible contract has
    no rows.
    """

    check_rule(rule)
    weeks = monday_grid(mondays)
    contracts = validate_frame("contracts", contracts)
    bars = _check_bars(bars_8h)
    unknown = sorted(set(bars["symbol"].unique().tolist()) - set(contracts["symbol"].tolist()))
    if unknown:
        raise SeasonedUniverseError(
            f"the contracts table lacks {len(unknown)} symbol(s) of the bars: {unknown[:10]}"
        )
    if weeks.empty:
        return _membership_frame([])

    window = rule.persistence_window_weeks
    armed = _armed_grid(weeks, window)
    if unobserved is not None:
        from .unobserved import pool_dependencies

        pool_dependencies(unobserved, contracts, armed, rule)
    days = _complete_days(bars)
    pools = {monday: _pool(days, contracts, monday, rule) for monday in armed}
    pool_symbols = {monday: frozenset(pool["symbol"]) for monday, pool in pools.items()}
    first_complete = days.groupby("symbol", sort=True)["day"].min()

    rows: list[dict[str, object]] = []
    for week in weeks:
        candidates = pools[week]
        if candidates.empty:
            continue

        matured_on_or_before = week - pd.Timedelta(days=rule.minimum_history_days)
        first = first_complete.reindex(candidates["symbol"])
        candidates = candidates.loc[(first <= matured_on_or_before).to_numpy()]

        prior = [week - _WEEK * lag for lag in range(1, window + 1)]
        appearances = candidates["symbol"].map(
            lambda symbol: sum(symbol in pool_symbols.get(monday, ()) for monday in prior)
        )
        candidates = candidates.loc[(appearances >= rule.persistence_minimum_weeks).to_numpy()]

        excluded = _excluded(exclusions, week)
        candidates = candidates.loc[~candidates["symbol"].isin(excluded).to_numpy()]

        selected = candidates.sort_values(
            ["median_quote_volume", "symbol"], ascending=[False, True], kind="mergesort"
        ).head(rule.size)
        for rank, record in enumerate(selected.itertuples(index=False), start=1):
            rows.append(
                {
                    "week": week,
                    "symbol": record.symbol,
                    "rank": rank,
                    "median_quote_volume": float(record.median_quote_volume),
                }
            )
    return _membership_frame(rows)


def exclusions_for(contracts: pd.DataFrame, notices: Iterable[Notice]) -> Exclusions:
    """``t -> ineligible contracts ∪ pending_at(notices, t)``: the universe's exclusions.

    ``pending_at`` reads the latest revision of each delisting notice announced before ``t``; a
    relisted ticker is eligible again once its old settlement has passed. The ineligible contracts
    are those the canonical ``contracts`` table classifies ineligible (``classification.classify``:
    stablecoins, tokenised gold and other direct non-crypto exposures, leveraged tokens, TradFi and
    index perpetuals). ``seasoned_membership`` already keeps them out of the pool (ruling
    R-UNIVERSE-ELIGIBLE-FIRST); naming them here as well keeps the exclusions complete for any
    other caller.
    """

    contracts = validate_frame("contracts", contracts)
    rejected = contracts.loc[~contracts["eligible"], "symbol"]
    ineligible = frozenset(str(symbol) for symbol in rejected)
    acting = tuple(notices)
    for notice in acting:
        if not isinstance(notice, Notice):
            raise TypeError(f"exclusions_for() takes Notice objects, not {type(notice).__name__}")

    def exclusions(t: pd.Timestamp) -> frozenset[str]:
        return ineligible | pending_at(acting, t)

    return exclusions


def exclusions_known_at(
    contracts: pd.DataFrame, notices: Iterable[Notice]
) -> Callable[[pd.Timestamp], Exclusions]:
    """``week -> exclusions_for(contracts, notices announced before week)``: the exclusions a weekly
    append at ``week`` can build, from the notices it has seen. ``incremental_equals_full`` uses it
    so that a look-ahead through the exclusions shows as a difference."""

    acting = tuple(notices)

    def known_at(week: pd.Timestamp) -> Exclusions:
        return exclusions_for(
            contracts, [notice for notice in acting if notice.announced_at < week]
        )

    return known_at


def build_membership(
    bars_8h: pd.DataFrame,
    contracts: pd.DataFrame,
    notices: Iterable[Notice],
    mondays: Sequence[pd.Timestamp] | pd.DatetimeIndex,
    *,
    rule: UniverseRule,
) -> pd.DataFrame:
    """``seasoned_membership`` under the universe's exclusions: the ineligible classification and
    the delistings pending at each Monday (``exclusions_for``)."""

    return seasoned_membership(
        bars_8h, contracts, mondays, rule=rule, exclusions=exclusions_for(contracts, notices)
    )


def incremental_equals_full(
    bars_8h: pd.DataFrame,
    contracts: pd.DataFrame,
    mondays: Sequence[pd.Timestamp] | pd.DatetimeIndex,
    *,
    rule: UniverseRule,
    exclusions: Exclusions,
    exclusions_as_of: Callable[[pd.Timestamp], Exclusions] | None = None,
) -> pd.DataFrame:
    """Every row in which the full build and the incremental builds disagree; empty is a pass.

    The full build is ``seasoned_membership`` over all of ``mondays`` at once, under
    ``exclusions``. Each incremental build asks for one Monday alone, from what a weekly append at
    that Monday can see:

    - the bars that opened before it;
    - the contracts that had onboarded by it (``onboard_time <= week``, the pool's own onboarding
      rule), and only those contracts' bars;
    - the exclusions ``exclusions_as_of(week)``, when given: built from what was known before the
      Monday (``exclusions_known_at``: the notices announced before it). Without it, both sides
      share ``exclusions``, and the check trusts it not to read past its Monday.

    A rule that needs history its caller did not hand it (V5's persistence), or that reads bars,
    contracts or (with ``exclusions_as_of``) notices past its Monday, differs somewhere.

    Columns are ``INCREMENTAL_DIFF_COLUMNS``, outer-joined on ``(week, rank)``; a side without the
    row holds NaN.
    """

    weeks = monday_grid(mondays)
    contracts = validate_frame("contracts", contracts)
    bars = _check_bars(bars_8h).loc[:, list(_BAR_COLUMNS)]
    full = seasoned_membership(bars, contracts, weeks, rule=rule, exclusions=exclusions)
    opens = bars["open_time"]
    onboard = contracts["onboard_time"]
    pieces = [full.iloc[:0]]
    for week in weeks:
        known = contracts.loc[(onboard <= week).to_numpy()].reset_index(drop=True)
        seen = (opens < week).to_numpy() & bars["symbol"].isin(known["symbol"]).to_numpy()
        pieces.append(
            seasoned_membership(
                bars.loc[seen],
                known,
                weeks[weeks == week],
                rule=rule,
                exclusions=exclusions if exclusions_as_of is None else exclusions_as_of(week),
            )
        )
    return membership_diff(full, pd.concat(pieces, ignore_index=True))


def membership_diff(full: pd.DataFrame, incremental: pd.DataFrame) -> pd.DataFrame:
    """Every ``(week, rank)`` at which two ``membership`` frames differ: a row on one side only, or
    another symbol, or another median volume. Volumes are compared exactly, since both sides run
    the same arithmetic over the same days. Columns are ``INCREMENTAL_DIFF_COLUMNS``, sorted by
    week then rank; a side without the row holds NaN. Empty when the frames are equal."""

    full = validate_frame("membership", full)
    incremental = validate_frame("membership", incremental)
    merged = full.merge(
        incremental,
        on=["week", "rank"],
        how="outer",
        suffixes=("_full", "_incremental"),
        indicator=True,
        sort=True,
    )
    both = (merged["_merge"] == "both").to_numpy()
    symbols = merged["symbol_full"].astype(object).to_numpy()
    same_symbol = symbols == merged["symbol_incremental"].astype(object).to_numpy()
    same_volume = merged["median_quote_volume_full"].to_numpy(dtype=np.float64) == merged[
        "median_quote_volume_incremental"
    ].to_numpy(dtype=np.float64)
    differs = merged.loc[~(both & same_symbol & same_volume), list(INCREMENTAL_DIFF_COLUMNS)]
    return differs.sort_values(["week", "rank"], kind="mergesort").reset_index(drop=True)


def diff_vs_v6(
    ours: pd.DataFrame,
    v6_membership: pd.DataFrame,
    *,
    aliases: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    """Every difference between our membership and V6's over the weeks both cover.

    ``v6_membership`` is V6's frame (``V6_MEMBERSHIP_COLUMNS``). ``aliases`` maps one of our
    symbols to the ticker V6 used for it, for the lives of relisted tickers whose names are not
    their ticker (rulings R-RELISTED-LIVES, R-LIFE-NAMES); the mapping is data, never read off the
    name. Weeks are compared over the span from the later of the two first weeks to the earlier of
    the two last weeks; when either side is empty there is no such span and the diff is empty.

    One row per week and ticker that differs, ``issue`` by priority: ``only_ours`` or ``only_v6``
    (a member on one side only), ``rank`` (both, at different ranks), ``volume`` (both, same rank,
    median volumes beyond a relative ``bars.ORACLE_REL_TOL``). Columns are ``V6_DIFF_COLUMNS``;
    ``our_symbol`` is our name for the ticker (NaN when only V6 holds it). Sorted by week, then
    ticker.
    """

    ours = validate_frame("membership", ours)
    missing = [column for column in V6_MEMBERSHIP_COLUMNS if column not in v6_membership.columns]
    if missing:
        raise SeasonedUniverseError(f"the V6 membership lacks the columns {missing}")
    mapping = dict(aliases or {})
    left = pd.DataFrame(
        {
            "week": ours["week"],
            "symbol": ours["symbol"].astype(object).map(lambda name: mapping.get(name, name)),
            "our_symbol": ours["symbol"].astype(object),
            "rank": ours["rank"].to_numpy(dtype=np.int64),
            "median_quote_volume": ours["median_quote_volume"].to_numpy(dtype=np.float64),
        }
    )
    if left.duplicated(["week", "symbol"]).any():
        raise SeasonedUniverseError("aliases map two of our members of one week to one ticker")
    right = pd.DataFrame(
        {
            "week": _utc_us(v6_membership["reconstitution_time"]),
            "symbol": v6_membership["symbol"].astype(object),
            "rank_v6": v6_membership["liquidity_rank"].to_numpy(dtype=np.int64),
            "median_quote_volume_v6": v6_membership["trailing_quote_volume"].to_numpy(
                dtype=np.float64
            ),
        }
    )
    if right.duplicated(["week", "symbol"]).any():
        raise SeasonedUniverseError("the V6 membership lists a ticker twice in one week")
    if left.empty or right.empty:
        return _v6_diff_frame(pd.DataFrame(columns=list(V6_DIFF_COLUMNS)))
    lo = max(left["week"].min(), right["week"].min())
    hi = min(left["week"].max(), right["week"].max())
    left = left[(left["week"] >= lo) & (left["week"] <= hi)]
    right = right[(right["week"] >= lo) & (right["week"] <= hi)]
    merged = left.merge(right, on=["week", "symbol"], how="outer", indicator=True)

    ours_volume = merged["median_quote_volume"].to_numpy(dtype=np.float64)
    v6_volume = merged["median_quote_volume_v6"].to_numpy(dtype=np.float64)
    with np.errstate(invalid="ignore", divide="ignore"):
        volume_differs = ~np.isclose(ours_volume, v6_volume, rtol=ORACLE_REL_TOL, atol=0.0)
    issue = np.select(
        [
            (merged["_merge"] == "left_only").to_numpy(),
            (merged["_merge"] == "right_only").to_numpy(),
            (merged["rank"] != merged["rank_v6"]).to_numpy(),
            volume_differs,
        ],
        list(V6_DIFF_ISSUES),
        default="",
    )
    merged["issue"] = issue
    differs = merged.loc[issue != "", list(V6_DIFF_COLUMNS)]
    return _v6_diff_frame(differs.sort_values(["week", "symbol"], kind="mergesort"))


# Forked from src/crypto_trade/tournament/v6/universe.py @ 0490bfd7 (membership_shape L202: counts
# every Monday of the grid, so a Monday without members counts as a short one, and lists the short
# weeks).
def membership_shape(
    membership: pd.DataFrame,
    mondays: Sequence[pd.Timestamp] | pd.DatetimeIndex,
    *,
    size: int,
) -> dict[str, object]:
    """Members per Monday of ``mondays``, for the build report and the data notes.

    A universe that is routinely short is a fact about the venue that the charter has to state,
    not something to discover mid-tournament when a breadth floor starts failing.
    """

    weeks = monday_grid(mondays)
    membership = validate_frame("membership", membership)
    counts = membership.groupby("week", sort=True)["symbol"].size()
    counts = counts.reindex(weeks, fill_value=0).astype(np.int64)
    short = counts[counts < size]
    with_members = counts[counts > 0]
    full = counts[counts >= size]
    return {
        "weeks": int(counts.size),
        "first_week": _iso(weeks[0]) if len(weeks) else None,
        "last_week": _iso(weeks[-1]) if len(weeks) else None,
        "first_week_with_members": _iso(with_members.index[0]) if len(with_members) else None,
        "first_full_week": _iso(full.index[0]) if len(full) else None,
        "full_weeks": int(full.size),
        "short_weeks": int(short.size),
        "empty_weeks": int((counts == 0).sum()),
        "members": {
            "min": int(counts.min()) if counts.size else 0,
            "max": int(counts.max()) if counts.size else 0,
            "mean": float(counts.mean()) if counts.size else 0.0,
            "median": float(counts.median()) if counts.size else 0.0,
        },
        "short": {_iso(week): int(count) for week, count in short.items()},
    }


def covered_mondays(bars_8h: pd.DataFrame, start: pd.Timestamp) -> pd.DatetimeIndex:
    """The Mondays from ``start`` whose previous day the bars cover: through the last Monday at or
    before the end of the last bar."""

    bars = _check_bars(bars_8h)
    if bars.empty:
        return pd.DatetimeIndex([], tz="UTC").as_unit("us")
    horizon = bars["open_time"].max() + _BUCKET
    assert_monday(start)
    count = (horizon - start) // _WEEK + 1
    return pd.date_range(start, periods=max(0, count), freq="7D", unit="us")


def monday_grid(mondays: Sequence[pd.Timestamp] | pd.DatetimeIndex) -> pd.DatetimeIndex:
    """``mondays`` as a sorted µs UTC index; each must be a Monday 00:00 UTC, and none repeats."""

    index = pd.DatetimeIndex(list(mondays)) if not isinstance(mondays, pd.Index) else mondays
    if len(index) == 0:
        return pd.DatetimeIndex([], tz="UTC").as_unit("us")
    for monday in index:
        assert_monday(monday)
    if index.has_duplicates:
        raise SeasonedUniverseError("a Monday is listed twice")
    return pd.DatetimeIndex(index).tz_convert("UTC").as_unit("us").sort_values()


# --- the pool ------------------------------------------------------------------------------------


def _armed_grid(weeks: pd.DatetimeIndex, window: int) -> pd.DatetimeIndex:
    """``weeks`` and the ``window`` Mondays before each: every pool persistence reads (V5 lesson).

    The extension is computed and then discarded: ``seasoned_membership`` emits rows for ``weeks``
    only.
    """

    armed = weeks
    for lag in range(1, window + 1):
        armed = armed.union(weeks - _WEEK * lag)
    return armed.sort_values()


def _check_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """``bars`` if they are 8h buckets the rule can read; else ``SeasonedUniverseError``."""

    missing = [column for column in _BAR_COLUMNS if column not in bars.columns]
    if missing:
        raise SeasonedUniverseError(f"bars lack the columns {missing}")
    dtype = bars["open_time"].dtype
    if not (isinstance(dtype, pd.DatetimeTZDtype) and dtype == TIMESTAMP):
        raise SeasonedUniverseError(f"bars open_time is {dtype}, needs {TIMESTAMP}")
    if bars["symbol"].isna().any() or bars["open_time"].isna().any():
        raise SeasonedUniverseError("a bar has no symbol or no open_time")
    if bars.empty:
        return bars
    stamps = pd.DatetimeIndex(bars["open_time"]).asi8
    if (stamps % (_BUCKET // pd.Timedelta(microseconds=1))).any():
        raise SeasonedUniverseError("a bar opens off the 00/08/16 UTC bucket boundaries")
    if bars.duplicated(["symbol", "open_time"]).any():
        raise SeasonedUniverseError("a symbol has two bars at one open_time")
    return bars


def _complete_days(bars: pd.DataFrame) -> pd.DataFrame:
    """``symbol``, ``day`` and ``quote_volume`` of each complete day, one whose 8h buckets all
    traded."""

    traded = traded_bars_only(bars.loc[:, list(_BAR_COLUMNS)])
    frame = pd.DataFrame(
        {
            "symbol": traded["symbol"].astype(object).to_numpy(),
            "day": traded["open_time"].dt.floor("D").to_numpy(),
            "quote_volume": traded["quote_volume"].to_numpy(dtype=np.float64),
        }
    )
    stats = frame.groupby(["symbol", "day"], sort=True)["quote_volume"].agg(["sum", "size"])
    complete = stats[stats["size"] == BARS_PER_DAY]
    days = complete.reset_index().rename(columns={"sum": "quote_volume"})
    days["day"] = pd.to_datetime(days["day"], utc=True).astype(TIMESTAMP)
    return days.loc[:, ["symbol", "day", "quote_volume"]]


# Forked from src/crypto_trade/tournament/data.py @ 0490bfd7 (point_in_time_top40 L88-200, for one
# Monday: the name filter and the contract-metadata filters become ``contracts.eligible``, applied
# before ranking (ruling R-UNIVERSE-ELIGIBLE-FIRST), plus onboarding by the Monday; the daily table
# counts traded 8h buckets; ``trailing_quote_volume`` is ``median_quote_volume``).
def _pool(
    days: pd.DataFrame, contracts: pd.DataFrame, monday: pd.Timestamp, rule: UniverseRule
) -> pd.DataFrame:
    """The top ``rule.persistence_rank`` eligible contracts at ``monday`` by trailing median daily
    quote volume: ``symbol`` and ``median_quote_volume``, best first, ties by symbol."""

    start = monday - pd.Timedelta(days=rule.trailing_days)
    history = days[(days["day"] >= start) & (days["day"] < monday)]
    if history.empty:
        return pd.DataFrame({"symbol": pd.Series(dtype=object), "median_quote_volume": []})
    stats = history.groupby("symbol", sort=True).agg(
        median_quote_volume=("quote_volume", "median"),
        complete_days=("day", "size"),
        last_day=("day", "max"),
    )
    table = contracts.set_index(contracts["symbol"].astype(object))
    onboarded = (table["onboard_time"].reindex(stats.index) <= monday).to_numpy(dtype=bool)
    classified = table["eligible"].reindex(stats.index, fill_value=False).to_numpy(dtype=bool)
    required = required_complete_days(rule.trailing_days, rule.minimum_completeness)
    eligible = stats[
        (stats["complete_days"] >= required).to_numpy()
        & (stats["last_day"] == monday - _DAY).to_numpy()
        & onboarded
        & classified
    ]
    ranked = (
        eligible.reset_index()
        .sort_values(["median_quote_volume", "symbol"], ascending=[False, True], kind="mergesort")
        .head(rule.persistence_rank)
    )
    return ranked.loc[:, ["symbol", "median_quote_volume"]].reset_index(drop=True)


def _excluded(exclusions: Exclusions, week: pd.Timestamp) -> frozenset[str]:
    excluded = exclusions(week)
    if not isinstance(excluded, frozenset | set) or not all(
        isinstance(symbol, str) for symbol in excluded
    ):
        raise SeasonedUniverseError(
            f"exclusions({week}) must return a set of symbols, not {type(excluded).__name__}"
        )
    return frozenset(excluded)


def _membership_frame(rows: Sequence[Mapping[str, object]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=list(MEMBERSHIP_COLUMNS))
    frame["week"] = pd.to_datetime(frame["week"], utc=True).astype(TIMESTAMP)
    frame["symbol"] = frame["symbol"].astype(STRING)
    frame["rank"] = frame["rank"].astype(np.int64)
    frame["median_quote_volume"] = frame["median_quote_volume"].astype(np.float64)
    return validate_frame("membership", frame.reset_index(drop=True))


def _v6_diff_frame(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.reset_index(drop=True).loc[:, list(V6_DIFF_COLUMNS)]
    frame["week"] = pd.to_datetime(frame["week"], utc=True).astype(TIMESTAMP)
    for column in ("symbol", "issue", "our_symbol"):
        frame[column] = frame[column].astype(STRING)
    for column in ("rank", "rank_v6", "median_quote_volume", "median_quote_volume_v6"):
        frame[column] = pd.to_numeric(frame[column]).astype(np.float64)
    return frame


def _utc_us(values: pd.Series) -> pd.Series:
    times = pd.DatetimeIndex(pd.to_datetime(values, utc=True))
    try:
        return pd.Series(times.as_unit("us", round_ok=False), index=values.index)
    except ValueError as error:
        raise SeasonedUniverseError("a V6 reconstitution time has sub-µs precision") from error


def _iso(value: pd.Timestamp) -> str:
    return pd.Timestamp(value).isoformat()


__all__ = [
    "BARS_PER_DAY",
    "INCREMENTAL_DIFF_COLUMNS",
    "MEMBERSHIP_COLUMNS",
    "V6_DIFF_COLUMNS",
    "V6_DIFF_ISSUES",
    "V6_MEMBERSHIP_COLUMNS",
    "Exclusions",
    "SeasonedUniverseError",
    "build_membership",
    "check_rule",
    "covered_mondays",
    "diff_vs_v6",
    "exclusions_for",
    "exclusions_known_at",
    "incremental_equals_full",
    "membership_diff",
    "membership_shape",
    "monday_grid",
    "required_complete_days",
    "seasoned_membership",
    "traded_bars_only",
]
