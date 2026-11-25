"""Top-40 V8 metrics: the scorecard of one engine run (spec §9; plan Task 14).

A summary reads a ``SimResult``, the books that produced it and, for the no-stop counterfactual,
the market the run traded on (required for IS and the holdout, so a scored run's counterfactual is
never silently missing). The deflated Sharpe needs the witnessed trial count, which a run does not
know: ``deflated_sharpe`` computes it, and the caller files it in the 1x summary as ``"dsr"``.
Conventions, fixed here once:

- Daily returns are the engine's: indexed by UTC day start, ``r_d = E(d + 1) / E(d) - 1``. They
  are finite and never below -1; anything else is a bug upstream and is refused.
- Sharpe is ``mean / std(ddof=1) * sqrt(365)``, and 0.0 with fewer than two days or no
  dispersion. "No dispersion" means a deviation at or below 1e-15: a constant series has a float
  deviation near 1e-19, not 0, and would otherwise report a Sharpe near 1e17. The statistics fork
  uses the same floor, so ``sharpe`` and ``statistics.sharpe_ratio`` always agree.
- Max drawdown is a positive fraction measured from the starting equity: a first-day loss is a
  drawdown.
- A number a run leaves undefined (a Sortino without a losing day, a Calmar without a drawdown, a
  stop statistic without a stop) is ``None``: summaries go into strict-JSON journal payloads
  (ruling R-JOURNAL-NAN), which refuse NaN.

Every number here is reported; only ``scoring`` decides what ranks.
"""

from __future__ import annotations

import dataclasses
import math
from collections import defaultdict
from collections.abc import Sequence

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8 import statistics
from crypto_trade.tournament.v8.engine import SimResult, WeekBook
from crypto_trade.tournament.v8.market import MarketData
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.regimes import regime_cells
from crypto_trade.tournament.v8.windows import Stage, fold_bounds, stage_bounds

DAYS = POLICY.scoring.annualisation_days
STOP_REASONS = ("stop", "stop_gap")
SEALED_TRIALS = 1
"""The trial count of a sealed look (V6 ``gates.SEALED_TRIAL_COUNT``): see ``deflated_sharpe``."""

_ZERO_DEVIATION = 1e-15  # numerical, not a policy number: see the module docstring
_HOUR = pd.Timedelta(hours=1)
_SCORED_STAGES = (Stage.IS, Stage.HOLDOUT)


# --------------------------------------------------------------------------------------------------
# return statistics


def sharpe(daily: pd.Series, *, days: int = DAYS) -> float:
    """``mean / std(ddof=1) * sqrt(days)``; 0.0 with fewer than two days or no dispersion."""

    values = _returns(daily)
    if values.size < 2:
        return 0.0
    deviation = float(values.std(ddof=1))
    if deviation <= _ZERO_DEVIATION:
        return 0.0
    ratio = float(values.mean()) / deviation
    return ratio * math.sqrt(days)


def max_drawdown(daily: pd.Series) -> float:
    """The largest fall from a running peak, as a positive fraction, starting from equity 1."""

    values = _returns(daily)
    if values.size == 0:
        return 0.0
    equity = np.concatenate(([1.0], np.cumprod(1.0 + values)))
    return float(np.max(1.0 - equity / np.maximum.accumulate(equity)))


def cagr(daily: pd.Series, *, days: int = DAYS) -> float:
    """Compound annual growth: ``prod(1 + r) ** (days / n) - 1``; -1.0 after a ruin, 0.0 for no
    days, and ``inf`` when the compounding overflows a float (a gain only a run of a day or two
    could show)."""

    values = _returns(daily)
    if values.size == 0:
        return 0.0
    growth = float(np.prod(1.0 + values))
    if growth <= 0.0:
        return -1.0
    try:
        return growth ** (days / values.size) - 1.0
    except OverflowError:
        return math.inf


