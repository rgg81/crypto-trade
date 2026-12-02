"""Long-only funding-carry tilt on perpetuals.

Economic thesis: perpetual funding is the price leveraged longs pay to hold a name. Trailing
funding therefore proxies crowded long positioning. Names with low (or negative) trailing
funding are uncrowded: holding them long avoids paying the crowding premium and historically
earns the carry risk premium relative to the most crowded names. The book stays long-only, so
the market beta of the long-only control is preserved and the measured difference is the carry
selection effect rather than a beta bet.

Construction: rank the universe by trailing funding per unit of annualised volatility. A small
four-week momentum penalty on the score avoids buying low-funding names in free fall (trend is
a risk control, not the forecast). Hold the lowest-scoring names equal-weight, size the basket
to a constant volatility target, cap gross exposure, and attach vol-scaled stops.

Adverse state: a broad bull market in which crowded, high-funding names lead (short-squeeze /
momentum regime). A long-only carry tilt then lags the market control because it underweights
the crowding leaders; the momentum overlay reduces, but does not remove, this exposure.
Falsifiers: reversing the funding sign (long the highest-funding names) must underperform the
control; the effect must vanish for lambda -> large (pure momentum) and for funding_days -> 0.
If low-funding names do not outperform the control net of costs in most chronological folds,
the carry thesis is rejected.
"""

import numpy as np

from t14 import Book, BookLimits, Position, stop_from_vol


def build(configuration):
    funding_days = int(configuration.get("funding_days", 21))
    vol_hours = int(configuration.get("vol_hours", 672))
    trend_hours = int(configuration.get("trend_hours", 672))
    trend_penalty = float(configuration.get("trend_penalty", 0.02))
    per_side = int(configuration.get("per_side", 6))
    target = float(configuration.get("vol_target", 0.10))
    maximum_gross = float(configuration.get("max_gross", 0.9))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class FundingCarryLong:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < per_side:
                return Book(())

            lookback = max(vol_hours, trend_hours) + 24
            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close is None or close.empty:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if len(close) <= trend_hours or close.shape[1] < per_side:
                return Book(())

            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding is None or funding.empty:
                return Book(())
            funding_sum = funding.groupby("symbol")["rate"].sum()

            returns = np.log(close).diff()
            vol = returns.tail(vol_hours).std(ddof=1) * np.sqrt(24.0 * 365.0)
            trend = close.iloc[-1] / close.shift(trend_hours).iloc[-1] - 1.0
            score = funding_sum / vol.replace(0.0, np.nan) - trend_penalty * trend
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            score = score[score.index.isin(close.columns)]
            if len(score) < per_side:
                return Book(())

            longs = list(score.sort_values().index[:per_side])
            if not longs:
                return Book(())

            basket = returns[longs].mean(axis=1)
            basket_vol = float(basket.tail(vol_hours).std(ddof=1) * np.sqrt(24.0 * 365.0))
            if not np.isfinite(basket_vol) or basket_vol <= 0.0:
                gross = maximum_gross
            else:
                gross = float(min(maximum_gross, target / basket_vol))

            daily_vol = returns.tail(7 * 24).std(ddof=1) * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())

            size = gross / per_side
            positions = []
            for symbol in longs:
                stop = stops.get(symbol, 0.10)
                if not np.isfinite(stop):
                    stop = 0.10
                positions.append(Position(symbol, size, float(stop)))
            return Book(tuple(positions))

    return FundingCarryLong()
