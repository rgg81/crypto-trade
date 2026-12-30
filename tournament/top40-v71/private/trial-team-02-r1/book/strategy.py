"""Absorption asymmetry: which side outlasts forced flow.

Each hour a coin may suffer a 'shock': an hourly move far outside its own recent hourly
return scale, carried by volume far above its own typical volume, with one-sided
aggressive taker flow (taker-buy share extreme). A down-shock is forced selling
(liquidated longs); if the drop is bought back within a day, sticky capital absorbed it.
An up-shock is forced buying (squeezed shorts); if the pop is given back within a day,
durable sellers capped it. Score = mean bought-back share of down-shocks minus mean
given-back share of up-shocks, over a trailing ~6 week window. Long high scores
(dips absorbed), short low scores (pops sold, dips not absorbed).
"""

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

WINDOW = 1008   # ~6 weeks of hourly bars for shock history
REVERT = 24     # hours allowed for a shock to be absorbed / given back


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    k_sigma = float(configuration["k_sigma"])
    vol_mult = float(configuration["vol_mult"])
    taker_dev = float(configuration["taker_dev"])

    def absorption(close, qv, taker_buy):
        logc = np.log(close.astype(np.float64))
        r = logc.diff()
        sd = r.rolling(168, min_periods=60).std()
        medqv = qv.rolling(336, min_periods=120).median().astype(np.float64)
        imb = (taker_buy.astype(np.float64) / qv.astype(np.float64)).where(qv > 0)
        imu = imb.rolling(336, min_periods=120).mean()
        isd = imb.rolling(336, min_periods=120).std()
        imb_z = (imb - imu) / isd
        rec = logc.shift(-REVERT) - logc          # what happened in the day after hour t
        dn = (r < -k_sigma * sd) & (qv > vol_mult * medqv) & (imb_z < -taker_dev)
        up = (r > k_sigma * sd) & (qv > vol_mult * medqv) & (imb_z > taker_dev)
        a_dn = (rec / (-r)).clip(0.0, 2.0)        # share of the drop bought back
        a_up = ((-rec) / r).clip(0.0, 2.0)        # share of the pop given back
        dn = dn & a_dn.notna()
        up = up & a_up.notna()
        tail = WINDOW
        vdn = dn * a_dn
        vup = up * a_up
        P = 2.0
        sc = ((vdn.tail(tail).sum() + 0.5 * P) / (dn.tail(tail).sum() + P)
              - (vup.tail(tail).sum() + 0.5 * P) / (up.tail(tail).sum() + P))
        return sc, r

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            need = WINDOW + REVERT + 400
            universe = [u.symbol for u in ctx.universe]
            close = ctx.bars("close", hours=need)
            qv = ctx.bars("quote_volume", hours=need)
            tb = ctx.bars("taker_buy_quote_volume", hours=need)
            cols = [c for c in universe if c in close.columns]
            if len(cols) < 2 * per_side:
                return Book(())
            close, qv, tb = close[cols], qv[cols], tb[cols]
            good = close.notna().tail(WINDOW).sum() >= 0.6 * WINDOW
            qv = qv.where(qv > 0)
            good &= qv.tail(WINDOW).notna().sum() >= 0.4 * WINDOW
            close, qv, tb = close.loc[:, good], qv.loc[:, good], tb.loc[:, good]
            if close.shape[1] < 2 * per_side:
                return Book(())
            score, returns = absorption(close, qv, tb.fillna(0.0))
            daily = returns.std() * 24**0.5
            live = daily.index[(daily > 0) & score.notna()]
            score = score[live].sort_values()
            if len(live) < 2 * per_side:
                return Book(())
            shorts, longs = score.index[:per_side], score.index[-per_side:]
            size = 1.0 / daily[list(longs) + list(shorts)]
            unit = pd.concat(
                [pd.Series(size[longs] / size[longs].sum() / 2.0, index=longs),
                 pd.Series(-size[shorts] / size[shorts].sum() / 2.0, index=shorts)]
            )
            scale = target / dual_window_vol(returns, unit) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * min(1.0, scale), ctx.limits)
            stops = stop_from_vol(daily, 3.0, limits=ctx.limits)
            return Book(
                tuple(Position(c, float(w), float(stops[c])) for c, w in sorted(weights.items()))
            )

    return Strategy()
