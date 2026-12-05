from __future__ import annotations
import numpy as np
from t36sdk import Book, Position

def _vol_gross(close, weights, horizon, target, maximum):
    r = np.log(close).diff().tail(horizon)
    p = r.mul(weights, axis=1).sum(axis=1).dropna()
    if len(p) < 24:
        return maximum
    vol = float(p.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(vol) or vol <= 0.0:
        return maximum
    return float(max(0.0, min(maximum, target / vol)))

def build_strategy(configuration):
    funding_days = int(configuration.get("funding_days", 8))
    lookback = int(configuration.get("lookback_hours", 336))
    vol_hours = int(configuration.get("vol_hours", 168))
    per_side = int(configuration.get("per_side", 10))
    target = float(configuration.get("vol_target", 0.06))
    max_gross = float(configuration.get("max_gross", 0.8))
    minimum = float(configuration.get("min_gross", 0.15))
    stop = float(configuration.get("stop_distance", 0.10))

    class FundingCarry:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * per_side:
                return Book(())
            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding.empty:
                return Book(())
            score = funding.groupby("symbol").rate.sum() * (365.0 / funding_days)
            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close.empty:
                return Book(())
            close = close.ffill().dropna(axis=1, how="any")
            score = score.reindex(close.columns).replace([np.inf, -np.inf], np.nan).dropna()
            if len(score) < 2 * per_side:
                return Book(())
            ranked = score.sort_values(ascending=True)
            longs = list(ranked.index[:per_side])
            shorts = list(ranked.index[-per_side:])
            unit = pd_weights(longs, shorts)
            gross = _vol_gross(close[close.columns.intersection(unit.index)], unit, vol_hours, target, max_gross)
            if gross < minimum:
                gross = minimum
            positions = [Position(s, gross / per_side, stop) for s in longs]
            positions += [Position(s, -gross / per_side, stop) for s in shorts]
            return Book(tuple(positions))

    return FundingCarry()

def pd_weights(longs, shorts):
    import pandas as pd
    w = pd.Series(1.0 / len(longs), index=longs)
    return w.add(pd.Series(-1.0 / len(shorts), index=shorts), fill_value=0.0)