def fold_sharpes(
    daily: pd.Series, folds: Sequence[tuple[pd.Timestamp, pd.Timestamp]]
) -> list[float]:
    """The Sharpe of the days of each ``[start, end)`` fold (0.0 for a fold with under 2 days)."""

    index = _day_index(daily)
    return [sharpe(daily.loc[(index >= start) & (index < end)]) for start, end in folds]


def positive_folds(sharpes: Sequence[float]) -> int:
    """How many fold Sharpes are strictly positive: a flat fold is not a positive one."""

    return sum(1 for value in sharpes if value > 0.0)


def deflated_sharpe(
    daily_1x: pd.Series, *, trial_count: int, trial_sharpe_dispersion: float
) -> dict:
    """Deflated Sharpe priced against search, with disclosed assumptions.

    - ``trial_count`` is the witnessed count of evaluations, floored at one; the official count
      is a lower bound on total exploratory searches;
    - ``trial_sharpe_dispersion`` is the annualised standard deviation of the team's trial Sharpes,
      converted to per-day variance with ``statistics.annualised_to_period_variance``;
    - an individual historical-validation estimate uses ``trial_count=SEALED_TRIALS`` and
      dispersion 0.0: this is an individual-candidate statistic and does not adjust selection
      across the field.

    Returns ``statistics.DeflatedSharpe.as_dict()`` plus the dispersion given, all strict JSON. The
    caller files it in the 1x summary as ``summary["dsr"]``; ``scoring.score`` reads its
    ``probability`` and checks it was computed on that summary's own returns.
    """

    if isinstance(trial_count, bool) or not isinstance(trial_count, int) or trial_count < 0:
        raise ValueError(f"trial_count must be a count, got {trial_count!r}")
    dispersion = float(trial_sharpe_dispersion)
    if not (math.isfinite(dispersion) and dispersion >= 0.0):
        raise ValueError(f"trial_sharpe_dispersion must be finite and >= 0, got {dispersion!r}")
    _returns(daily_1x)
    deflated = statistics.deflated_sharpe_ratio(
        daily_1x,
        trial_count=max(trial_count, 1),
        trial_sharpe_variance=statistics.annualised_to_period_variance(dispersion),
    )
    return {**deflated.as_dict(), "trial_sharpe_dispersion": dispersion}


# --------------------------------------------------------------------------------------------------
# stop statistics


