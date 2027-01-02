"""LOUDPNESS IS RENTED.

Hourly log returns of this week's coins; the pool's common hourly move is fitted and taken out, so
each coin keeps only the part of its movement that is its own.  A coin's coupling to that common
move - its beta over a quarter - is the share of its price the pool, not its owner, is marking: the
vehicle the theme is expressed through, where the levered flow sits and where the rules force
selling.  The book is long the names that move on their own account and short the names that echo
the pool, sized in units of each coin's own leftover hourly travel.

The weights are then made neutral to the pool in cash AND in beta, so the book carries no view on
direction at all: what is left is the bill between an owned coin and a rented one.  Sizing is
inverse in the coin's own volatility, gross is scaled to a volatility target, stops come from the
coin's own week, and the drawdown governor takes risk out when the book is hurt.  Funding never
enters the score, so the same number exists in spot.
"""

import numpy as np
import pandas as pd

from booksdk import (Book, Position, drawdown_risk_scale, dual_window_vol,
                     enforce_exposure_limits, stop_from_vol)

WEEK = 168
GROSS = 0.95


def parts(closes, hours):
    """For the coins listed this week: beta to the pool's hourly move, their own leftover move."""
    close = closes.to_numpy(float)
    names = np.array(list(closes.columns), object)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(np.log(np.where(close > 0, close, np.nan)), axis=0)
    got = np.isfinite(r)
    cnt = got.sum(1)
    with np.errstate(invalid="ignore"):
        fac = np.where(cnt > 0, np.where(got, r, 0.0).sum(1) / np.maximum(cnt, 1), np.nan)
    ok = np.isfinite(fac) & (cnt >= 3)
    f = np.where(ok, fac, 0.0)
    f = f - f[ok].mean()
    drift = np.where(got.sum(0) > 0, np.where(got, r, 0.0).sum(0) / np.maximum(got.sum(0), 1), 0.0)
    y = np.where(got, r, 0.0) - drift
    den = float((f * f)[ok].sum())
    beta = np.where(den > 0, (y * f[:, None])[ok].sum(0) / max(den, 1e-12), 1.0)
    beta = np.clip(np.nan_to_num(beta, nan=1.0), 0.05, 4.0)
    resid = np.where(ok[:, None], y - beta * f[:, None], 0.0)
    back = resid[-min(hours, len(resid)):]
    sd = np.sqrt((back ** 2).mean(0))
    keep = np.isfinite(close[-1]) & (got.sum(0) >= int(0.5 * hours)) & (sd > 0)
    return names[keep], beta[keep], resid[:, keep], sd[keep]


def build_strategy(configuration):
    weeks = float(configuration["weeks"])
    per_side = int(configuration["per_side"])
    vol_target = float(configuration["vol_target"])
    stop_mult = float(configuration["stop_mult"])
    hours = int(round(weeks * WEEK))

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            names, beta, resid, sd = parts(ctx.bars("close", hours=min(17520, hours + 4 * WEEK)),
                                           hours)
            if len(names) < 10:
                return Book(())
            with np.errstate(invalid="ignore", divide="ignore"):
                score = -np.log(beta)
                score = np.clip((score - score.mean()) / (score.std() + 1e-15), -3, 3)
            sigma = sd * 24 ** 0.5
            take = np.argsort(-score)
            if per_side * 2 < len(names):
                take = np.concatenate([take[:per_side], take[-per_side:]])
            nm, sc, bt, sg = names[take], score[take], beta[take], sigma[take]
            # linear in the coupling, damped by the coin's own travel, then stripped of cash and of
            # the pool so that nothing is left but the relative bill.
            w = sc / np.sqrt(sg / np.median(sg))
            med = np.median(np.abs(w))
            w = np.clip(w, -3 * med, 3 * med)
            A = np.column_stack([np.ones(len(w)), bt])
            w = w - A @ np.linalg.lstsq(A, w, rcond=None)[0]
            gross = float(np.abs(w).sum())
            if gross <= 1e-9:
                return Book(())
            unit = w / gross
            hist = pd.DataFrame(resid[-5 * WEEK:][:, take], columns=nm)
            vol = dual_window_vol(hist.fillna(0.0), pd.Series(unit, index=nm))
            scale = min(1.0, vol_target / max(vol, 1e-9)) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(pd.Series(unit, index=nm) * GROSS * scale, ctx.limits)
            stops = stop_from_vol(pd.Series(sg, index=nm), stop_mult, limits=ctx.limits)
            return Book(tuple(Position(str(c), float(v), float(np.clip(stops[c], ctx.limits.min_stop,
                                                                       ctx.limits.max_stop)))
                              for c, v in sorted(weights.items()) if abs(v) > 1e-9))

    return Strategy()
