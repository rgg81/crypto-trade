"""V36 participant strategy: reverse carry / negative-funding risk premium.

Thesis. Perp funding transfers cash from longs to shorts whenever the rate is
positive. A crowded long side may pay an economically positive premium without
the next week's excess return justifying it. We therefore long the names whose
trailing funding has been lowest or negative, and short the names whose funding
has been highest. Equal long and short legs are intended to be market neutral;
longs are the funding collectors and shorts the funding payers on the other leg.

Falsifier: if the rolling reverse-carry signal earns no more than the simple
volume-symmetric control after execution costs, or if adding actual funding
accrual materially hurts the low-turnover book, the mechanism is not a useful
tradable premium in this universe.
"""
import numpy as np
from t36sdk import Book, Position


def build_strategy(configuration):
    funding_days = int(configuration.get("funding_days", 14))
    per_side = int(configuration.get("per_side", 8))
    maximum_gross = float(configuration.get("max_gross", 1.0))
    min_events = int(configuration.get("min_funding_events", 3))
    max_change = float(configuration.get("max_change", 0.08))

    class ReverseCarry:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            allowed = set(universe)
            if not universe:
                return Book(())
            previous = ctx.previous_book
            current = (
                {p.symbol: float(p.weight) for p in previous.positions}
                if previous is not None else {}
            )

            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding.empty or "rate" not in funding or "symbol" not in funding:
                return Book(())
            funding = funding.replace([np.inf, -np.inf], np.nan).dropna(subset=["symbol", "rate"])
            funding = funding[funding["symbol"].isin(allowed)]
            if funding.empty:
                return Book(())
            grouped = funding.groupby("symbol", sort=True)["rate"]
            mean_rate = grouped.mean()
            count = grouped.size().reindex(mean_rate.index).fillna(0)
            score = (-mean_rate).where(count >= min_events)
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            score = score[(score != 0.0) | (mean_rate.reindex(score.index).fillna(0.0) != 0.0)]
            if len(score) < 2 * per_side:
                return Book(())

            ranked = score.sort_values(ascending=False, kind="mergesort")
            longs = list(ranked.index[:per_side])
            shorts = list(ranked.index[-per_side:])
            if not set(longs).isdisjoint(shorts):
                return Book(())
            target = {symbol: maximum_gross / (2.0 * per_side) for symbol in longs}
            target.update({symbol: -maximum_gross / (2.0 * per_side) for symbol in shorts})
            desired = {}
            for symbol, requested in target.items():
                old = current.get(symbol, 0.0)
                if abs(requested - old) > max_change:
                    step = np.sign(requested - old) * min(max_change, abs(requested - old))
                else:
                    step = requested - old
                new = old + float(step)
                if abs(new) > 1e-12:
                    desired[symbol] = new
            if len(desired) > 2 * per_side:
                desired = dict(sorted(desired.items(), key=lambda item: (-abs(item[1]), item[0]))[:2 * per_side])
            if not desired:
                return Book(())
            return Book(tuple(Position(symbol, float(weight), 0.30) for symbol, weight in sorted(desired.items())))

    return ReverseCarry()