def stop_statistics(
    res: SimResult, books: Sequence[WeekBook], *, market: MarketData | None = None
) -> dict:
    """What the stops did, per position-week: one row of ``res.weekly_positions``, a symbol held
    right after one rebalance, with the stop that rebalance set.

    A position-week's **stop exit** is its first stop fill and every later fill of the same
    position-week. A stop sells the whole holding; when the participation cap clips that order,
    the engine works the remainder as a pending sale (or a further stop fill) in the hours after,
    and those fills finish the same exit. Fills before the first stop (a rebalance remainder sold
    as pending, say) are not part of it. "Later" is the order the engine recorded the fills, not
    their timestamps: an entry-bar stop shares its hour stamp with the rebalance fill before it.

    - ``positions`` and ``stopped``: position-weeks, and those with a stop exit;
    - ``hit_rate``: ``stopped / positions``;
    - ``gap_share``: the share of stopped positions whose first stop fill was a gap (the bar opened
      through the stop);
    - ``mean_loss_at_stop``: the mean adverse move from the week's entry price to the
      quantity-weighted price of the stop exit, as a positive fraction of the entry price;
    - ``mean_hours_to_stop``: the mean time from the rebalance to the first stop fill (a 1h stop
      fill is stamped at its bar's start, so a stop on the entry bar is 0 hours);
    - ``stopped_pnl``: the price P&L of the stop exits' quantities from entry to their fills;
    - ``counterfactual_no_stop_pnl``: the same quantities held instead to the week end (the next
      rebalance, or the end of the run) and valued at the last traded close before it. It needs
      the ``market`` the run traded on, which must cover the run, and is ``None`` without one.
      Both P&Ls are in account currency, before costs and funding;
    - ``cash_drag``: the mean fraction of equity left idle, time-weighted over the run. A week
      starts with ``1 - sum(|weight at entry|)`` idle (unfilled increases, cash weeks); every later
      exit (stop, delisting, termination, pending sale) idles its share of that weight from its
      fill to the week end. Weights are taken at entry: drift is ignored.

    The run must start at a rebalance (every stage run does), so every position's entry is in
    ``res.weekly_positions``.
    """

    weeks = _Weeks.of(res, books)
    if market is not None:
        _check_coverage(market, weeks)
    rows = _position_rows(res.weekly_positions)
    fills = res.fills
    stopped: dict[tuple[pd.Timestamp, str], _Stopped] = {}
    for time, symbol, quantity, price, reason in zip(
        fills["time"],
        fills["symbol"],
        fills["quantity"],
        fills["price"],
        fills["reason"],
        strict=True,
    ):
        week = weeks.starts[weeks.position(time)]
        key = (week, symbol)
        entry = stopped.get(key)
        if entry is None:
            if reason not in STOP_REASONS:
                continue  # no stop yet in this position-week: not part of a stop exit
            if key not in rows:
                raise ValueError(f"a {reason} fill of {symbol} at {time} has no position in {week}")
            entry = stopped[key] = _Stopped(time, reason)
        entry.quantity -= float(quantity)  # the exit's quantity, signed like the position
        entry.value -= float(quantity) * float(price)

    count = len(stopped)
    losses, hours, pnl, held = [], [], 0.0, 0.0
    for (week, symbol), entry in stopped.items():
        position = rows[(week, symbol)]
        side = 1.0 if position.quantity > 0.0 else -1.0
        exit_price = entry.value / entry.quantity
        losses.append(side * (position.entry_price - exit_price) / position.entry_price)
        hours.append((entry.first_time - week) / _HOUR)
        pnl += entry.value - entry.quantity * position.entry_price
        if market is not None:
            close = _week_end_close(market, symbol, weeks.end_of(week))
            held += entry.quantity * (close - position.entry_price)

    if count == 0:
        counterfactual: float | None = 0.0
    else:
        counterfactual = None if market is None else held
    gaps = sum(1 for entry in stopped.values() if entry.first_reason == "stop_gap")
    return {
        "positions": len(rows),
        "stopped": count,
        "hit_rate": count / len(rows) if rows else None,
        "gap_share": gaps / count if count else None,
        "mean_loss_at_stop": float(np.mean(losses)) if count else None,
        "mean_hours_to_stop": float(np.mean(hours)) if count else None,
        "stopped_pnl": pnl,
        "counterfactual_no_stop_pnl": counterfactual,
        "cash_drag": _idle_fraction(res, weeks, rows),
    }


# --------------------------------------------------------------------------------------------------
# the summary


