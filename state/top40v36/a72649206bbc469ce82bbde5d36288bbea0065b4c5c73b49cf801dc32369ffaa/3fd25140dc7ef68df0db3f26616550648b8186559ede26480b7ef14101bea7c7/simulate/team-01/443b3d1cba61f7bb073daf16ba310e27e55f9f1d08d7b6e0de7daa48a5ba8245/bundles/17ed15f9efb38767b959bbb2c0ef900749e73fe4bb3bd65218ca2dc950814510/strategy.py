"""Dollar-neutral funding-carry book with a four-week trend overlay on perpetuals.

Economic thesis: perpetual funding is the rent leveraged longs pay to hold a name. A name with
high trailing funding is crowded, so its long holders are paying an expensive carry; a name with
low or negative funding is cheap or paid to hold. A dollar-neutral book that is long the cheapest
funding names and short the most expensive funding names harvests the funding differential and
the crowding-unwind premium without taking market direction. A modest four-week trend overlay
leans against names whose price is already unwinding in the same direction as their carry rank:
it dampens the long leg's falling-knife exposure and the short leg's squeeze exposure. The
overlay is deliberately smaller than the carry signal in score variance, so this remains a carry
book rather than a disguised momentum book.

Adverse state: a broad, high-beta melt-up in which crowded high-funding names lead and cheap
names lag. The short leg then loses more than the long leg gains, and funding received on the
longs does not cover the price give-up. The name-specific version is a funding spike and price
squeeze in a single short name, or a negative-funding long that keeps falling. The trend overlay
reduces but does not remove that exposure; a market-neutral carry book gives back control
performance in strong melt-up folds by construction.

Construction: rank the universe by trailing funding (28 days) per unit of annualised volatility,
minus a four-week trend penalty. Before ranking, demean the score inside the liquidity tier
defined by the universe's membership rank (the `rank_bucket` most liquid names versus the rest),
so carry is measured against each name's liquidity peers rather than against a size boundary:
a high-funding mega-cap is short only if it is expensive relative to other mega-caps, and a
cheap small-cap is long only if it is cheap relative to other small-caps. Hold the lowest-scoring
names long and the highest-scoring names short in equal size, so net exposure is zero by
construction and breadth is twice the per-side count. Size the long-short spread to a constant
volatility target using recent realised spread volatility, cap gross exposure, and attach
vol-scaled stops to each leg.

Falsifiers: reversing the funding sign (long the highest-funding names, short the lowest) must
underperform this book and the market control; setting the trend penalty to zero must remove the
development-year improvement; widening the funding window to six weeks or shortening the trend
window to one week must degrade the edge; a random score with the same sizing must not match the
book; and the book must keep a positive development Sharpe at doubled costs and at least five of
eight positive folds, or the carry mechanism is rejected.
"""

import numpy as np

from t36sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol


def _spread_gross(close, longs, shorts, *, target, maximum_gross):
    """Scale a dollar-neutral book to an annualised volatility target on the spread."""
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
    funding_days = int(configuration.get("funding_days", 28))
    vol_hours = 672  # fixed volatility window; not a tunable knob
    trend_hours = int(configuration.get("trend_hours", 672))
    trend_penalty = float(configuration.get("trend_penalty", 0.25))
    per_side = max(1, int(configuration.get("positions", 12)) // 2)
    rank_bucket = 13  # fixed liquidity cut; not a tunable knob
    rank_buckets = [int(cut) for cut in configuration.get("rank_buckets", [rank_bucket])]
    target = float(configuration.get("vol_target", 0.10))
    maximum_gross = float(configuration.get("max_gross", 0.9))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class FundingCarryNeutral:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * per_side:
                return Book(())

            lookback = max(vol_hours, trend_hours) + 24
            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close is None or close.empty:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if len(close) <= trend_hours or close.shape[1] < 2 * per_side:
                return Book(())

            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding is None or funding.empty:
                return Book(())
            rate = funding_annualised(funding, days=funding_days)
            if rate is None or rate.empty:
                return Book(())

            returns = np.log(close).diff()
            vol = returns.tail(vol_hours).std(ddof=1) * np.sqrt(24.0 * 365.0)
            trend = close.iloc[-1] / close.shift(trend_hours).iloc[-1] - 1.0
            score = rate / vol.replace(0.0, np.nan) - trend_penalty * trend
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            score = score[score.index.isin(close.columns)]
            if len(score) < 2 * per_side:
                return Book(())

            # Measure carry against liquidity peers: subtract the bucket mean of the score.
            membership = ctx.membership_history(weeks=2)
            if membership is not None and not membership.empty and "rank" in membership:
                latest = membership[membership["week"] == membership["week"].max()]
                ranks = dict(zip(latest["symbol"], latest["rank"]))
                kept = [
                    symbol
                    for symbol in score.index
                    if symbol in ranks and np.isfinite(float(ranks[symbol]))
                ]
                if len(kept) >= 2 * per_side:
                    base_score = score.loc[kept].copy()
                    rank_values = np.array([float(ranks[symbol]) for symbol in kept])
                    parts = []
                    for cut in rank_buckets:
                        part = base_score.copy()
                        for members in (rank_values <= cut, rank_values > cut):
                            if members.sum() >= 2:
                                at = np.flatnonzero(members)
                                part.iloc[at] = part.iloc[at] - part.iloc[at].mean()
                        parts.append(part)
                    if parts:
                        total = parts[0].copy()
                        for part in parts[1:]:
                            total = total + part
                        score = total / float(len(parts))

            ranked = score.sort_values()
            longs = list(ranked.index[:per_side])
            shorts = list(ranked.index[-per_side:])
            if set(longs) & set(shorts):
                return Book(())

            gross = _spread_gross(
                close, longs, shorts, target=target, maximum_gross=maximum_gross
            )
            weight = gross / (2.0 * per_side)
            if weight <= 0.0:
                return Book(())

            daily_vol = returns.tail(7 * 24).std(ddof=1) * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())
            positions = []
            for symbol in longs:
                stop = stops.get(symbol, 0.08)
                if not np.isfinite(stop):
                    stop = 0.08
                positions.append(Position(symbol, weight, float(stop)))
            for symbol in shorts:
                stop = stops.get(symbol, 0.08)
                if not np.isfinite(stop):
                    stop = 0.08
                positions.append(Position(symbol, -weight, float(stop)))
            return Book(tuple(positions))

    return FundingCarryNeutral()
