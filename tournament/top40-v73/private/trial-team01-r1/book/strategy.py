"""The price no one wanted: reversion of forced-flow dislocations.

Per coin, quiet hours are those whose quote_volume and trade count sit near the
coin's own hour-of-day norm; surge hours are those at several times that norm.
The quiet-hours VWAP of the last weeks is the price willing traders kept agreeing
to; the signal is the signed gap of the current close to it.  Long the coins most
below their quiet VWAP (the concession taken by someone who was obeying a price,
not choosing one), short those most above it.  Forced flow is price-inelastic and
finite: it crosses an empty book, pays the concession, and is spent; the market
maker who absorbed it is repaid when the price returns to where normal flow
clears, which is where this book stands.

Sizing is inverse to the coin's own hourly volatility, so the bet is on the
dislocation and not on the coin's temp, and so the stop sits several weekly
sigmas away instead of being swept by noise.  The exhaustion check (surge-hour
dollars of the last week back inside their normal band) is a weight bonus, never
a gate: measured per unit of exposure a spent dislocation pays more, but a hard
gate leaves the book without breadth.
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

H = 24


def build_strategy(configuration):
    look_hours = int(configuration["look_hours"])          # gap / norm window
    per_side = int(configuration["per_side"])              # coins per side
    target = float(configuration["forecast_volatility"])   # book vol target
    stop_mult = float(configuration["stop_multiple"])      # stop = k * weekly vol
    bonus = float(configuration["exhaust_bonus"])          # extra weight if surge spent

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            L = look_hours - (look_hours % H)
            close = ctx.bars("close", hours=L)
            qvol = ctx.bars("quote_volume", hours=L)
            trades = ctx.bars("trades", hours=L)
            if close.shape[1] < 2 * per_side:
                return Book(())
            c = close.to_numpy(np.float32)
            q = qvol.to_numpy(np.float32)
            t = trades.to_numpy(np.float32)
            ok = np.isfinite(c) & np.isfinite(q) & np.isfinite(t) & (q > 0) & (c > 0)
            D = L // H
            with np.errstate(all="ignore"):
                nqv = np.nanmedian(np.where(ok, q, np.nan).reshape(D, H, -1), axis=0)
                ntr = np.nanmedian(np.where(ok, t, np.nan).reshape(D, H, -1), axis=0)
            full = np.isfinite(nqv).all(axis=0) & np.isfinite(ntr).all(axis=0)
            nq = np.tile(nqv, (D, 1))
            nt = np.tile(ntr, (D, 1))
            quiet = ok & (q <= 1.5 * nq) & (t <= 1.5 * nt)
            surge = ok & (q >= 2.5 * nq)
            qf = np.where(quiet, np.nan_to_num(q), 0.0)
            qs = qf.sum(axis=0)
            last_c = c[-1]
            ret = np.diff(np.log(np.where(ok, c, np.nan)), axis=0)
            with np.errstate(all="ignore"):
                vwap = (qf * np.nan_to_num(c)).sum(axis=0) / np.maximum(qs, 1e-9)
                gap = last_c / vwap - 1.0
                dvol = np.nanstd(ret, axis=0) * (H ** 0.5)
            qw = np.where(ok[-H * 7:], np.nan_to_num(q[-H * 7:]), 0.0)
            sw = np.where(surge[-H * 7:], np.nan_to_num(q[-H * 7:]), 0.0)
            spent = sw.sum(axis=0) <= 0.03 * np.maximum(qw.sum(axis=0), 1e-9)
            good = (
                full & (ok.mean(axis=0) > 0.6) & np.isfinite(last_c) & (last_c > 0)
                & (qs > 0) & np.isfinite(gap) & np.isfinite(dvol) & (dvol > 0)
            )
            gi = np.flatnonzero(good)
            if gi.size < 2 * per_side:
                return Book(())
            syms = np.asarray(list(close.columns))[gi]
            gp, dv, sp = gap[gi], dvol[gi], spent[gi]
            order = np.lexsort((dv, gp))                     # tie-break on the calmer coin
            take = np.concatenate([order[:per_side], order[-per_side:]])
            w = (1.0 + bonus * sp[take]) / np.maximum(dv[take], 1e-6)
            sign = np.concatenate([np.ones(per_side), -np.ones(per_side)])
            tot = np.array([w[sign > 0].sum(), w[sign < 0].sum()])
            names = [str(s) for s in syms[take]]
            unit = pd.Series(sign * w / np.where(sign > 0, tot[0], tot[1]) / 2.0, index=names)
            hist = pd.DataFrame(ret[:, gi][:, take], index=close.index[1:], columns=names)
            book_vol = dual_window_vol(hist, unit)
            scale = min(1.0, target / max(book_vol, 1e-9)) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * scale, ctx.limits)
            stops = stop_from_vol(pd.Series(dv, index=[str(s) for s in syms], dtype="float64"),
                                  stop_mult, limits=ctx.limits)
            lo, hi = float(ctx.limits.min_stop), float(ctx.limits.max_stop) * (1.0 - 1e-6)
            return Book(
                tuple(Position(s, float(v), float(min(max(float(stops[s]), lo), hi)))
                      for s, v in sorted(weights.items()) if abs(v) > 1e-6)
            )

    return Strategy()