def summary(
    res: SimResult,
    books: Sequence[WeekBook],
    *,
    stage: Stage,
    regimes: pd.Series | None,
    market: MarketData | None = None,
) -> dict:
    """The scorecard of one run: strict-JSON values (``None`` where a number is undefined).

    - ``sharpe``, ``sortino``, ``calmar``, ``cagr``, ``vol`` (annualised), ``max_dd``;
    - ``fold_sharpes``, ``fold_days``, ``positive_folds`` over the stage's folds (IS and holdout;
      other stages have none). A partial run (the kit's one-fold eval) is summarised as it is:
      ``fold_days`` shows which folds it covers, and ``scoring`` refuses to score it;
    - ``turnover``: annualised one-way turnover, half of every fill's notional over the equity at
      the start of its hour (the run's first hour has no earlier mark: its fills use its own
      closing mark), times 365 over the run's days;
    - ``cost_drag``: every fill's cost over the same equity, annualised the same way;
    - ``breadth``: positions held right after each rebalance, averaged over the decisions (a
      cash week counts 0);
    - ``effective_contributors``: the inverse Herfindahl of the per-symbol |P&L| (fills, costs
      and funding, with positions still open at the end counted at their last entry price);
    - ``long_share``: the long share of the gross weight at entry over all position-weeks;
    - ``weeks``, ``invalid_weeks``, ``invalid_fraction``: the decisions inside the run and how
      many were cash weeks (invalid, error or timeout);
    - ``delisting_events`` (distinct delisting notices that hit a held position),
      ``no_notice_events`` and ``residual_events`` (the engine's two incident kinds);
    - ``ruined``, ``regime_cells`` (``None`` without labels) and ``stops``
      (``stop_statistics``).

    For IS and the holdout every day of the run must lie inside the stage, and ``market`` is
    required, so a scored run's no-stop counterfactual can never be silently ``None``. A market,
    when given, must cover every hour of the run. A DSR is not part of a summary (it needs the
    witnessed trial count): see ``deflated_sharpe``.
    """

    stage = Stage(stage)
    if stage in _SCORED_STAGES and market is None:
        raise ValueError(
            f"a {stage.value} summary needs the market the run traded on, for the no-stop "
            "counterfactual"
        )
    daily = res.daily_returns
    values = _returns(daily)
    folds = _stage_folds(stage, daily)
    weeks = _Weeks.of(res, books)
    index = _day_index(daily)

    growth = cagr(daily)
    drawdown = max_drawdown(daily)
    fold_values = fold_sharpes(daily, folds)
    turnover, cost_drag = _trading(res)
    # Causal fill boundaries include a synthetic initial cash interval. It is not a decision,
    # and must never change the scored number of Mondays, invalid fraction or mean breadth.
    decisions = [book for book in books if weeks.start <= book.decision_time < weeks.end]
    if not decisions:
        raise ValueError("the summary window contains no decision cutoffs")
    invalid = sum(1 for book in decisions if book.status != "valid")
    counts = res.weekly_positions.groupby("week").size()
    events = res.events
    delistings = events.loc[events["kind"] == "delisting"]
    notices = {
        (symbol, detail.split(":", 1)[0])
        for symbol, detail in zip(delistings["symbol"], delistings["detail"], strict=True)
    }
    weights = res.weekly_positions["weight_at_entry"].to_numpy(dtype=np.float64)
    gross = float(np.abs(weights).sum())
    finite_growth = math.isfinite(growth)
    return {
        "stage": stage.value,
        "cost_multiplier": float(res.cost_multiplier),
        "days": int(values.size),
        "sharpe": sharpe(daily),
        "sortino": _sortino(values),
        "calmar": growth / drawdown if drawdown > 0.0 and finite_growth else None,
        "cagr": growth if finite_growth else None,
        "vol": float(values.std(ddof=1)) * math.sqrt(DAYS) if values.size >= 2 else None,
        "max_dd": drawdown,
        "fold_sharpes": fold_values,
        "fold_days": [int(((index >= lo) & (index < hi)).sum()) for lo, hi in folds],
        "positive_folds": positive_folds(fold_values) if folds else None,
        "turnover": turnover,
        "cost_drag": cost_drag,
        "breadth": float(
            np.mean(
                [
                    int(
                        counts.get(
                            res.execution_schedule.get(book.decision_time, book.decision_time), 0
                        )
                    )
                    for book in decisions
                ]
            )
        ),
        "effective_contributors": _effective_contributors(res),
        "long_share": float(weights[weights > 0.0].sum()) / gross if gross > 0.0 else None,
        "weeks": len(decisions),
        "invalid_weeks": invalid,
        "invalid_fraction": invalid / len(decisions),
        "delisting_events": len(notices),
        "no_notice_events": int((events["kind"] == "SETTLEMENT_WITHOUT_NOTICE").sum()),
        "residual_events": int((events["kind"] == "DELIVERY_RESIDUAL_POSITION").sum()),
        "ruined": bool(res.final_state.ruined),
        "regime_cells": None if regimes is None else regime_cells(daily, regimes),
        "stops": stop_statistics(res, books, market=market),
    }


