"""Market-neutral trend book with a separately scored financing premium.

The primary signal is trailing trend. The funding premium is added as a distinct
financing claim, not as a trend hedge: expensive-to-hold names are pushed toward
the short side and cheap-to-hold names toward the long side, while the trend
cross-section continues to determine the book's risk exposure.
"""

import numpy as np

from t36sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol


def _neutral_gross(close, longs, shorts, *, target, maximum_gross):
    """Scale the spread to an annualised volatility target."""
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


def _stop(value):
    """Keep the supplied volatility stop inside the executable limits."""
    if not np.isfinite(value):
        return 0.06
    return float(min(max(float(value), 0.02), 0.30))


def build_strategy(configuration):
    lookback = int(configuration.get("lookback_hours", 672))
    horizon = int(configuration.get("momentum_hours", 168))
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.04))
    maximum_gross = float(configuration.get("max_gross", 0.8))
    funding_weight = float(configuration.get("funding_weight", 0.35))
    funding_days = int(configuration.get("funding_days", 28))

    class TrendFundingPremium:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=lookback, symbols=universe)
            close = close.dropna(axis=1, how="all")
            if len(close) <= horizon or close.shape[1] < 2 * per_side:
                return Book(())

            trend = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
            trend = trend[trend != 0.0]
            if len(trend) < 2 * per_side:
                return Book(())

            # Rank both components so a missing or extreme funding observation cannot
            # dominate the trend signal.
            trend_rank = trend.rank(pct=True)
            score = trend_rank

            if funding_weight > 0.0:
                try:
                    funding = ctx.funding(days=funding_days, symbols=list(trend.index))
                    if not funding.empty:
                        premium = funding_annualised(
                            funding, days=funding_days
                        ).reindex(trend.index)
                        if int(premium.notna().sum()) >= 2 * per_side:
                            premium = premium.fillna(premium.median())
                            premium_rank = premium.rank(pct=True)
                            score = (
                                (1.0 - funding_weight) * trend_rank
                                - funding_weight * premium_rank
                            )
                except Exception:
                    score = trend_rank

            score = score.dropna()
            if len(score) < 2 * per_side:
                return Book(())

            ordered = score.sort_values()
            shorts = list(ordered.index[:per_side])
            longs = list(ordered.index[-per_side:])

            gross = _neutral_gross(
                close, longs, shorts, target=target, maximum_gross=maximum_gross
            )
            weight = gross / (2.0 * per_side)
            if weight <= 0.0:
                return Book(())

            returns = np.log(close).diff()
            hourly_vol = returns.tail(7 * 24).std()
            daily_vol = hourly_vol * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())

            positions = [
                Position(symbol, weight, _stop(stops.get(symbol, 0.06)))
                for symbol in longs
            ] + [
                Position(symbol, -weight, _stop(stops.get(symbol, 0.06)))
                for symbol in shorts
            ]
            return Book(tuple(positions))

    return TrendFundingPremium()
