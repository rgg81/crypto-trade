"""Break-even walls: the crowd's cost basis rebuilt from volume (round 3).

Every hour's dollar volume is deposited at that hour's traded price; older deposits decay at a rate
set by the coin's own turnover, so a float that recycles in three weeks gets a three-week memory
and a slow one a year. The book reads only where today's price sits inside that dollar-weighted
map, in units of the coin's own travel over the span the position is held:

    wall   surviving dollars trapped overhead, discounted by the chance the price can reach them
           inside the holding week at all (a first-passage discount, not a guess at a slope)
    floor  the same money underfoot, discounted the same way
    chew   the underfoot block against the coin's OWN selling dollars of the same span: support is
           only support when it outweighs the flow leaning on it
    far    trapped money more than one own-move overhead: an old ridge, not a queue

score = z(floor) - z(wall) + chew_weight*z(log chew) - far_weight*z(far).

Round 3 changed how the score is traded, not what it says: `per_side` extreme names, chosen from
a pool `keep_share` times wider than the book, with incumbents kept while they stay inside that
pool. The map rebuilds slowly — a wall that pays this week is mostly the same wall next week — so
paying to swap names at the strict cut buys nothing but friction, and holding them through the
strict cut is what a one-week effect re-read weekly actually means. Everything else (vol forecast
floor, stops from the coin's own vol, exposure limits, drawdown de-risking) is unchanged.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.stats import norm
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

WEEK = 24 * 7
LOOKBACK = 8760
CHEW_WEIGHT = 0.5
FAR_WEIGHT = 0.5
UNIT_WEEKS = 1.0
VOL_FLOOR = 0.35


def map_position(C, Q, B, tau, unit_weeks=None, vol_weeks=4.0, touch=True):
    """Where today's price sits inside each coin's decayed cost-basis map. Vectorised."""
    unit_weeks = UNIT_WEEKS if unit_weeks is None else unit_weeks
    n, s = C.shape
    ok = np.isfinite(C) & np.isfinite(Q) & (Q > 0) & (C > 0)
    last = np.where(ok.any(0), n - 1 - ok[:, ::-1].argmax(0), -1)
    good = last >= 24 * 12
    col = np.arange(s)
    price = np.where(good, C[np.clip(last, 0, None), col], np.nan)
    age = np.clip(((n - 1) - np.arange(n)[:, None]) - last[None, :], 0, None)
    tau = np.where(np.isfinite(tau) & (tau > 0), tau, 1.0)
    w = np.where(ok, Q * np.exp(-age / tau[None, :]), 0.0)
    total = w.sum(0)
    usable = good & np.isfinite(total) & (total > 0)

    tail = C[-int(round(WEEK * vol_weeks)):]
    with np.errstate(invalid="ignore", divide="ignore"):
        r = np.diff(np.log(np.where(np.isfinite(tail) & (tail > 0), tail, np.nan)), axis=0)
        hourly = np.sqrt(np.nanmean(np.where(np.isfinite(r), r * r, np.nan), axis=0))
    span = int(round(WEEK * unit_weeks))
    move = np.nan_to_num(hourly, nan=0.0) * np.sqrt(span)
    usable &= np.isfinite(hourly) & (move > 1e-6)

    with np.errstate(invalid="ignore", divide="ignore"):
        lp = np.log(np.where(ok & (C > 0), C, price[None, :]) / price[None, :])
    lp = np.where(ok, np.nan_to_num(lp, nan=0.0, posinf=0.0, neginf=0.0), 0.0)
    frac = np.where(usable[None, :], w / np.where(total > 0, total, 1.0)[None, :], 0.0)
    u = np.where(usable[None, :], move[None, :], 1.0)
    above = ok & (lp > 0.0)
    below = ok & ~above
    # first-passage: the odds that this week's price ever visits that basis level
    zz = np.abs(lp) / u
    touchk = np.clip(2.0 * norm.sf(zz), 0.0, 1.0) if touch else np.exp(-zz)
    sold = np.maximum(
        np.where(np.isfinite(Q[-span:]) & (Q[-span:] > 0), Q[-span:], 0.0).sum(0)
        - np.where(np.isfinite(B[-span:]) & (B[-span:] > 0), B[-span:], 0.0).sum(0), 0.0)
    chew = np.where(sold > 0.1,
                    np.einsum("hs,hs->s", w, (below & (lp >= -u)).astype(float)) / np.maximum(sold, 1e-9),
                    np.nan)
    return dict(
        wall=(frac * above * touchk).sum(0),
        floor=(frac * below * touchk).sum(0),
        far=(frac * (above & (lp > u))).sum(0),
        chew=chew,
        vol=np.where(np.isfinite(hourly), hourly, np.nan) * (24.0 ** 0.5),
        move=move,
        ok=usable,
    )


def _robust_z(values):
    med = float(np.median(values))
    mad = float(np.median(np.abs(values - med))) * 1.4826
    if not np.isfinite(mad) or mad <= 1e-12:
        return None
    return np.clip((values - med) / mad, -3.0, 3.0)


def build_strategy(configuration):
    memory_weeks = float(configuration["memory_weeks"])
    per_side = int(configuration["per_side"])
    target_vol = float(configuration["target_volatility"])
    stop_k = float(configuration["stop_k"])
    keep_share = float(configuration["keep_share"])
    long_side = float(configuration.get("long_share", 0.5))
    chew_weight = float(configuration.get("chew_weight", CHEW_WEIGHT))
    far_weight = float(configuration.get("far_weight", FAR_WEIGHT))
    unit_weeks = float(configuration.get("unit_weeks", UNIT_WEEKS))
    vol_floor = float(configuration.get("vol_floor", VOL_FLOOR))
    touch = bool(configuration.get("touch_kernel", True))

    class Strategy:
        def __init__(self):
            self.held = (set(), set())

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            close = ctx.bars("close", hours=LOOKBACK)
            qvol = ctx.bars("quote_volume", hours=LOOKBACK)
            taker = ctx.bars("taker_buy_quote_volume", hours=LOOKBACK)
            names = [m.symbol for m in ctx.universe if m.symbol in close.columns
                     and m.symbol in qvol.columns and m.symbol in taker.columns]
            if len(names) < 2 * per_side + 2:
                return Book(())
            C, Q = close[names].to_numpy(float), qvol[names].to_numpy(float)
            B = taker[names].to_numpy(float)
            with np.errstate(invalid="ignore", divide="ignore"):
                A = np.where(np.isfinite(Q) & (Q > 0), Q, np.nan)
                old, new = np.nanmedian(A, axis=0), np.nanmedian(A[-96:], axis=0)
                hurry = np.clip(np.nan_to_num(
                    np.where(old > 0, new / np.where(old > 0, old, 1.0), 1.0), nan=1.0), 0.25, 4.0)
            got = map_position(C, Q, B, memory_weeks * 24.0 / hurry,
                               unit_weeks=unit_weeks, touch=touch)
            at = np.flatnonzero(got["ok"])
            if at.size < 2 * per_side + 2:
                return Book(())

            def zof(key, log=False):
                v = got[key][at].astype(float)
                v = np.log(np.clip(v, 1e-4, None)) if log else v
                fine = np.isfinite(v)
                if int(fine.sum()) < 2 * per_side + 2:
                    return None
                zz = _robust_z(v[fine])
                if zz is None:
                    return None
                out = np.zeros(len(v))
                out[fine] = zz
                return out

            z_floor, z_wall = zof("floor"), zof("wall")
            if z_floor is None or z_wall is None:
                return Book(())
            z_chew, z_far = zof("chew", log=True), zof("far")
            score = z_floor - z_wall
            if z_chew is not None:
                score = score + chew_weight * z_chew
            if z_far is not None:
                score = score - far_weight * z_far
            best = np.argsort(score)                      # ascending: worst first
            wide = min(max(per_side, int(round(per_side * keep_share))), int(at.size))
            held_long, held_short = self.held

            def side(order, held, deep):
                """the `per_side` best of a wide pool: an incumbent is kept while it stays in it"""
                got_side = [i for i in order if names[at[i]] in held][:per_side]
                for i in order:
                    if len(got_side) >= per_side:
                        break
                    if i not in got_side:
                        got_side.append(i)
                return sorted(got_side, key=lambda i: -score[i] * deep)

            longs = side(best[::-1][:wide], held_long, 1)
            shorts = side(best[:wide], held_short, -1)
            self.held = ({names[at[i]] for i in longs}, {names[at[i]] for i in shorts})
            picked = longs + shorts
            inv = {i: 1.0 / max(float(got["vol"][at[i]]), 1e-4) for i in picked}
            lset, sset = set(longs), set(shorts)
            gl = sum(inv[i] for i in lset) or 1.0
            gs = sum(inv[i] for i in sset) or 1.0
            unit = pd.Series({names[at[i]]: (long_side if i in lset else long_side - 1.0)
                              * inv[i] / (gl if i in lset else gs) for i in picked})
            forecast = dual_window_vol(np.log(close[list(unit.index)]).diff().fillna(0.0), unit)
            forecast = max(forecast, vol_floor)
            if not np.isfinite(forecast) or forecast <= 0:
                return Book(())
            scale = min(1.0, target_vol / forecast) * drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * scale, ctx.limits)
            stops = stop_from_vol(pd.Series({names[at[i]]: float(got["vol"][at[i]]) for i in picked}),
                                  stop_k, limits=ctx.limits)
            positions = []
            for sym in sorted(weights.index):
                value = float(weights[sym])
                if abs(value) <= 1e-6:
                    continue
                positions.append(Position(sym, value, float(np.clip(
                    float(stops.get(sym, ctx.limits.max_stop)),
                    ctx.limits.min_stop, ctx.limits.max_stop))))
            return Book(tuple(positions))

    return Strategy()
