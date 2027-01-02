"""Churn: how much of the coin itself changes hands against its own habit - collected the way
the measurement says it survives.

The number is unchanged since round 1: weekly base-asset volume (coins of the coin that changed
hands), log, its recent mean minus the coin's own trailing median, over the dispersion of that
same series. No price level, no dollars, no direction, no venue: the identical figure exists in
spot and in futures. Ranked inside the week's forty and faded - the coin turning over several
times its own habit is handing its position to whoever discovered it this week (discovery is a
one-time event per person, so the buyer list is thinning), the coin whose week traded below its
own habit has not been offered to anyone yet.

Three collection rules, each of them a property of the handoff rather than of these years:

* a change of hands is a PROCESS - a coin can join the churned tile only after its churn is
  above its own habit two weeks in a row (one week is a squeeze still in progress);
* a coin needs a history to have a habit (26 traded weeks) and must still be printing prices;
* the tile is KEPT - a held coin leaves its side only when it crosses well past the boundary,
  because the new owners need weeks to unload and because rebuilding weekly pays the adverse
  excursion of the same squeeze over and over.

Round 3 changed only how the book is SIZED, which is where the round-2 measurement said the loss
lived: the plan no longer shrinks because the last week was violent. The churn spike IS the trade,
so a risk model that de-levers exactly on the spike sells the edge away (round 2 realised 3.7-4.6%
volatility against a 5.5% target, i.e. the book ran at about two thirds of its intended size in
precisely the weeks the idea fires). Sizing now uses the plan's own three-week dispersion and no
one-week maximum, and the target is 6.0% so both tapes land inside the 4-7% band; the drawdown
brake, the stops, the tile rules and the number itself are unchanged from round 2.
"""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    enforce_exposure_limits,
    stop_from_vol,
)

WEEK = 168
TARGET = 0.060          # annualised volatility the plan is sized to
SHORT_HALF = 0.65       # the churned side carries most of the gross - it is where the idea bites
BUFFER = 2.2            # a coin keeps its tile until this many tile-widths past the boundary
ALIVE = 26              # traded weeks a coin needs before it has a habit to deviate from
SOFT_DD, HARD_DD, FLOOR = 0.04, 0.09, 0.20   # the only brake: a deep drawdown shrinks the plan


