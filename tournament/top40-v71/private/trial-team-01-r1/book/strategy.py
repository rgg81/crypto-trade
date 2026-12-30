"""Ticket size: who actually paid for this week's move.

Each coin-hour has an average ticket = quote_volume / trades. That ticket is placed in the
coin's OWN trailing distribution (a z-score of its log), never in dollars. Hours where the
ticket is unusually large for that coin are the size-class hours (desks, whales, liquidation
engines); hours where it is unusually small are crowd hours (app retail, chase flow). The
trailing log move is attributed to each class, and the score is size-class drift minus
crowd-class drift: a level reached by big tickets was paid for by someone with an intention,
a level reached by a swarm of small tickets was paid for by whoever was standing there.
"""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)


def build_strategy(configuration):
    weeks = int(configuration["weeks"])
    per_side = int(configuration["per_side"])
    zcut = float(configuration["zcut"])
    stop_mult = float(configuration["stop_mult"])
    target_vol = float(configuration["target_vol"])

    horizon = weeks * 168
    look = horizon + 24 * 14          # a buffer so the trailing distribution is never empty

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            close = ctx.bars("close", hours=look)
            quote = ctx.bars("quote_volume", hours=look)
            trades = ctx.bars("trades", hours=look)

            alive = [
                s
                for s in close.columns
                if close[s].tail(horizon).notna().sum() >= int(0.75 * horizon)
                and trades[s].tail(horizon).gt(0).sum() >= int(0.75 * horizon)
            ]
            if len(alive) < 2 * per_side:
                return Book(())
            close, quote, trades = close[alive], quote[alive], trades[alive]

            logc = np.log(close.astype(float).where(close > 0))
            ret = logc.diff()
            ticket = quote.astype(float) / trades.astype(float).where(trades > 0)
            logt = np.log(ticket.where(ticket > 0))

            mu = logt.rolling(horizon, min_periods=horizon // 3).mean()
            sd = logt.rolling(horizon, min_periods=horizon // 3).std()
            z = (logt - mu) / sd.where(sd > 0)

            big = (z > zcut) & ret.notna()
            small = (z < -zcut) & ret.notna()
            drift_big = (ret.where(big, 0.0)).rolling(horizon, min_periods=horizon // 3).sum()
            drift_small = (ret.where(small, 0.0)).rolling(horizon, min_periods=horizon // 3).sum()
            score = drift_big.iloc[-1] - drift_small.iloc[-1]
            # measurement: the raw size-minus-crowd drift keeps its sign in four of five eras,
            # the vol-scaled version does not -> rank on the raw attributed drift
            hourly_vol = ret.rolling(horizon, min_periods=horizon // 3).std().iloc[-1]
            score = score.dropna()
            score = score[hourly_vol.reindex(score.index) > 0]
            if len(score) < 2 * per_side:
                return Book(())

            ordered = score.sort_values()
            longs = ordered.index[-per_side:]      # price built by size: keep following it
            shorts = ordered.index[:per_side]      # price built by the crowd: fade it

            daily = ret.tail(24 * 28).std() * np.sqrt(24.0)
            daily = daily.reindex(score.index).clip(lower=1e-4)
            size = 1.0 / daily
            unit = pd.concat([size[longs], -size[shorts]])
            unit = unit / unit.abs().sum()
            scale = min(1.0, target_vol / max(dual_window_vol(ret, unit), 1e-6))
            weights = enforce_exposure_limits(unit * scale, ctx.limits)
            stops = stop_from_vol(daily, stop_mult, limits=ctx.limits)
            risk = drawdown_risk_scale(ctx.account)
            weights = {k: v * risk for k, v in weights.items()}
            return Book(
                tuple(
                    Position(sym, float(w), float(stops.get(sym, 0.10)))
                    for sym, w in weights.items()
                    if abs(w) > 1e-5
                )
            )

    return Strategy()
