"""Attention: sustained attention is expensive, one-week blips are noise.

A coin whose NUMBER OF TRADES stays unusually high against its own base
rate is being watched persistently. Being watched is a crowded, expensive
place to stand, and it is worst when the attention just moved the price:
the loud-after-a-move coin is the crowd chasing a narrative. A one-week
spike in trade count that vanishes next week is noise, not crowding, so
the weekly attention score is blended with last week's score before
ranking (sustained attention, and the book stops churning positions that
flip in and out on a single blip).

Round-3 evidence: the fade weight was re-measured on this book (target 0.08, funded): 0.75 ->
unique +0.30, 0.9 -> +0.30, 1.0 -> +0.33; unfunded +0.36 -> +0.39; and round 2's independent
ladder at target 0.075 also peaked at 1.0 (+0.32 vs +0.28). So the interaction is deployed at
1.0, which also lifts the two weak regimes (crash -0.32 -> -0.15, flat -0.22 -> -0.06). fade = 1
is the mechanically special point: the attention term is exactly cancelled for a coin one sigma
down, so loud-after-a-rise is faded twice as hard, loud-after-flat once, and a loud coin that
fell hard flips to a buy (capitulation) — the three states the idea asks about.
What did NOT survive: measuring attention by the DAILY PATH (share of live days above the
coin's own base rate) and measuring WHO trades (level of the average trade). Both screen far
better cross-sectionally (t ~ +5, positive in both random halves of the coins, 6 of 7 years)
and both lose money once weekly stops, costs and the tail-only book are applied — the count is
too slow for a one-week holding period, and the size level is mostly the low-volatility effect.
See NOTES.md. Everything stays relative to the coin's own past, so an unseen, smaller coin
computes the identical quantity.

The book is cross-sectional: score = -az * (1 + FADE * dz), long
persistently quiet (and quiet-down), short persistently loud after a
move; equal weight per side, sized by a dual-window volatility forecast,
reduced after account drawdown, per-coin stops from per-coin volatility.
"""
import math

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
    xs_zscore,
)

BASE_WEEKS = 8      # attention base rate: the coin's own past 8 weeks
STOP_MULTIPLE = 6.0  # stop in weekly sigmas; most coins clip to the cap


def build_strategy(configuration):
    recent = int(configuration["recent_hours"])
    base = BASE_WEEKS * 168
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    blend = float(configuration["blend"])
    fade = float(configuration["fade"])

    class Strategy:
        def __init__(self):
            self.prev_score = None

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            span = recent + base
            trades = ctx.bars("trades", hours=span)
            close = ctx.bars("close", hours=span)
            keep = close.notna().sum() >= span * 0.6
            trades, close = trades.loc[:, keep], close.loc[:, keep]
            if close.shape[1] < 2 * per_side:
                return Book(())
            returns = np.log(close).diff()
            rec = returns.iloc[-recent:]
            daily = rec.std() * math.sqrt(24)
            ok = daily > 0
            trades, close, daily = trades.loc[:, ok], close.loc[:, ok], daily[ok]
            if close.shape[1] < 2 * per_side:
                return Book(())
            # attention: this week's trade count vs the coin's own base rate
            att = np.log(np.maximum(trades.iloc[-recent:].mean(), 0.5)) - np.log(
                np.maximum(trades.iloc[:-recent].mean(), 0.5)
            )
            # the move it came with, in units of the coin's own weekly sigma
            move = np.log(close.iloc[-1] / close.iloc[-recent - 1])
            dir1 = move / (rec.std() * math.sqrt(recent))
            az = xs_zscore(att.replace([np.inf, -np.inf], np.nan))
            dz = xs_zscore(dir1.replace([np.inf, -np.inf], np.nan)).clip(-3, 3)
            score = (-az * (1.0 + fade * dz)).replace([np.inf, -np.inf], np.nan).dropna()
            if len(score) < 2 * per_side:
                return Book(())
            # sustained attention: blend with last week's score; coins new to
            # the book start at their own fresh value, so nothing freezes
            if self.prev_score is not None:
                aligned = self.prev_score.reindex(score.index)
                score = (1.0 - blend) * score + blend * aligned.fillna(score)
            self.prev_score = score
            ranked = score.sort_values()
            longs, shorts = ranked.index[-per_side:], ranked.index[:per_side]
            unit = pd.concat(
                [
                    pd.Series(0.5 / per_side, index=longs),
                    pd.Series(-0.5 / per_side, index=shorts),
                ]
            )
            scale = target / dual_window_vol(returns, unit)
            scale *= drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * min(1.0, scale), ctx.limits)
            stops = stop_from_vol(daily, STOP_MULTIPLE, limits=ctx.limits)
            return Book(tuple(
                Position(c, float(w), float(stops[c]))
                for c, w in sorted(weights.items())
                if abs(w) > 1e-6
            ))

    return Strategy()