# --------------------------------------------------------------------------------------------------
# helpers


@dataclasses.dataclass
class _Stopped:
    """The stop exit of one position-week: its first stop fill and every later fill."""

    first_time: pd.Timestamp  # of the first stop fill
    first_reason: str  # of the first stop fill: "stop" or "stop_gap"
    quantity: float = 0.0  # the exit's quantity, signed like the position
    value: float = 0.0  # sum of quantity * price over the exit's fills, same sign


@dataclasses.dataclass(frozen=True)
class _Row:
    quantity: float
    entry_price: float
    weight: float


@dataclasses.dataclass(frozen=True)
class _Weeks:
    """The decisions inside a run: week ``i`` is ``[starts[i], ends[i])``, ending at the next
    decision or at the end of the run."""

    start: pd.Timestamp
    end: pd.Timestamp
    starts: pd.DatetimeIndex
    ends: pd.DatetimeIndex
    books: tuple[WeekBook, ...]

    @classmethod
    def of(cls, res: SimResult, books: Sequence[WeekBook]) -> _Weeks:
        marks = res.hourly_equity
        if marks.empty:
            raise ValueError("the run has no hourly equity marks")
        start, end = marks.index[0] - _HOUR, marks.index[-1]
        if res.execution_schedule:
            books = [
                dataclasses.replace(book, decision_time=when)
                for book in books
                if (when := res.execution_schedule.get(book.decision_time)) is not None
            ]
        inside = sorted(
            (book for book in books if start <= book.decision_time < end),
            key=lambda book: book.decision_time,
        )
        # A rejected book still executes a capped liquidation and can leave real exposure.
        # Synthetic initial cash is not an executed book and cannot authorize a position.
        known = {book.decision_time for book in inside}
        if res.execution_schedule and (not inside or inside[0].decision_time > start):
            inside.insert(0, WeekBook(start, "invalid", None, "initial cash before execution"))
        times = [book.decision_time for book in inside]
        if len(set(times)) != len(times):
            raise ValueError("two books share a decision time inside the run")
        if not times or times[0] != start:
            raise ValueError(
                f"the run starts at {start} but its first book is at "
                f"{times[0] if times else 'no time'}: a summary needs a run that starts at a "
                "rebalance, so every position's entry is in the run"
            )
        for week in pd.unique(res.weekly_positions["week"]):
            if pd.Timestamp(week) not in known:
                raise ValueError(
                    f"the run holds positions from {week}, a week with no book for an executed "
                    f"rebalance"
                )
        starts = pd.DatetimeIndex(times)
        ends = starts[1:].append(pd.DatetimeIndex([end]))
        return cls(start, end, starts, ends, tuple(inside))

    def position(self, time: pd.Timestamp) -> int:
        """The index of the week ``time`` falls in."""

        i = int(self.starts.searchsorted(time, side="right")) - 1
        if i < 0:
            raise ValueError(f"{time} is before the run's first rebalance at {self.start}")
        return i

    def end_of(self, week: pd.Timestamp) -> pd.Timestamp:
        return self.ends[self.starts.get_loc(week)]


def _position_rows(positions: pd.DataFrame) -> dict[tuple[pd.Timestamp, str], _Row]:
    rows: dict[tuple[pd.Timestamp, str], _Row] = {}
    for week, symbol, quantity, entry, weight in zip(
        positions["week"],
        positions["symbol"],
        positions["quantity"],
        positions["entry_price"],
        positions["weight_at_entry"],
        strict=True,
    ):
        key = (pd.Timestamp(week), symbol)
        if key in rows:
            raise ValueError(f"{symbol} appears twice in the positions of week {week}")
        rows[key] = _Row(float(quantity), float(entry), float(weight))
    return rows


