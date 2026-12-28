"""trapped_holders, round 3 final form: the reachable crowd.

Mechanism. Traded volume at a price is a crowd that holds that price as its cost. Reading that
book relative to today's price says who is sitting on losses. This version measures the crowd
with a SOFT KERNEL instead of a histogram: every past hour of quote volume is weighted by
exp(-|log(px_hour / px_now)| / kernel), so a chip counts in proportion to how close its cost is
to today's price. The score is

    vk = log( volume-weighted chips ABOVE today's price / BELOW it )   (2 years of history)

= log(trapped / in-profit). Long the coins whose recent crowd is in profit and has no reachable
overhead, short the coins whose crowd is reachable-and-underwater: the underwater crowd sells
into every rise back to its breakeven, so those coins keep lagging.

Measured on the visible trade universe (309 Mondays, weekly cross-section, rank IC vs the next
21 days): vk -0.069 (t=-4.5) inside the calm 65% of names, sign the same in 6 of 6 years
(2021..2026); -0.037 (t=-3.3) over all 40 names. The cohort split says the effect sits in the
ENTRENCHED chips (older than 120 days, IC -0.056) and not in the fresh ones (-0.029), so the
window is two years and no turnover-aging is applied: the age of a chip does not make it inert.

Calm gate: between Mondays the book cannot be adjusted and every position carries a forced 3-18%
stop, so a hot coin's stop fires on the way and the crowd thesis is never harvested. vol60 is
itself the strongest predictor in the table, so gating on it costs nothing.

Everything is a ratio of traded volumes and a rank: no price level, no dollar size, no coin name,
no date. It computes in ~30 ms from a single two-year pull of close/quote_volume, vectorised.
"""
import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

LOOK = 17280   # two years of hourly bars (the limit is 17520)
STEP = 3       # sample every 3rd hour: the score is a ratio, sampling is unbiased


def _crowd(close, qvol, lam):
    """(vk, near) per column: log(trapped/in-profit) and the share of volume near the price."""
    ok = np.isfinite(close) & np.isfinite(qvol) & (qvol > 0) & (close > 0)
    p = np.log(np.maximum(np.where(np.isfinite(close[-1]), close[-1], 1.0), 1e-12))
    cs = close[::STEP]
    qs = np.where(ok[::STEP], qvol[::STEP], 0.0)
    lv = np.where(ok[::STEP], np.log(np.maximum(cs, 1e-12)), np.nan)
    d = lv - p
    good = np.isfinite(d)
    dd = np.nan_to_num(d, nan=20.0)
    w = np.exp(-np.abs(dd) / lam)
    above = (qs * w * (good & (dd > 0))).sum(axis=0)
    below = (qs * w * (good & (dd < 0))).sum(axis=0)
    tot = np.maximum(qs.sum(axis=0), 1e-9)
    return np.log((above + 1e-9) / (below + 1e-9)), (above + below) / tot


def build_strategy(configuration):
    lam = float(configuration.get("kernel", 0.20))
    gate = float(configuration.get("calm_gate", 0.65))
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    stop_multiple = float(configuration["stop_multiple"])

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            close = ctx.bars("close", hours=LOOK)
            qvol = ctx.bars("quote_volume", hours=LOOK, symbols=list(close.columns))
            C = close.to_numpy(np.float64)
            Q = np.nan_to_num(qvol.to_numpy(np.float64), nan=0.0)
            live = np.isfinite(C[-1]) & (C[-1] > 0) & (
                (np.isfinite(C) & np.isfinite(Q) & (Q > 0) & (C > 0))[::STEP].sum(axis=0) >= 40
            )
            names = list(close.columns)
            keep_idx = [i for i, k in enumerate(live) if k]
            cols = [names[i] for i in keep_idx]
            if len(cols) < 2 * per_side:
                return Book(())
            C, Q = C[:, keep_idx], Q[:, keep_idx]
            vk, near = _crowd(C, Q, lam)
            cc = pd.DataFrame(C, index=close.index, columns=cols).ffill()
            returns = np.log(cc).diff()
            daily = returns.std() * 24**0.5
            calm = daily.rank(pct=True) <= gate
            rows = {}
            for s, v, nz in zip(cols, vk, near):
                if np.isfinite(v) and np.isfinite(nz) and daily.get(s, 0.0) > 0 and calm.get(s, True):
                    rows[s] = -float(v)
            side = max(6, min(per_side, len(rows) // 2))
            if len(rows) < 2 * side:
                return Book(())
            score = pd.Series(rows).sort_values()
            dd = daily[score.index]
            size = 1.0 / dd.clip(lower=0.002)
            shorts, longs = size[score.index[:side]], size[score.index[-side:]]
            unit = pd.concat([longs / longs.sum(), -shorts / shorts.sum()]) / 2
            scale = target / dual_window_vol(returns[score.index], unit) * drawdown_risk_scale(
                ctx.account
            )
            weights = enforce_exposure_limits(unit * min(1.0, scale), ctx.limits)
            stops = stop_from_vol(dd, stop_multiple, limits=ctx.limits)
            return Book(
                tuple(Position(c, float(w), float(stops[c])) for c, w in sorted(weights.items()))
            )

    return Strategy()
