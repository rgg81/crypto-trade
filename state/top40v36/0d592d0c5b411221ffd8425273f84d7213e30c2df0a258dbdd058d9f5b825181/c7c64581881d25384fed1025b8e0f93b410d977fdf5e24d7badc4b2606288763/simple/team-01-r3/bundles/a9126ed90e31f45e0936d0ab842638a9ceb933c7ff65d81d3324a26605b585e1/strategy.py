from __future__ import annotations

import numpy as np
import pandas as pd

from t36sdk import Book, Position, funding_annualised


def _neutral_gross(close: pd.DataFrame, longs, shorts, *, target: float, maximum: float) -> float:
    """Scale a long/short book to a target using the held spread's recent volatility."""
    if not longs or not shorts:
        return 0.0
    returns = np.log(close.where(close > 0.0)).diff().tail(168)
    if returns.empty:
        return 0.0
    long_ret = returns[returns.columns.intersection(longs)].mean(axis=1)
    short_ret = returns[returns.columns.intersection(shorts)].mean(axis=1)
    spread = long_ret - short_ret
    spread = spread.replace([np.inf, -np.inf], np.nan).dropna()
    if len(spread) < 48:
        return 0.0
    vol = float(spread.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(vol) or vol <= 0.0:
        return 0.0
    return float(max(0.0, min(maximum, target / vol)))


def _adverse_discount(close: pd.DataFrame, threshold: float, floor: float) -> float:
    """Cut size in the crash-like high-volatility state where funding carry is fragile."""
    if len(close) < 336:
        return 1.0
    returns = np.log(close.where(close > 0.0)).diff().tail(336)
    basket = returns.mean(axis=1).dropna()
    if len(basket) < 168:
        return 1.0
    vol = float(basket.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(vol) or vol <= 0.0:
        return 1.0
    if vol <= threshold:
        return 1.0
    excess = (vol - threshold) / max(threshold, 1e-12)
    return float(max(floor, 1.0 / (1.0 + excess)))


def build_strategy(configuration):
    funding_days = int(configuration.get("funding_days", 8))
    lookback_hours = int(configuration.get("lookback_hours", 336))
    vol_hours = int(configuration.get("vol_hours", 168))
    per_side = int(configuration.get("per_side", 10))
    vol_target = float(configuration.get("vol_target", 0.06))
    max_gross = float(configuration.get("max_gross", 0.90))
    minimum_gross = float(configuration.get("min_gross", 0.05))
    stop_distance = float(configuration.get("stop_distance", 0.10))
    rebalance_days = int(configuration.get("rebalance_days", 7))
    keep_extra = int(configuration.get("keep_extra", 4))
    stress_threshold = float(configuration.get("stress_vol_threshold", 1.10))
    stress_floor = float(configuration.get("stress_floor", 0.35))

    state = {"next_rebalance": None}

    class HysteresisFundingCarry:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * per_side:
                return Book(())
            when = ctx.decision_time
            previous = ctx.previous_book
            if previous is not None and previous.positions:
                if state["next_rebalance"] is not None and when < state["next_rebalance"]:
                    return previous

            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding.empty:
                return previous if previous is not None else Book(())
            score = funding_annualised(funding, days=funding_days)
            close = ctx.bars("close", hours=lookback_hours, symbols=universe)
            if close.empty:
                return previous if previous is not None else Book(())
            close = close.ffill().dropna(axis=1, how="any")
            score = score.reindex(close.columns).replace([np.inf, -np.inf], np.nan).dropna()
            if len(score) < 2 * per_side:
                return previous if previous is not None else Book(())

            ranked = score.sort_values(ascending=True)
            long_pool = list(ranked.index[: per_side + keep_extra])
            short_pool = list(ranked.index[-(per_side + keep_extra):][::-1])
            previous_longs = []
            previous_shorts = []
            if previous is not None:
                for position in previous.positions:
                    if position.weight > 0.0 and position.symbol in long_pool:
                        previous_longs.append(position.symbol)
                    elif position.weight < 0.0 and position.symbol in short_pool:
                        previous_shorts.append(position.symbol)
            longs = list(dict.fromkeys(previous_longs))
            for symbol in long_pool:
                if len(longs) >= per_side:
                    break
                if symbol not in longs:
                    longs.append(symbol)
            shorts = list(dict.fromkeys(previous_shorts))
            for symbol in short_pool:
                if len(shorts) >= per_side:
                    break
                if symbol not in shorts:
                    shorts.append(symbol)
            if len(longs) < per_side or len(shorts) < per_side:
                return previous if previous is not None else Book(())

            held_close = close[close.columns.intersection(longs + shorts)]
            gross = _neutral_gross(
                held_close, longs, shorts, target=vol_target, maximum=max_gross
            )
            if gross < minimum_gross:
                gross = minimum_gross
            gross *= _adverse_discount(close, stress_threshold, stress_floor)
            gross = float(min(max_gross, max(0.0, gross)))
            if gross <= 0.0:
                return Book(())
            size = gross / (2.0 * per_side)
            positions = [Position(symbol, size, stop_distance) for symbol in longs]
            positions += [Position(symbol, -size, stop_distance) for symbol in shorts]
            state["next_rebalance"] = when + pd.Timedelta(days=rebalance_days)
            return Book(tuple(positions))

    return HysteresisFundingCarry()