def _idle_fraction(
    res: SimResult, weeks: _Weeks, rows: dict[tuple[pd.Timestamp, str], _Row]
) -> float:
    """The time-weighted mean idle fraction of equity; see ``stop_statistics``."""

    held = dict.fromkeys(weeks.starts, 0.0)
    for (week, _symbol), row in rows.items():
        held[week] += abs(row.weight)
    idle = sum(
        (1.0 - held[week]) * ((end - week) / _HOUR)
        for week, end in zip(weeks.starts, weeks.ends, strict=True)
    )
    fills = res.fills
    # Everything traded at a rebalance precedes its snapshot: the rebalance trades, and the
    # delisting closes executed at that open (deferred closes, delisted reductions). Every other
    # fill is an exit after the snapshot, including a stop on the entry bar.
    before = (fills["reason"] == "rebalance") | (
        (fills["reason"] == "delisting_1h") & fills["time"].isin(weeks.starts)
    )
    later = fills.loc[~before]
    for time, symbol, quantity in zip(
        later["time"], later["symbol"], later["quantity"], strict=True
    ):
        i = weeks.position(time)
        week, end = weeks.starts[i], weeks.ends[i]
        row = rows.get((week, symbol))
        if row is None:
            raise ValueError(f"an exit of {symbol} at {time} has no position in week {week}")
        share = abs(row.weight) * abs(float(quantity)) / abs(row.quantity)
        idle += share * max((end - time) / _HOUR, 0.0)
    return idle / ((weeks.end - weeks.start) / _HOUR)


def _check_coverage(market: MarketData, weeks: _Weeks) -> None:
    """Refuse a market that does not hold every hour of the run."""

    if market.hours[0] > weeks.start or market.hours[-1] < weeks.end - _HOUR:
        raise ValueError(
            f"the market ({market.hours[0]} .. {market.hours[-1]}) does not cover the run "
            f"({weeks.start} .. {weeks.end - _HOUR})"
        )


def _week_end_close(market: MarketData, symbol: str, week_end: pd.Timestamp) -> float:
    """The last traded close of ``symbol`` in the hour before ``week_end``, or before that."""

    last = int(market.hours.searchsorted(week_end, side="left")) - 1
    if last < 0 or market.hours[last] != week_end - _HOUR:
        raise ValueError(
            f"the market ({market.hours[0]} .. {market.hours[-1]}) does not cover the week "
            f"ending {week_end}"
        )
    close = market.last_traded_close(last, market.symbol_index(symbol))
    if close is None:
        raise ValueError(f"{symbol} has no traded bar before {week_end}")
    return close


def _trading(res: SimResult) -> tuple[float, float]:
    """Annualised one-way turnover and cost drag; see ``summary``."""

    fills = res.fills
    marks = res.hourly_equity
    if fills.empty:
        return 0.0, 0.0
    hours = pd.DatetimeIndex(fills["time"]).floor("h")
    # the mark at a fill's hour start (the end of the hour before); the run's first hour has
    # none, and uses its own closing mark
    at = np.maximum(marks.index.searchsorted(hours, side="right") - 1, 0)
    reference = marks.to_numpy(dtype=np.float64)[at]
    positive = reference > 0.0  # only a run ruined in its first hour has no positive mark
    notional = fills["notional"].to_numpy(dtype=np.float64)
    cost = fills["cost"].to_numpy(dtype=np.float64)
    per_year = DAYS / (len(marks) / 24.0)
    turnover = 0.5 * float(np.sum(notional[positive] / reference[positive])) * per_year
    cost_drag = float(np.sum(cost[positive] / reference[positive])) * per_year
    return turnover, cost_drag


