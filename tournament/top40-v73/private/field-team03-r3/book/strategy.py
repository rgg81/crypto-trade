"""Clockwork dollars rent the price; decided dollars buy it -- read as flow COMPOSITION.

What the book reads, per coin, from its own trailing `history_days` of hourly bars. For every
hour-of-day cell h of that history we regress the coin's traded dollars and its traded trade-COUNTS
on the size of its own beyond-pool hourly move x_h:

    q_h ~ a_h + b_h*|x_h|        n_h ~ c_h + d_h*|x_h|        tb_h ~ ab_h + ...

a_h is what traded when the coin was NOT moving: flow that keeps arriving whatever the price does -
unlock plans, treasury and miner conversions, mandates rebalanced on a rule, subscription fills on a
clock, settlement resets. b_h*|x| is what arrived BECAUSE the price moved. Nothing the score uses is
a dollar level, a price, or a drift; every leg is a RATIO of fitted quantities, so the same number
exists in spot and in futures:

  share    the fraction of the coin's dollars that stay on the clock instead of arriving with the
           move. Each hour's a_h and b_h are divided by the coin's own daily average first, so the
           leg reads the SHAPE of its day (how much of its turnover is time-driven), not how big it
           is. This is the leg whose sign repeated in all five futures blocks and three of four spot
           blocks once next-week returns were measured against the pool AVERAGE - what the official
           score removes - instead of the median (lab/legs_mean.py, lab/cand3.py).
  pclk     log(dollars per trade among plan dollars) - log(dollars per trade among reaction
           dollars). An unlock schedule or a drip mandate prints many small fills; a swarm prints a
           few large ones. This leg asks WHO is in the room, and only the trade-count channel can
           answer it: a dollar-volume series alone cannot separate a hundred small scheduled fills
           from two institutional clips.
  planbuy  the SIGN of the clockwork dollars (taker-buy share of a_h): is the calendar net buying or
           net selling? A scheduled buyer and a scheduled payer are opposite exposures.

Deliberately absent: drift weighted by dollars. Round 2's book split the coin's 4-6 week drift into
the part earned in its clockwork hours and the part earned in its reaction hours. That leg is why
the book moved like another team's, it is a volume-level reading in disguise, and it was statistically
degenerate for most coin-weeks in the later blocks (the hour's move rarely reached that hour's own
zero-move level, so the two components were not separable). Here the coin's drift is a GUARD only,
never a ranking input:

  - never fade a name inside a live run (4-week beyond-pool move above a threshold, or a hot week);
  - never buy a knife (the same guard on the downside);
  - a few weeks of cool-off after a stop: the concession was already paid, do not pay it twice;
  - a hysteresis band around the current roster, so weights move when composition moved and not when
    cross-sectional noise shuffled the ranking (this alone cut turnover from ~13 to ~4 per year);
  - in a pool-wide melt-up (breadth at its own trailing four-month 85th percentile) it is the QUIET
    LONG leg that dies - measured directly on that block: long-only -1.47 while short-only +0.38 -
    so the long budget shrinks toward the flat book and the fade side is left alone. Round 2 shrank
    the fade side instead, which was backwards.

Weights are inverse-sqrt-volatility within each side, the book is volatility-targeted and
drawdown-scaled, and every position carries a volatility-derived stop.
"""

import math

import numpy as np
import pandas as pd
from booksdk import (Book, Position, drawdown_risk_scale, dual_window_vol,
                     enforce_exposure_limits, stop_from_vol)

DAY = 24
STOP_K = 12.0


