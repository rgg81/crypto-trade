"""The Pounce book (round 3): the elasticity itself, traded where it is harvestable.

One number per coin per week, from its own trailing hours only. Fit the coin's own
relative participation (trade count, with dollar volume as the corroborating copy) jointly
on its own hourly percentage move and on the absolute value of that move:

    p_t = a * r_t + b * |r_t|

`b` is the POUNCE: the extra share of the coin's normal activity that a one percent move
summons, whichever way it goes. It is scale free (activity is divided by the coin's own
median hour, moves by the coin's own typical hour), so the same number exists in spot,
where funding is never an input.

What round 3 measured about this number, and why the book is what it is:

  * it is not a re-expression of the coin's size or nervousness: the book takes the
    residual of the pounce after removing, cross-sectionally every week, the coin's own
    move size and its dollar-volume level. What is left is elasticity and nothing else.
    (The raw coefficient alone IS largely a low-vol proxy — that version is dead.)
  * the drift-conditioned form of the idea — fade only the part of the last 2-4 weeks of
    drift that the coin's own crowd chased — holds before costs: the crowd-charged side of
    a drift does underperform the crowd-quiet side, in 4-5 visible blocks in both markets.
    But that fade re-enters every week into the crowd it is fading, and the engine's stops
    and friction take the edge away (engine mean +0.10 vs +0.65 for the level sleeve).
  * so this book is the patient side of the same flow: hold the coins whose own moves
    summon the crowd, short the ones that move in an empty room. A move that arrives with
    fresh tickets behind it has fuel; a coin that moves with nobody there has no one to
    blame for the next leg, and on a leveraged tape that asymmetry is the payer.
  * the empty-room shorts are taken only where the room can actually be traded: a coin in
    the thin tail of this week's dollar-volume list is dropped from the SHORT side, never
    from the long side. An unshorable thin short is a lottery against a squeeze and a
    delisting. That one filter is the difference between a book with a broken block and
    one without: worst block -0.9 -> -0.7, block mean +0.38 -> +0.65, stress mean +0.36.

Weights inverse-vol, MAD-capped, gross <= 1, the widest stop the rules allow, vol-targeted
with a mild drawdown taper, decided once a week, and the pounce ranking is carried over
(EMA) so a single quiet week does not flip a name.

    /work/kit/py /work/kit/backtest.py /work/lane --market futures
"""

import numpy as np
import pandas as pd
from booksdk import Book, Position, dual_window_vol, enforce_exposure_limits

WEEK = 168