def weekly_sums(bars, least=24):
    """Hourly frame -> completed weeks (newest last); NaN where the week barely traded."""
    n = (len(bars) // WEEK) * WEEK
    if n < WEEK:
        return None
    values = bars.to_numpy(float)[-n:]
    blocks = values.reshape(-1, WEEK, values.shape[1])
    total = np.nansum(blocks, axis=1)
    hours = np.isfinite(blocks).sum(axis=1)
    return np.where(hours >= least, total, np.nan)


def churn_trend(weekly, recent, base):
    """(recent mean - trailing median) / own dispersion, column by column."""
    tail = weekly[-base:]
    ok = np.isfinite(tail).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        med = np.nanmedian(tail, axis=0)
        disp = np.nanstd(tail, axis=0)
        rec = np.nanmean(weekly[-recent:], axis=0)
        trend = (rec - med) / np.where(disp > 0, disp, np.nan)
    trend[(ok < max(8, int(0.5 * base))) | ~np.isfinite(trend)] = np.nan
    return trend, med


def plan_vol(returns, weights):
    """Annualised volatility of the plan over its own recent habit - no one-week max()."""
    cols = [c for c in weights.index if c in returns.columns]
    if not cols or len(returns) < 48:
        return 0.5
    w = weights.reindex(cols).fillna(0.0).to_numpy(float)
    frame = returns[cols].replace([np.inf, -np.inf], np.nan).fillna(0.0).tail(504)
    moved = frame.to_numpy(float) @ w
    estimate = float(np.std(moved, ddof=1) * (24.0 * 365.0) ** 0.5) if len(moved) >= 24 else 0.5
    return estimate if np.isfinite(estimate) and estimate > 1e-9 else 0.5


def brake(account):
    """Shrink the plan only in a real drawdown, not in a scratch."""
    if account is None:
        return 1.0
    if getattr(account, "halted", False):
        return 0.0
    equity = getattr(account, "equity", None)
    high = getattr(account, "high_water", None)
    try:
        dd = max(0.0, 1.0 - float(equity) / float(high)) if high else 0.0
    except (TypeError, ValueError):
        dd = max(0.0, float(getattr(account, "drawdown", 0.0) or 0.0))
    if dd <= SOFT_DD:
        return 1.0
    if dd >= HARD_DD:
        return FLOOR
    return max(FLOOR, 1.0 - (dd - SOFT_DD) / (HARD_DD - SOFT_DD) * (1.0 - FLOOR))


class Strategy:
    def __init__(self, configuration):
        c = configuration
        self.recent = int(c["weeks_recent"])
        self.base = int(c["weeks_base"])
        self.per_side = int(c["per_side"])
        self.stop_multiple = float(c["stop_multiple"])
        self.alive = int(c["alive_weeks"])

    def decide(self, ctx):
        if ctx.account.halted:
            return Book(())
        horizon = int(min((self.base + 6) * WEEK, 17520))
        volume = ctx.bars("volume", hours=horizon)
        close = ctx.bars("close", hours=horizon)
        names = [s for s in volume.columns if s in close.columns]
        if len(names) < 6:
            return Book(())
        flow, marks = weekly_sums(volume[names]), weekly_sums(close[names], least=1)
        if flow is None or marks is None:
            return Book(())
        with np.errstate(divide="ignore", invalid="ignore"):
            lv = np.log(np.where(flow > 0, flow, np.nan))
        printing = np.isfinite(marks[-4:]).sum(axis=0) >= 3     # price still printing
        past = np.isfinite(lv).sum(axis=0) >= self.alive        # a habit exists to deviate from
        trend, med = churn_trend(lv, self.recent, self.base)
        # a change of hands is a process: the last weeks must ALL be above the coin's own habit
        streak = np.isfinite(lv[-2:]).all(axis=0) & (lv[-2:] > med).all(axis=0)  # two weeks
        trend = np.where(printing & past, trend, np.nan)
        score = pd.Series(trend, index=names).dropna()
        if len(score) < 8:
            return Book(())
        handoff = set(np.asarray(names)[streak])   # coins whose churn is above habit in a run
        quiet_first = score.sort_values().index.tolist()        # quiet .. churned
        position_of = {s: i for i, s in enumerate(quiet_first)}
        total, n = len(quiet_first), min(self.per_side, max(3, len(quiet_first) // 2))
        room = int(BUFFER * n)
        prev_longs, prev_shorts = [], []
        if ctx.previous_book is not None:
            prev_longs = [p.symbol for p in ctx.previous_book.positions if p.weight > 0]
            prev_shorts = [p.symbol for p in ctx.previous_book.positions if p.weight < 0]
        longs = [s for s in prev_longs if position_of.get(s, total) < room]
        shorts = [s for s in prev_shorts
                  if position_of.get(s, -1) >= total - room and s in handoff]
        for s in quiet_first:                                   # fill longs with the quietest free
            if len(longs) >= n:
                break
            if s not in longs and s not in shorts:
                longs.append(s)
        for s in reversed(quiet_first):                         # fill shorts with the most churned
            if len(shorts) >= n:
                break
            if s not in shorts and s not in longs and s in handoff:
                shorts.append(s)
        kept = longs + shorts
        if len(kept) < 6:
            return Book(())
        returns = np.log(close[kept].where(close[kept] > 0)).diff()
        daily = (returns.std() * 24**0.5).replace(0, np.nan).ffill().bfill()
        size = 1.0 / daily
        unit = pd.Series(0.0, index=kept)
        long_half = 1.0 - SHORT_HALF if (longs and shorts) else 1.0
        for group, sign, half in ((longs, 1.0, long_half), (shorts, -1.0, 1.0 - long_half)):
            if group:
                unit[group] = sign * half * size[group] / size[group].sum()
        scale = min(1.0, TARGET / max(plan_vol(returns, unit), 1e-9)) * brake(ctx.account)
        weights = enforce_exposure_limits(unit * scale, ctx.limits)
        stops = stop_from_vol(daily, self.stop_multiple, limits=ctx.limits)
        return Book(
            tuple(
                Position(symbol, float(weight), float(stops[symbol]))
                for symbol, weight in sorted(weights.items())
                if abs(weight) > 1e-9
            )
        )


def build_strategy(configuration):
    return Strategy(configuration)