def _composition(close, qv, tr, tb, days):
    """Hour-by-hour plan-versus-reaction split of each coin's dollars AND of its trade counts."""
    C = close.to_numpy(dtype=float)
    Q = qv.to_numpy(dtype=float)
    N = tr.to_numpy(dtype=float)
    B = tb.to_numpy(dtype=float)
    n = C.shape[1]
    with np.errstate(all="ignore"):
        rr = np.log(np.maximum(C[1:], 1e-12) / np.maximum(C[:-1], 1e-12))
    ok = (np.isfinite(C[1:]) & np.isfinite(C[:-1]) & (C[1:] > 0) & (C[:-1] > 0)
          & np.isfinite(Q[1:]))
    r = np.full_like(C, np.nan)
    r[1:] = np.where(ok, rr, np.nan)
    good = np.isfinite(r) & np.isfinite(Q) & (Q > 0)
    cnt = good.sum(1)
    avg = np.where(cnt > 3, np.nan_to_num(r).sum(1) / np.maximum(cnt, 1), 0.0)
    rex = np.where(good, r - avg[:, None], np.nan)
    sigma = np.nanstd(rex, axis=0)
    ax = np.abs(np.nan_to_num(rex))

    G = good.reshape(days, DAY, n).astype(float)
    X = ax.reshape(days, DAY, n)
    k = np.maximum(G.sum(0), 1.0)
    xbar = X.sum(0) / k
    enough = G.sum(0) >= max(6, days // 4)
    S0 = X.sum(0) / k
    S1 = np.maximum((X * X).sum(0) / k - S0 * S0, 1e-9)

    A = np.full((DAY, n), np.nan)       # dollars with no move    (plan dollars)
    Bb = np.zeros((DAY, n))             # dollars per unit move   (reaction dollars)
    Cc = np.full((DAY, n), np.nan)      # trades with no move     (plan fills)
    Dd = np.zeros((DAY, n))             # trades per unit move    (reaction fills)
    AB = np.zeros((DAY, n))             # taker-buy dollars with no move
    for cube, oa, ob in ((Q, A, Bb), (N, Cc, Dd), (B, np.zeros((DAY, n)), AB)):
        D = np.where(good, np.maximum(np.nan_to_num(cube), 0.0), 0.0).reshape(days, DAY, n)
        sy = D.sum(0) / k
        bb = ((D * X).sum(0) / k - S0 * sy) / S1
        oa[...] = np.where(enough, sy - bb * S0, np.nan)
        ob[...] = np.where(enough, bb, 0.0)

    idx = np.arange(days * DAY) % DAY
    live = np.isfinite(rex)
    an = A / np.maximum(np.nanmean(np.where(np.isfinite(A), A, np.nan), axis=0)[None, :], 1e-12)
    bn = Bb / np.maximum(np.nanmean(np.where(np.isfinite(Bb), Bb, np.nan), axis=0)[None, :], 1e-12)
    wa = np.clip(np.nan_to_num(an[idx], nan=0.0), 0.0, 5.0)
    wb = np.clip(np.nan_to_num(bn[idx], nan=0.0), 0.0, 5.0) * ax
    ta = np.where(live, wa, 0.0).sum(0)
    td = np.where(live, wb, 0.0).sum(0)
    share = ta / np.maximum(ta + td, 1e-12)

    PA = np.maximum(np.nan_to_num(A), 0.0).sum(0)
    PD = (np.maximum(np.nan_to_num(Bb), 0.0) * xbar).sum(0)
    PC = np.maximum(np.nan_to_num(Cc), 0.0).sum(0)
    DD = (np.maximum(np.nan_to_num(Dd), 0.0) * xbar).sum(0)
    with np.errstate(all="ignore"):
        pclk = (np.log(np.maximum(PA / np.maximum(PC, 1e-9), 1e-9))
                - np.log(np.maximum(PD / np.maximum(DD, 1e-9), 1e-9)))
    pclk = np.where(np.isfinite(pclk) & ((PA + PD) > 0), pclk, np.nan)

    Apos, Bpos = np.maximum(np.nan_to_num(A), 0.0), np.maximum(np.nan_to_num(AB), 0.0)
    tot = Apos.sum(0)
    planbuy = np.where(tot > 0,
                       np.clip((2.0 * Bpos.sum(0) - tot) / np.maximum(tot, 1e-12), -1.0, 1.0),
                       np.nan)

    xw = np.where(good, np.nan_to_num(rex), 0.0).reshape(days, DAY, n)
    t4 = xw[max(0, days - 28):].sum((0, 1)) / np.where(sigma > 0, sigma * math.sqrt(DAY * 28), np.nan)
    t1 = xw[max(0, days - 7):].sum((0, 1)) / np.where(sigma > 0, sigma * math.sqrt(DAY * 7), np.nan)
    daily = np.nanstd(np.where(np.isfinite(r), r, np.nan), axis=0) * math.sqrt(DAY)
    out = dict(share=share, pclk=pclk, planbuy=planbuy, t4=t4, t1=t1, daily=daily)
    return {kk: pd.Series(np.asarray(vv, dtype=float), index=close.columns)
            for kk, vv in out.items()}


def build_strategy(configuration):
    days = int(configuration["history_days"])
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    w_clip = float(configuration.get("clip_weight", -0.5))
    w_buy = float(configuration.get("buy_weight", 0.6))
    sbud = float(configuration.get("short_budget", 0.5))
    guard = float(configuration.get("guard_z", 2.2))
    band = int(configuration.get("hold_band", 4))
    cool = int(configuration.get("cooloff", 3))
    melt = float(configuration.get("melt_floor", 0.25))

    class Strategy:
        def __init__(self):
            self.breadth = []
            self.blocked = {}

        def decide(self, ctx):
            """Read this coin set's flow composition, then build the book from it."""
            if ctx.account.halted:
                return Book(())
            try:
                hours = days * DAY
                close = ctx.bars("close", hours=hours)
                qv = ctx.bars("quote_volume", hours=hours)
                tr = ctx.bars("trades", hours=hours)
                tb = ctx.bars("taker_buy_quote_volume", hours=hours)
                have = qv.notna().sum() >= hours * 0.75
                close, qv, tr, tb = (x.loc[:, have] for x in (close, qv, tr, tb))
                if close.shape[1] < 2 * per_side:
                    return Book(())
                feat = _composition(close, qv, tr, tb, days)
                return self._book(ctx, feat, close)
            except Exception:
                return Book(())

        def _book(self, ctx, f, close):
            keep = (np.isfinite(f["share"]) & np.isfinite(f["pclk"]) & np.isfinite(f["planbuy"])
                    & np.isfinite(f["t4"]) & np.isfinite(f["daily"]) & (f["daily"] > 0))

            def z(s):
                s = s.where(keep)
                sd = s.std()
                return ((s - s.mean()) / (sd if sd and sd > 0 else 1.0)).fillna(0.0)

            score = z(f["share"]) + w_clip * z(f["pclk"]) + w_buy * z(f["planbuy"])
            score = score.where(keep).dropna()
            if len(score) < 2 * per_side:
                return Book(())

            held = {p.symbol: p.weight for p in (ctx.previous_book.positions
                                                 if ctx.previous_book else ())}
            livep = {p.symbol for p in ctx.account.positions}
            for s in list(self.blocked):
                self.blocked[s] -= 1
                if self.blocked[s] <= 0:
                    del self.blocked[s]
            for s in held:
                if s not in livep and s not in self.blocked:
                    self.blocked[s] = cool
            t4, t1 = f["t4"].reindex(score.index), f["t1"].reindex(score.index)
            elig = score[~score.index.isin(self.blocked)]
            e4, e1 = t4.reindex(elig.index), t1.reindex(elig.index)
            longs_ok = elig[e4 > -guard]
            shorts_ok = elig[~((e4 > guard) | ((e4 > 0) & (e1 > 0)))]

            def pick(avail, wanted, previous, high):
                ranked = list(avail.sort_values(ascending=not high).index)
                pos = {s: i for i, s in enumerate(ranked)}
                kept = [s for s in sorted(previous, key=lambda x: pos.get(x, 10 ** 9))
                        if pos.get(s, 10 ** 9) < wanted + band][:wanted]
                return kept + [s for s in ranked if s not in kept][:wanted - len(kept)]

            longs = pick(longs_ok, per_side, [s for s, wt in held.items() if wt > 0], True)
            shorts = pick(shorts_ok, per_side, [s for s, wt in held.items() if wt < 0], False)

            bnow = float((e4 > 1.5).mean())
            self.breadth.append(bnow)
            lscale = 1.0
            if len(self.breadth) >= 26:
                h = np.asarray(self.breadth[:-1][-104:])
                med, p90 = np.quantile(h, [0.4, 0.85])
                if p90 > med:
                    lscale = float(np.clip(np.interp(bnow, [med, p90], [1.0, melt]), melt, 1.0))

            names = list(dict.fromkeys(longs + shorts))
            if not names:
                return Book(())
            side = {s: 1.0 for s in longs}
            for s in shorts:
                side.setdefault(s, -1.0)
            gl, gs = (1.0 - sbud) * lscale, sbud
            tot = gl + gs
            if tot <= 1e-3:
                return Book(())
            bud = {1.0: gl / tot, -1.0: gs / tot}
            wt = pd.Series(0.0, index=names)
            for sgn in (1.0, -1.0):
                sn = [s for s in names if side[s] == sgn]
                if not sn or bud[sgn] <= 1e-3:
                    continue
                vt = 1.0 / np.sqrt(f["daily"].reindex(sn))
                wt[sn] = sgn * bud[sgn] * vt / vt.sum()
            scale = min(1.0, target / max(dual_window_vol(np.log(close).diff(), wt), 1e-6))
            weights = enforce_exposure_limits(wt * scale * drawdown_risk_scale(ctx.account),
                                              ctx.limits)
            if weights.abs().sum() <= 0.05:
                return Book(())
            stops = stop_from_vol(f["daily"], STOP_K, limits=ctx.limits)
            return Book(tuple(
                Position(c, float(x), float(min(0.18, max(0.03, stops.get(c, 0.10)))))
                for c, x in sorted(weights.items()) if abs(x) > 1e-6))

    return Strategy()
