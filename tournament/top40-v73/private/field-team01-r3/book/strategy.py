"""Path shape: steady grinds persist, freak-hour spikes revert.

MEASUREMENT (unchanged in spirit since round 1, threshold-free since round 2)

Every hourly bar of a coin's recent path is measured against that coin's OWN typical hour: the
mean absolute hourly move of the window with its three biggest hours left out, so a freak hour
cannot set the yardstick it is judged by. Each hour is then cut in two at one own-hour:

    normal part = the move up to one typical hour     <- opinions: people choosing to trade
    jump    part = the move beyond one typical hour    <- forced: liquidations, stop runs, chasers

    slow = sum_h w_h sign(u_h) min(|u_h|, cap)                 conviction hours, signed
    fast = sum_h w_h sign(u_h) max(|u_h| - cap, 0)              the part nobody chose
    score = (slow - fade * fast) / sum_h w_h |u_h|              signed share of activity that was normal-sized

with w_h a recency weight (half-life `recency_weeks`): a flush that already reverted four weeks
ago carries no bill. `fade` > 0 sells the up-flush a little extra, which is the leg where forced
flow is on the wrong side of the trade. A coin that crawled up on a thousand small bars scores
high and is bought; one whose recent activity was mostly a few violent hours scores low and is
sold. Only prices are used, so the same number exists on the spot tape, where there is no funding.

BOOK (what round 3 changed: the signal was fine, the plumbing was not)

Dollar-balanced legs, each coin risked by its own volatility, the whole book scaled to a target
volatility, and two round-3 additions:

* sizing vol is measured over `sizing_weeks` rather than over the signal window, and
* a NO-TRADE BAND: a coin is only traded when its target weight differs from what is held by
  more than `band_gross` of the book's gross. Re-ranking forty noisy names every Monday costs
  about 7 turns of capital a year, which is more than the shape effect can pay at doubled costs;
  the band keeps the ranking information and drops the churn, and it changes nothing about the
  signal itself.

Stops sit at the widest distance the rules allow (18%): the reversion needs a week to arrive, and
a stop that a coin's own weekly noise crosses turns an unrealised drawdown into a realised loss
that has to be bought back.
"""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
)

CALM_DROPS = 3          # biggest hours left out of the coin's own typical hour
DUST = 5e-5             # weights below this are not traded
STOP = 0.18             # widest stop the rules allow: reversion needs room


def _winsor_z(value, clip=0.03):
    low, high = np.nanquantile(value, [clip, 1 - clip])
    v = np.clip(value, low, high)
    return (v - np.nanmean(v)) / (np.nanstd(v) + 1e-12)


def _path_shape(close, cap, tau_weeks, weeks, sizing_weeks, fade):
    """(score, sizing vol) for every coin, from hourly closes only."""
    log = np.log(close.where(close.values > 0))
    hourly = log.diff().iloc[1:]
    all_x = hourly.sub(hourly.mean(axis=1), axis=0).to_numpy(dtype=float)
    rows = all_x.shape[0]
    # the coin's own scale for sizing: a longer sample than the signal window is steadier
    deep = all_x[-min(rows, int(168 * sizing_weeks)):]
    daily = np.nanstd(deep, axis=0, ddof=1) * np.sqrt(24.0)
    x = all_x[-min(rows, int(168 * weeks)):]
    known = np.isfinite(x)
    hours = x.shape[0]
    size = np.where(known, np.abs(x), np.nan)
    order = np.argsort(-np.where(known, size, -np.inf), axis=0, kind="stable")
    yardstick = size.copy()
    yardstick[order[:CALM_DROPS], np.arange(x.shape[1])[None, :]] = np.nan
    calm = np.nanmean(yardstick, axis=0)
    calm = np.where(calm > 0, calm, np.nan)
    un = np.where(known, x / calm[None, :], np.nan)          # each hour in the coin's own hours
    abs_un = np.abs(un)
    sgn = np.sign(np.nan_to_num(un))
    recent = np.exp(-(hours - 1 - np.arange(hours))[:, None] / (tau_weeks * 168.0))
    total = np.nansum(recent * abs_un, axis=0)
    slow = np.nansum(recent * sgn * np.minimum(abs_un, cap), axis=0)
    fast = np.nansum(recent * sgn * np.maximum(abs_un - cap, 0.0), axis=0)
    usable = known.sum(axis=0) >= 0.7 * hours
    keep = (
        usable
        & np.isfinite(total) & (total > 0)
        & np.isfinite(slow) & np.isfinite(fast)
        & np.isfinite(daily) & (daily > 0)
    )
    idx = np.flatnonzero(keep)
    value = (slow[idx] - fade * fast[idx]) / total[idx]
    names = close.columns[idx]
    return pd.Series(value, names), pd.Series(daily[idx], names)


def build_strategy(configuration):
    weeks = max(2, int(configuration["history_weeks"]))
    tau = max(0.5, float(configuration["recency_weeks"]))
    target_vol = float(configuration["target_vol"])
    band_gross = max(0.0, float(configuration["band_gross"]))
    fade = max(0.0, float(configuration["fade"]))
    cap = 1.0                 # one own-hour: the split is the coin's own scale, not a threshold
    sizing_weeks = 12         # longer sample for the vol that sizes the book

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            universe = {member.symbol for member in ctx.universe}
            look = int(168 * max(weeks, sizing_weeks)) + 1
            close = ctx.bars("close", hours=min(look, 17520))
            if close.shape[1] < 12:
                return Book(())
            held = {p.symbol: p.weight for p in ctx.account.positions if p.symbol in universe}
            score, daily = _path_shape(close, cap, tau, weeks, sizing_weeks, fade)
            if len(score) < 12:
                return Book(())
            z = pd.Series(_winsor_z(score.to_numpy(dtype=float)), index=score.index)
            z = z.clip(-1.5, 1.5)
            unit = z / daily                                  # risk each coin by its own swing
            longs = unit.clip(lower=0.0)
            shorts = -unit.clip(upper=0.0)
            if float(longs.sum()) <= 0 or float(shorts.sum()) <= 0:
                return Book(())
            # dollar-balanced: half the gross each way, so no leg is trimmed by the net limit
            side = longs / float(longs.sum()) / 2 - shorts / float(shorts.sum()) / 2
            returns = np.log(close.where(close.values > 0)).diff().dropna()
            scale = min(1.0, target_vol / dual_window_vol(returns, side))
            scale *= drawdown_risk_scale(ctx.account)
            target = enforce_exposure_limits(side * scale, ctx.limits)
            if target.empty:
                return Book(())
            # no-trade band: only touch a coin whose target moved by more than band_gross of gross
            band = band_gross * float(target.abs().sum())
            if band > 0 and held:
                index = target.index.union(pd.Index(sorted(held)))
                want = target.reindex(index).fillna(0.0)
                now = pd.Series(held, dtype=float).reindex(index).fillna(0.0)
                worth = pd.Series(np.where((want - now).abs() > band, want, now), index)
                g = float(worth.abs().sum())
                if g > 0:
                    worth = worth.clip(-0.24 * g, 0.24 * g)    # one coin under a quarter of gross
                target = enforce_exposure_limits(worth, ctx.limits)
                if target.empty:
                    return Book(())
            return Book(tuple(
                Position(symbol, float(weight), STOP)
                for symbol, weight in sorted(target.items())
                if abs(weight) > DUST
            ))

    return Strategy()