def build_strategy(configuration):
    fit_weeks = float(configuration["fit_weeks"])
    smooth = float(configuration["smooth"])
    liq_floor = float(configuration["liq_floor"])
    target = float(configuration["target_vol"])
    stop = float(configuration["stop"])

    class Strategy:
        def __init__(self):
            self.mem = {}

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())

        def _decide(self, ctx):
            hours = int(fit_weeks * WEEK) + 1
            close = ctx.bars("close", hours=hours)
            trades = ctx.bars("trades", hours=hours)
            qvol = ctx.bars("quote_volume", hours=hours)
            enough = close.columns[close.notna().sum() > 0.6 * hours]
            if len(enough) < 12:
                return Book(())
            prc = close[enough].to_numpy(dtype=float)
            raw = np.diff(np.log(np.where(prc > 0, prc, 1.0)), axis=0) * 100.0
            tr = trades[enough].to_numpy(dtype=float)[1:]
            qv = qvol[enough].to_numpy(dtype=float)[1:]
            live = (np.isfinite(raw) & np.isfinite(tr) & (tr > 0)
                    & np.isfinite(qv) & (qv > 0))
            cols = np.flatnonzero(live.mean(0) > 0.6)
            if len(cols) < 12:
                return Book(())
            raw, tr, qv, live = raw[:, cols], tr[:, cols], qv[:, cols], live[:, cols]
            n = np.maximum(live.sum(0), 1.0)

            # the coin's own typical hour; moves clipped so no single print sets the slope
            rms = np.sqrt((np.where(live, raw, 0.0) ** 2).sum(0) / n)
            capr = np.maximum(rms * 5.0, 1e-9)
            r = np.where(live, np.clip(raw, -capr, capr), 0.0)
            ar = np.abs(r)
            r2, rra = (r * r).sum(0), (r * ar).sum(0)
            det = np.maximum(r2 * r2 - rra * rra, 1e-9)

            # participation relative to the coin's own median hour
            def rel(field):
                lvl = np.nanmedian(np.where(live, field, np.nan), 0)
                return np.where(live, field / np.maximum(lvl, 1e-9), 0.0)

            def pounce(part):
                pr, pa = (part * r).sum(0), (part * ar).sum(0)
                return (r2 * pa - rra * pr) / det

            def rank(x):
                s = pd.Series(np.nan_to_num(x, nan=np.nanmedian(x))).rank(pct=True).to_numpy()
                return s * 2.0 - 1.0

            daily = rms * np.sqrt(24.0) / 100.0
            ok = np.isfinite(daily) & (daily > 0) & (n >= 0.5 * len(live))
            syms = [enough[cols[i]] for i in range(len(cols)) if ok[i]]
            if len(syms) < 12:
                return Book(())
            daily = daily[ok]

            # tickets and dollars: the same mechanism measured twice, then averaged
            lv = 0.5 * rank(pounce(rel(tr))[ok]) + 0.5 * rank(pounce(rel(qv))[ok])

            # carry the ranking across weeks: the pounce is a property of the coin's crowd
            prev = self.mem.get("lv")
            if prev and smooth > 0:
                lv = np.array([smooth * prev.get(s, lv[i]) + (1.0 - smooth) * lv[i]
                               for i, s in enumerate(syms)])
            self.mem["lv"] = {s: float(v) for s, v in zip(syms, lv)}

            # elasticity, not size: strip the coin's own move size and dollar-volume level
            # out of the ranking, each week, using only what the book can see
            sdv = rank(np.log(np.maximum(rms[ok], 1e-9)))
            lvlv = rank(np.log(np.maximum(np.where(live[:, ok], qv[:, ok], np.nan)
                                          .mean(0), 1e-9)))
            X = np.column_stack([np.ones(len(lv)), sdv, lvlv])
            lv = lv - X @ np.linalg.lstsq(X, lv, rcond=None)[0]

            # stand ready on the short side only where the coin is actually shorable
            if liq_floor > 0:
                seen = set(syms)
                lq = {m.symbol: m.median_quote_volume for m in ctx.universe if m.symbol in seen}
                if len(lq) == len(syms):
                    lr = pd.Series([lq[s] for s in syms]).rank(pct=True).to_numpy()
                    lv = np.where((lr < liq_floor) & (lv < 0), 0.0, lv)

            w = lv / daily
            spread = np.median(np.abs(w - np.median(w))) * 1.4826
            if not np.isfinite(spread) or spread <= 0:
                return Book(())
            w = np.clip(w / spread, -2.5, 2.5)
            if np.abs(w).sum() < 1e-9:
                return Book(())
            unit = w / np.abs(w).sum()

            hist = pd.DataFrame(np.where(live[:, ok], raw[:, ok], 0.0) / 100.0,
                                index=close.index[1:], columns=syms)
            vol = dual_window_vol(hist, pd.Series(unit, syms))
            if not np.isfinite(vol) or vol <= 0:
                return Book(())
            dd = ctx.account.maximum_drawdown
            dsc = 1.0 if dd < 0.05 else max(0.3, 1.0 - (dd - 0.05) / 0.08 * 0.7)
            weights = enforce_exposure_limits(
                pd.Series(unit * min(target / vol, 1.0) * dsc, syms), ctx.limits)
            stops = pd.Series(stop, index=syms)
            return Book(tuple(Position(s, float(v), float(stops[s]))
                              for s, v in sorted(weights.items()) if abs(v) > 1e-5))

    return Strategy()
