"""Cross-sectional funding-carry risk premium in crypto perpetuals.

The economic claim is that perpetual funding transfers wealth from crowded longs to the
other side.  A diversified book therefore earns a risk premium by holding contracts whose
recent funding is cheap and shorting contracts whose recent funding is rich.  The book is
dollar-neutral by construction, rebalanced on a slow cadence, volatility targeted, and
holds both sides with the same gross exposure.

Adverse state: a positive-funding short can be squeezed after crowding unwinds.  The
declared falsifier is that, after costs, the carry book does not beat the market-hold
control by at least 1e-04 per day, or is positive in fewer than five of eight folds.
"""

import numpy as np

from t36sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol


def _neutral_gross(close, longs, shorts, *, target, maximum_gross):
    """Scale the long-minus-short spread to an annualised volatility target."""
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
    funding_days = int(configuration.get("funding_days", 14))
    per_side = int(configuration.get("per_side", 10))
    minimum_events = int(configuration.get("minimum_events", 18))
    rebalance_hours = int(configuration.get("rebalance_hours", 24))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 1.0))
    side_gross = float(configuration.get("side_gross", 0.5))
    lookback_hours = int(configuration.get("lookback_hours", 672))

    class FundingCarry:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * per_side:
                return Book(())
            if int(ctx.decision_time.hour) % rebalance_hours != 0:
                return ctx.previous_book or Book(())
            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding.empty or "rate" not in funding.columns:
                return Book(())
            rate = funding_annualised(funding, days=funding_days)
            if rate.empty:
                return Book(())
            counts = funding.groupby("symbol", sort=False)["rate"].count()
            mature = counts[counts >= minimum_events].index
            rate = rate.reindex(mature).dropna()
            rate = rate[np.isfinite(rate)]
            if len(rate) < 2 * per_side:
                return Book(())
            ranked = rate.sort_values(ascending=True)
            longs = list(ranked.index[:per_side])
            shorts = list(ranked.index[-per_side:])
            if not longs or not shorts:
                return Book(())
            close = ctx.bars("close", hours=lookback_hours, symbols=universe)
            gross = _neutral_gross(
                close, longs, shorts, target=target, maximum_gross=maximum_gross
            )
            long_weight = gross * side_gross / len(longs)
            short_weight = gross * side_gross / len(shorts)
            if long_weight <= 0.0 or short_weight <= 0.0:
                return Book(())
            returns = np.log(close).diff()
            hourly_vol = returns.tail(7 * 24).std()
            daily_vol = hourly_vol * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())
            positions = [
                Position(symbol, long_weight, float(stops.get(symbol, 0.06)))
                for symbol in longs
            ] + [
                Position(symbol, -short_weight, float(stops.get(symbol, 0.06)))
                for symbol in shorts
            ]
            return Book(tuple(positions))

    return FundingCarry()
