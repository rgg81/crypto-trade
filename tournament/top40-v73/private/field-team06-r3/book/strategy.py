"""Coins changed hands - and WHICH SIDE OF THE MOVE they changed hands.

Per coin, in its own units against its own history (own hourly log-coin-volume IQR):
  l_up / l_dn = surprise of median hourly coin-volume over the last `recent` hours, computed
                on rising hours only / on falling hours only (branch medians vs branch history);
  A = l_up - l_dn -> distribution into strength (A high, short) vs capitulation answered by
                     coins (A low, long).
score = -(w_asy * rank(A) + (1 - w_asy) * rank(l_all)); long the quiet-by-this-measure,
short the ones passing the float into strength. A is orthogonal to the churn LEVEL
(rankwise corr ~0.07): it names WHO handed the coins over, not HOW MANY.
"""

from __future__ import annotations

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

LOOK = 17520


def _surp(v_rec, v_hist):
    """log(median recent / median hist) scaled by hist log-IQR; NaN if too few hours."""
    n_rec = np.isfinite(v_rec).sum(0)
    n_hist = np.isfinite(v_hist).sum(0)
    med_r = np.nanmedian(v_rec, axis=0)
    med_h = np.nanmedian(v_hist, axis=0)
    lg_h = np.log(np.where(np.isfinite(v_hist) & (v_hist > 0), v_hist, np.nan))
    q = np.nanpercentile(lg_h, [25, 75], axis=0)
    iqr = q[1] - q[0]
    out = np.where(
        (iqr > 1e-6) & (med_h > 0) & (med_r > 0) & (n_rec >= 12) & (n_hist >= 120),
        np.log(med_r / np.maximum(med_h, 1e-12)) / np.maximum(iqr, 1e-6),
        np.nan,
    )
    return out


def build_strategy(configuration):
    recent = int(round(float(configuration["recent_hours"])))
    w_asy = float(configuration.get("w_asy", 1.0))
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    skip = int(configuration.get("skip_quiet", 0))
    stop_multiple = 3.0

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            close = ctx.bars("close", hours=LOOK)
            unit = ctx.bars("volume", hours=LOOK)
            nT = len(close)
            cl = close.to_numpy(np.float64)
            good = np.isfinite(cl) & (cl > 0)
            need = max(900, recent + 300)
            keep = np.flatnonzero(good.sum(0) >= need)
            if keep.size < 2 * per_side + 3:
                return Book(())
            cl, gd = cl[:, keep], good[:, keep]
            last = np.where(gd, np.arange(nT)[:, None], 0)
            np.maximum.accumulate(last, axis=0, out=last)
            fcl = cl[last, np.arange(keep.size)[None, :]]
            lg = np.log(fcl)
            ret = np.full_like(lg, np.nan)
            ret[1:] = np.diff(lg, axis=0)
            uu = unit.to_numpy(np.float64)[:, keep]
            vv = np.where(np.isfinite(uu) & (uu > 0), uu, np.nan)
            split = nT - recent
            hs = np.arange(0, max(split - 1, 240), 3)  # the coin's own hourly distribution
            hr = ret[hs]
            rr = ret[split:]
            live_h = np.isfinite(hr)
            vh = vv[hs]
            vr = vv[split:]
            up_h, dn_h = live_h & (hr > 0), live_h & (hr < 0)
            up_r, dn_r = np.isfinite(rr) & (rr > 0), np.isfinite(rr) & (rr < 0)
            l_all = _surp(vr, vh)
            l_up = _surp(np.where(up_r, vr, np.nan), np.where(up_h, vh, np.nan))
            l_dn = _surp(np.where(dn_r, vr, np.nan), np.where(dn_h, vh, np.nan))
            a = l_up - l_dn
            sd = np.nanstd(np.where(live_h, hr, np.nan), axis=0)
            use = np.isfinite(l_all) & np.isfinite(sd) & (sd > 1e-9)
            if use.sum() < 2 * per_side + 2:
                return Book(())
            pos = np.flatnonzero(use)
            lvl = l_all[pos]
            aa = a[pos]
            fill = np.nanmedian(aa) if np.isfinite(aa).any() else 0.0
            aa = np.where(np.isfinite(aa), aa, fill)

            def rank(x):  # cross-sectional percentile rank, scale-free mix
                o = np.argsort(np.argsort(x))
                return o / max(len(x) - 1, 1)

            score = -(w_asy * rank(aa) + (1.0 - w_asy) * rank(lvl))
            order = np.argsort(score)          # ascending: short candidates first
            desc = order[::-1]
            longs = desc[skip:][:per_side]
            shorts = order[skip:][:per_side]
            pick = np.concatenate([longs, shorts])
            sd_p = sd[pos][pick]
            daily = np.clip(sd_p * np.sqrt(24.0), 1e-3, 1.0)
            size = 1.0 / daily
            nl = len(longs)
            lw, sw = size[:nl], size[nl:]
            w = np.concatenate([lw / max(lw.sum(), 1e-9), -sw / max(sw.sum(), 1e-9)]) / 2.0
            syms = [list(close.columns)[keep[i]] for i in pos[pick]]
            weights = pd.Series(w, index=syms)
            hist = pd.DataFrame(
                ret[split - 336:, pos[pick]], index=close.index[split - 336:], columns=syms
            )
            vol = dual_window_vol(hist.fillna(0.0), weights)
            scale = min(1.0, target / max(vol, 1e-6)) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(weights * scale, ctx.limits)
            if weights.abs().sum() < 1e-6:
                return Book(())
            daily_held = pd.Series(daily, index=syms).reindex(weights.index).to_numpy(float)
            stops = stop_from_vol(pd.Series(daily_held, index=weights.index), stop_multiple,
                                  limits=ctx.limits)
            positions = tuple(
                Position(sym, float(wei), float(stops[sym]))
                for sym, wei in sorted(weights.items())
                if abs(wei) > 1e-4
            )
            return Book(positions) if positions else Book(())

    return Strategy()
