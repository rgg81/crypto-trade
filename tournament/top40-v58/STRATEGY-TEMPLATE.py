"""V58 participant strategy template: two-layer risk-controlled cross-sectional book.

Demonstrates the baseline V58 risk-management contract:
- Cross-sectional long/short ranking (balanced legs, |net| <= 0.45, |net|/gross <= 0.48).
- Layer 1 (position risk): volatility-adaptive stop losses via stop_from_vol(..., limits=ctx.limits).
- Layer 2 (portfolio risk): causal equity-curve drawdown throttle (drawdown_risk_scale(ctx.account))
  and dual-window portfolio volatility targeting (dual_window_vol: max 7d/21d).
"""

import numpy as np
import pandas as pd

from t58sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)


def build_strategy(configuration):
    lookback = int(configuration.get("lookback_hours", 672))
    horizon = int(configuration.get("momentum_hours", 168))
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.06))
    maximum_gross = float(configuration.get("max_gross", 0.75))

    class RiskManagedTemplate:
        def decide(self, ctx):
            if getattr(ctx.account, "halted", False):
                return Book(())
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

            unit = pd.Series(0.0, index=longs + shorts, dtype=float)
            unit.loc[longs] = 0.5 / float(per_side)
            unit.loc[shorts] = -0.5 / float(per_side)

            returns = np.log(close.where(close > 0.0) / close.where(close > 0.0).shift(1))
            pvol = dual_window_vol(returns, unit)
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20)
            eff_target = target * dd_scale
            gross = min(maximum_gross, float(ctx.limits.gross), eff_target / max(pvol, 1e-6))
            weights = enforce_exposure_limits(unit * gross, ctx.limits)
            if weights.empty:
                return Book(())

            daily_vol = returns[list(weights.index)].tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            positions = [
                Position(symbol, float(weight), float(stops.get(symbol, default_stop)))
                for symbol, weight in sorted(weights.items())
            ]
            return Book(tuple(positions))

    return RiskManagedTemplate()
