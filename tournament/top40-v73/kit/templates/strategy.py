"""A book that follows every rule and knows nothing: its signal is a dice roll."""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    stop_multiple = float(configuration["stop_multiple"])

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            close = ctx.bars("close", hours=672)
            close = close.loc[:, close.notna().all()]
            returns = np.log(close).diff()
            daily = returns.std() * 24**0.5
            close, daily = close.loc[:, daily > 0], daily[daily > 0]
            if close.shape[1] < 2 * per_side:
                return Book(())
            # The signal: a dice roll per coin, new every week.
            score = pd.Series(ctx.rng().normal(size=len(daily)), daily.index).sort_values()
            size = 1 / daily
            shorts, longs = size[score.index[:per_side]], size[score.index[-per_side:]]
            unit = pd.concat([longs / longs.sum(), -shorts / shorts.sum()]) / 2
            # The size: a volatility forecast, and less after losses.
            scale = target / dual_window_vol(returns, unit) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * min(1.0, scale), ctx.limits)
            stops = stop_from_vol(daily, stop_multiple, limits=ctx.limits)
            return Book(
                tuple(Position(c, float(w), float(stops[c])) for c, w in sorted(weights.items()))
            )

    return Strategy()
