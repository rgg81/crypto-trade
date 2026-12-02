"""Funding-conditioned cross-sectional trend book.

Forecast: perp returns trend cross-sectionally. Rank the universe on risk-adjusted
momentum over one, two and four weeks; long the strongest names and short the weakest.
Long and short legs are equally sized, so the book is dollar-neutral and the short leg
is the hedge.

Financing claim under test: the hedge leg should not be a carry payer. Among the
weakest-momentum candidates, tilt the short selection toward the names whose funding
is highest, because a short position collects that financing. The tilt is soft: it
only reorders the bottom of the momentum ranking, never promotes a name out of the
momentum screen, and it is switched off when funding coverage is too thin. Funding is
therefore a condition on the hedge, while the trend score remains the forecast.
"""

import numpy as np
import pandas as pd

from t36sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol

DEFAULT_HORIZONS = (168, 336, 672)
FALLBACK_STOP = 0.06
MIN_STOP = 0.02
MAX_STOP = 0.30


def _zrank(values):
    """Cross-sectional rank mapped to (0, 1), robust to a short cross-section."""
    clean = values.dropna()
    count = len(clean)
    if count < 2:
        return pd.Series(dtype=float)
    return (clean.rank() - 0.5) / count


def _trend_score(close, horizons):
    """Average cross-sectional rank of risk-adjusted momentum across horizons."""
    returns = np.log(close).diff()
    risk = returns.tail(4 * 7 * 24).std()
    risk = risk.replace([np.inf, -np.inf], np.nan)
    parts = []
    for horizon in horizons:
        if len(close) <= horizon + 1:
            continue
        raw = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0) / risk
        raw = raw.replace([np.inf, -np.inf], np.nan)
        ranked = _zrank(raw)
        if len(ranked):
            parts.append(ranked)
    if not parts:
        return None
    return pd.concat(parts, axis=1).mean(axis=1).dropna()


def _neutral_gross(close, longs, shorts, target, maximum_gross):
    """Scale a dollar-neutral book to a volatility target on its spread."""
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
    horizons = tuple(
        int(h) for h in configuration.get("horizons", DEFAULT_HORIZONS) if int(h) > 0
    ) or DEFAULT_HORIZONS
    per_side = int(configuration.get("per_side", configuration.get("positions", 8)))
    lookback = int(configuration.get("lookback_hours", max(horizons) + 168))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.8))
    funding_window = int(configuration.get("funding_window_days", 8))
    short_tilt = float(configuration.get("short_funding_tilt", 0.25))

    class FundingTrend:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * per_side:
                return Book(())
            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close is None or close.empty:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if close.shape[1] < 2 * per_side:
                return Book(())
            score = _trend_score(close, horizons)
            if score is None or len(score) < 2 * per_side:
                return Book(())
            ranked = score.sort_values()
            longs = list(ranked.index[-per_side:])
            shorts = list(ranked.index[:per_side])

            # Financing claim: prefer shorts that collect funding, within the weak tail.
            try:
                funding = ctx.funding(days=funding_window, symbols=universe)
            except Exception:
                funding = None
            if funding is not None and len(funding):
                rate = funding_annualised(funding, days=funding_window)
                if len(rate.dropna()) >= per_side:
                    candidates = list(ranked.index[: 2 * per_side])
                    momentum_rank = _zrank(score.reindex(candidates))
                    funding_rank = _zrank(rate.reindex(candidates))
                    common = momentum_rank.index.intersection(funding_rank.index)
                    if len(common) >= per_side:
                        tilted = (
                            momentum_rank.loc[common] - short_tilt * funding_rank.loc[common]
                        ).sort_values()
                        shorts = list(tilted.index[:per_side])

            gross = _neutral_gross(
                close, longs, shorts, target=target, maximum_gross=maximum_gross
            )
            weight = gross / 2.0 / per_side
            if weight <= 0.0:
                return Book(())
            hourly_vol = np.log(close).diff().tail(7 * 24).std()
            stops = stop_from_vol(hourly_vol * np.sqrt(24.0), stop_multiple, limits=BookLimits())

            def stop_for(symbol):
                value = float(stops.get(symbol, FALLBACK_STOP))
                if not np.isfinite(value):
                    value = FALLBACK_STOP
                return min(MAX_STOP, max(MIN_STOP, value))

            positions = [
                Position(symbol, weight, stop_for(symbol)) for symbol in longs
            ] + [
                Position(symbol, -weight, stop_for(symbol)) for symbol in shorts
            ]
            positions.sort(key=lambda position: position.symbol)
            return Book(tuple(positions))

    return FundingTrend()