def _effective_contributors(res: SimResult) -> float:
    """Inverse Herfindahl of the per-symbol |P&L|; 0.0 for a run with no P&L at all.

    P&L per symbol is every fill's cash flow (``-quantity * price - cost``) and funding, plus the
    positions still open at the end at their last entry price, which closes the account: a
    position resized at its last rebalance is marked at that rebalance's price.
    """

    pnl: dict[str, float] = defaultdict(float)
    fills = res.fills
    for symbol, quantity, price, cost in zip(
        fills["symbol"], fills["quantity"], fills["price"], fills["cost"], strict=True
    ):
        pnl[symbol] -= float(quantity) * float(price) + float(cost)
    funding = res.funding
    for symbol, amount in zip(funding["symbol"], funding["amount"], strict=True):
        pnl[symbol] += float(amount)
    for symbol, holding in res.final_state.holdings.items():
        pnl[symbol] += holding.quantity * holding.entry_price
    magnitude = np.abs(np.fromiter(pnl.values(), dtype=np.float64, count=len(pnl)))
    total = float(magnitude.sum())
    if total <= 0.0:
        return 0.0
    return float(1.0 / np.sum((magnitude / total) ** 2))


def _sortino(values: np.ndarray) -> float | None:
    """``mean / sqrt(mean(min(r, 0)^2)) * sqrt(365)``; ``None`` without a losing day."""

    if values.size < 2:
        return None
    downside = math.sqrt(float(np.mean(np.minimum(values, 0.0) ** 2)))
    if downside <= _ZERO_DEVIATION:
        return None
    return float(values.mean()) / downside * math.sqrt(DAYS)


def _stage_folds(stage: Stage, daily: pd.Series) -> tuple[tuple[pd.Timestamp, pd.Timestamp], ...]:
    """The stage's folds; for IS and the holdout, every day must lie inside the stage."""

    if stage not in _SCORED_STAGES:
        return ()
    lo, hi = stage_bounds(stage)
    index = _day_index(daily)
    if len(index) and (index[0] < lo or index[-1] >= hi):
        raise ValueError(
            f"the run's days {index[0].date()} .. {index[-1].date()} are not inside the "
            f"{stage.value} stage [{lo.date()}, {hi.date()})"
        )
    return fold_bounds(stage)


def _returns(daily: pd.Series) -> np.ndarray:
    values = np.asarray(daily, dtype=np.float64)
    if values.ndim != 1:
        raise ValueError("daily returns must be one-dimensional")
    if not np.isfinite(values).all():
        raise ValueError("every daily return must be finite")
    if (values < -1.0).any():
        raise ValueError("a daily return below -100% cannot come from an engine run")
    return values


def _day_index(daily: pd.Series) -> pd.DatetimeIndex:
    index = daily.index
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None:
        raise ValueError("daily returns must be indexed by tz-aware UTC days")
    if not index.is_monotonic_increasing:
        raise ValueError("daily returns must be in day order")
    return index


__all__ = [
    "DAYS",
    "SEALED_TRIALS",
    "STOP_REASONS",
    "cagr",
    "deflated_sharpe",
    "fold_sharpes",
    "max_drawdown",
    "positive_folds",
    "sharpe",
    "stop_statistics",
    "summary",
]


def search_sensitivity(daily: pd.Series, *, observed_trials: int, field_size: int = 1) -> dict:
    """Disclosed DSR scenarios; the official count is a lower bound, not total research."""
    if type(observed_trials) is not int or observed_trials < 0 or field_size < 1:
        raise ValueError("invalid search or field count")
    counts = sorted(
        {
            max(1, observed_trials),
            max(1, observed_trials) * 10,
            max(1, observed_trials) * 100,
            field_size,
        }
    )
    return {
        "observed_trials_lower_bound": observed_trials,
        "field_size": field_size,
        "historical_validation": True,
        "interpretation": "Scenario probabilities; no claim of independent trials or a new "
        "holdout.",
        "scenarios": [
            {
                "trial_count": n,
                "annual_sharpe_dispersion": dispersion,
                "probability": deflated_sharpe(
                    daily, trial_count=n, trial_sharpe_dispersion=dispersion
                )["probability"],
            }
            for n in counts
            for dispersion in (0.25, 0.5, 1.0)
        ],
    }
