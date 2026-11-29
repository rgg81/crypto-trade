"""V36 participant strategy template: a market-neutral cross-sectional book.

V14's holdout was decisive about construction: flat books lost 1.9% while net-long books lost
7.5% in a year the universe fell 70%. V36 therefore ships a template that is structurally neutral
rather than directionally long, so a team starting from it is inside the gates from the first
round and can concentrate on the signal.

It ranks the universe by trailing momentum, holds the strongest names long and the weakest short
in equal weight, and scales the whole book to a volatility target. Long and short legs are the
same size, so net exposure is zero by construction; breadth is twice the per-side count.
"""

import numpy as np

from t36sdk import Book, BookLimits, Position, stop_from_vol


def _neutral_gross(close, longs, shorts, *, target, maximum_gross):
    """Scale a neutral book to an annualised volatility target.

    The spread's recent volatility, not the market's, is what the book is exposed to, so the
    target is applied to the long-minus-short return series.
    """
    returns = np.log(close).diff().tail(7 * 24)
    if returns.empty or not set(longs).issubset(returns.columns) or not set(shorts).issubset(
        returns.columns
    ):
        return maximum_gross
    spread = returns[list(longs)].mean(axis=1) - returns[list(shorts)].mean(axis=1)
    volatility = float(spread.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(volatility) or volatility <= 0.0:
        return maximum_gross
    return float(min(maximum_gross, target / volatility))


def build_strategy(configuration):
    lookback = int(configuration.get("lookback_hours", 672))
    horizon = int(configuration.get("momentum_hours", 168))
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.8))

    class NeutralMomentum:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=lookback, symbols=universe)
            close = close.dropna(axis=1, how="all")
            if len(close) <= horizon or close.shape[1] < 2 * per_side:
                return Book(())
            score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
            score = score[score != 0.0]
            if len(score) < 2 * per_side:
                return Book(())
            ranked = score.sort_values()
            shorts = list(ranked.index[:per_side])
            longs = list(ranked.index[-per_side:])
            gross = _neutral_gross(
                close, longs, shorts, target=target, maximum_gross=maximum_gross
            )
            weight = gross / 2.0 / per_side
            if weight <= 0.0:
                return Book(())
            returns = np.log(close).diff()
            hourly_vol = returns.tail(7 * 24).std()
            daily_vol = hourly_vol * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())
            positions = [
                Position(symbol, weight, float(stops.get(symbol, 0.06)))
                for symbol in longs
            ] + [
                Position(symbol, -weight, float(stops.get(symbol, 0.06)))
                for symbol in shorts
            ]
            return Book(tuple(positions))

    return NeutralMomentum()