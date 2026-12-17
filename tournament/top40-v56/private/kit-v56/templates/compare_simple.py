"""Risk-matched simple comparator: fixed lookback momentum, equal weights."""

import dataclasses
import numpy as np

from t56sdk import Book, make_valid, stop_from_vol

def _target_gross(close, *, target, maximum_gross):
    """Scale equal weights to an annualised volatility target.

    A full-gross long-only crypto book draws down past the retained account governor during
    the 2022 bear market, halting the account and leaving every later fold with a measured
    risk of exactly zero. A halted comparator cannot be a risk-matched control, and a halted
    main is not a viable candidate, so every shipped template carries the same volatility
    discipline: size the book to a declared target instead of running full gross.
    """
    import numpy as np

    if not len(close.columns) or len(close) < 48:
        return maximum_gross
    # ctx.bars returns 1h bars, so hourly returns annualise by sqrt(24 * 365).
    hourly = np.log(close).diff().tail(7 * 24).mean(axis=1)
    volatility = float(hourly.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(volatility) or volatility <= 0.0:
        return maximum_gross
    return float(min(maximum_gross, target / volatility))


def build_strategy(configuration):
    horizon = int(configuration["momentum_hours"])
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class SimpleMomentum:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=horizon + 24, symbols=universe).dropna(
                axis=1, how="all"
            )
            if len(close) <= horizon or close.shape[1] < count:
                return Book(())
            score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
            if len(score) < count:
                return Book(())
            ordered = score.sort_values(ascending=False)
            score = {
                symbol: float(len(ordered) - index)
                for index, symbol in enumerate(ordered.index)
            }
            rank = {symbol: index for index, symbol in enumerate(universe)}
            ranked = sorted(
                score.items(), key=lambda item: (-abs(item[1]), rank.get(item[0], len(rank)))
            )
            chosen = [symbol for symbol, _ in ranked[:count]]
            gross = _target_gross(
                close[chosen], target=target, maximum_gross=maximum_gross
            )
            limits = dataclasses.replace(ctx.limits, gross=min(ctx.limits.gross, max(gross, 0.05)))
            returns = np.log(close[chosen]).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            return make_valid(
                score, universe, n=count, stops=stops, limits=limits, weighting="equal"
            )

    return SimpleMomentum()
