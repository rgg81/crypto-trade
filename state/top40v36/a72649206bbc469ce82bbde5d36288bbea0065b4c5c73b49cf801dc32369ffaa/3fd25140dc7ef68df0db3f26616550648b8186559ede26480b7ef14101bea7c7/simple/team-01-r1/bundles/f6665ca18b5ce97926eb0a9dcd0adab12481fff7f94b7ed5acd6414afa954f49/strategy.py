"""Dollar-neutral funding-carry book on perpetuals.

Economic thesis: perpetual funding is the rent leveraged longs pay to hold a name. A name with
high trailing funding is crowded, so its long holders are paying an expensive carry; a name with
low or negative funding is cheap or paid to hold. A dollar-neutral book that is long the cheapest
funding names and short the most expensive funding names harvests the funding differential and
the unwind premium without taking market direction. A modest four-week momentum penalty on the
score avoids buying cheap names in free fall (trend is a risk control, not the forecast).

Construction: rank the universe by trailing funding per unit of annualised volatility. Before
ranking, demean the score inside liquidity buckets defined by the universe's membership ranks
(the most liquid tier versus the rest), so carry is measured against each name's liquidity peers
rather than against a size boundary: a high-funding mega-cap is short only if it is expensive
relative to other mega-caps, and a cheap small-cap is long only if it is cheap relative to other
small-caps. The demeaning is repeated over several adjacent liquidity cutoffs and averaged, so the
book does not depend on one arbitrary bucket boundary. Hold the lowest-scoring names long and the
highest-scoring names short in equal size,
so net exposure is zero by construction and breadth is twice the per-side count. Size the
long-short spread to a constant volatility target, cap gross exposure, and attach vol-scaled
stops to each leg.

Adverse state: a broad bull market in which crowded, high-funding names lead and cheap names lag
(a short-squeeze / momentum regime). The short leg then loses more than the long leg gains, and
the momentum penalty only dampens that exposure. Falsifiers: reversing the funding sign (long the
highest-funding names, short the lowest) must underperform this book and the market control; the
edge must vanish as funding_days -> 0; and it must not survive at doubled costs or in fewer than
five of eight chronological folds.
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
    funding_days = int(configuration.get("funding_days", 21))
    vol_hours = int(configuration.get("vol_hours", 672))
    trend_hours = int(configuration.get("trend_hours", 672))
    trend_penalty = float(configuration.get("trend_penalty", 0.025))
    per_side = int(configuration.get("per_side", 6))
    rank_bucket = int(configuration.get("rank_bucket", 12))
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
                kept = [symbol for symbol in score.index if symbol in ranks and np.isfinite(float(ranks[symbol]))]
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
