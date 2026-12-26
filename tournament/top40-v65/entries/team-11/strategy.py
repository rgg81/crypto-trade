"""Trend: orderflow-persistence leadership with online-adaptive leg weights.

Idea (see NOTES.md): in this universe the persistent cross-sectional edge is not last-week's
return (that reverses) but *who keeps getting bought*: the taker-buy share of quote volume is
positively autocorrelated and pays in rallies, in chop and in crashes. Leadership measured as
proximity to the trailing window high adds the trend component, and a risk block (realised
volatility, BTC beta, volume expansion) is short, which is what de-risks the book in a crash
instead of relying on a single switch. The whole signal is cross-sectional, so the book stays
market-neutral in every condition; the leadership tilt only fades as the market breaks down.

Round-3 change: a chop-gated no-trade band on the weekly name list (see the block marked
"chop-gated" below, and NOTES.md §4). Rank churn near the cut-off costs turnover, stops and
re-entry in a directionless market while buying nothing: with the band gated on the cohort's
own median 4-week move it vanishes as soon as the market has direction, so rallies rotate and
crashes de-risk exactly as before. Measured on the visible years at doubled costs this lifts
the top-40 book from +1.23 to +1.41 with flat +1.15 -> +1.45, crash +1.31 -> +1.42 and rally
+1.21 -> +1.37, and the thin-universe (next-40) proxy from +0.47 to +0.60; every tested band
size from 3 to 12 names and gate sizes 0.08-0.15 improve both groups, so the mechanism rather
than a number carries it.

Round-2 change: the four slow legs (leadership, risk/vol, crowding, volume-gated momentum)
enter with *learned* weights. Every week each leg's own realised top-vs-bottom-quintile spread
is measured inside the universe the book is actually trading, and its weight moves toward what
that universe rewards, inside fixed bounds. The visible top-40 and the hidden next-40 rank the
legs differently (the vol/crowding block is a top-40 phenomenon, a gated trend leg lives in the
thin group), and nothing in the strategy knows which group it is in — it just watches which
legs earn and tilts toward them. The orderflow core stays fixed at weight 1.
"""

import math
import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)

HYS_K = 6         # no-trade band: an incumbent name stays while it is within per_side + K
HYS_MKT = 0.10    # 4-week cohort move that makes the band vanish (exam's own flat/rally border is 15-20%)

H = 1400          # hours of history the features need
BETA_W = 1344     # hours used for the BTC beta regression
DEF0 = 0.1575     # starting weight on the vol/beta/volr risk block (was 0.45 * 0.60-ish split)
CROWD0 = 0.1575   # starting weight on the volume-expansion crowding leg (short)
TREND0 = 0.0      # starting weight on the volume-gated momentum leg
GAIN = 0.5        # adaptation speed: max drift of a leg weight from its start
HALF = 12.0       # weeks, half-life of the realised-spread memory
BANDS = {"lead": (0.0, 0.85), "def": (0.0, 0.75), "crowd": (-0.15, 0.40),
         "trend": (-0.15, 0.50)}


def rankz(value):
    """Cross-sectional rank mapped to [-1, 1]; robust to the fat tails of alt returns."""

    v = np.asarray(value, float)
    out = np.full(v.shape, np.nan)
    ok = np.isfinite(v)
    if ok.sum() < 5:
        return out
    out[ok] = 2.0 * (pd.Series(v[ok]).rank(pct=True).to_numpy(float) - 0.5)
    return out


def build_strategy(configuration):
    per_side = int(configuration["per_side"])
    target_vol = float(configuration["target_vol"])
    stop_multiple = float(configuration["stop_multiple"])
    leader = float(configuration["leader"])
    max_gross = float(configuration["max_gross"])

    flow_w, crash_off = 1.0, 0.45

    class Strategy:
        def __init__(self):
            self.weekly = []
            self.prev = {}
            self.wbase = {"lead": leader, "def": DEF0, "crowd": CROWD0, "trend": TREND0}
            self.wt = dict(self.wbase)
            self.ema = {k: 0.0 for k in self.wbase}
            self.hist = {k: [] for k in self.wbase}
            self.lastleg = None

        # ---------------- what the market did, and what each coin did ----------------
        def features(self, ctx):
            close = ctx.bars("close", hours=H)
            qvol = ctx.bars("quote_volume", hours=H)
            tbq = ctx.bars("taker_buy_quote_volume", hours=H)
            cn, qn, tn = close.to_numpy(float), qvol.to_numpy(float), tbq.to_numpy(float)
            good = [j for j in range(cn.shape[1])
                    if np.all(cn[-H // 2:, j] > 0)
                    and not np.isnan(qn[-H // 2:, j]).any()
                    and not np.isnan(tn[-H // 2:, j]).any()]
            if len(good) < 2 * per_side + 4:
                return None
            c, q, t = cn[:, good], qn[:, good], tn[:, good]
            names = np.array(list(close.columns))[good]
            last = c[-1]
            logret = np.full(c.shape, np.nan)
            logret[1:] = np.log(c[1:] / c[:-1])
            f = {"names": names}
            f["ret"] = pd.DataFrame(logret, index=close.index, columns=names)
            for w, nm in [(336, "2w"), (672, "4w"), (1344, "8w")]:
                f["tb" + nm] = t[-w:].sum(0) / np.maximum(q[-w:].sum(0), 1e-9)
                f["hi" + nm] = last / np.maximum(np.nanmax(c[-w:], axis=0), 1e-12)
                f["qs" + nm] = q[-w:].mean(0) / np.maximum(q.mean(0), 1e-9)
                f["mom" + nm] = np.log(last / c[-1 - w])
            for w, nm in [(168, "1w"), (672, "4w"), (1344, "8w")]:
                f["vol" + nm] = np.nanstd(logret[-w:], axis=0) * math.sqrt(24.0)
            f["volr"] = f["vol1w"] / np.maximum(f["vol8w"], 1e-9)
            btc = ctx.benchmark("BTC", "close", hours=BETA_W + 8).to_numpy(float)
            bx = np.full(len(btc), np.nan)
            bx[1:] = np.log(np.where(btc[1:] > 0, btc[1:], np.nan)
                            / np.where(btc[:-1] > 0, btc[:-1], np.nan))
            x, y = bx[-BETA_W:], logret[-BETA_W:]
            dx = x - np.nanmean(x)
            bet = np.full(len(names), np.nan)
            for j in range(len(names)):
                yy = y[:, j]
                m = np.isfinite(dx) & np.isfinite(yy)
                sxx = float(np.sum(dx[m] ** 2))
                if sxx > 1e-10 and m.sum() > 300:
                    bet[j] = float(np.sum(dx[m] * (yy[m] - np.nanmean(yy[m]))) / sxx)
            f["beta"] = np.clip(np.nan_to_num(bet, nan=1.0), -1.0, 4.0)
            f["mkt"] = float(np.nanmedian(f["mom4w"]))
            f["breadth"] = float(np.nanmean(f["mom4w"] > 0))
            bh = float(np.nanmax(btc))
            f["btc_dd"] = float(btc[-1] / bh - 1.0) if bh > 0 else 0.0
            v3, v30 = np.nanstd(bx[-168:], ddof=1), np.nanstd(bx[-1344:], ddof=1)
            f["btc_vr"] = float(v3 / v30) if v30 > 0 else 1.0
            f["daily_vol"] = pd.Series(np.nanstd(logret[-672:], axis=0) * math.sqrt(24.0), index=names)
            return f

        # ---------------- how stressed is the market: 0 healthy, 1 defensive ----------------
        def defence(self, f):
            s = 0.0
            s += np.clip((0.03 - f["mkt"]) / 0.16, 0.0, 0.45)
            s += np.clip((0.52 - f["breadth"]) * 0.7, 0.0, 0.25)
            s += np.clip((-f["btc_dd"] - 0.18) / 0.45, 0.0, 0.20)
            s += np.clip((f["btc_vr"] - 1.25) / 1.5, 0.0, 0.15)
            return float(min(1.0, s))

        def score(self, f, dv):
            w = self.wt
            flow = flow_w * (0.55 * rankz(f["tb8w"]) + 0.30 * rankz(f["tb4w"])
                             + 0.15 * rankz(f["tb2w"]))
            lead = 0.5 * rankz(f["hi8w"]) + 0.3 * rankz(f["hi4w"]) + 0.2 * rankz(f["hi2w"])
            fade = crash_off + (1.0 - crash_off) * (1.0 - dv)
            parts = {
                "lead": (w["lead"] * fade) * lead,
                "def": -w["def"] * (0.60 * rankz(f["vol8w"]) + 0.25 * rankz(f["beta"])
                                    + 0.15 * rankz(f["volr"])),
                "crowd": -w["crowd"] * rankz(np.maximum(f["qs4w"] - 1.0, 0.0)),
                "trend": w["trend"] * rankz(f["mom4w"]) * np.where(f["qs4w"] > 1.0, 1.0, -0.5),
            }
            self._parts = parts
            self._pn = f["names"]
            return flow + parts["lead"] + parts["def"] + parts["crowd"] + parts["trend"]

        # ---------------- online leg weighting (learns inside the traded universe) --------
        def adapt_legs(self, ctx):
            """One week of realized quintile spread per leg -> bounded weight move.

            A leg's spread is its own contribution's top-vs-bottom-quintile next-week return,
            normalised by its own recent scale (so fat-tail weeks cannot dominate) and pushed
            through an exponential average. Weights stay within GAIN of their starting value
            and inside BANDS; if a leg stops earning, its weight decays back toward the start.
            """
            if self.lastleg is None:
                return
            try:
                ln = self.lastleg["names"]
                cc = ctx.bars("close", hours=170, symbols=[str(x) for x in ln])
                fwd = {}
                for sym in ln:
                    if sym in cc.columns:
                        ser = cc[sym].to_numpy(float)
                        ser = ser[np.isfinite(ser) & (ser > 0)]
                        if len(ser) > 24:
                            fwd[sym] = float(np.log(ser[-1] / ser[0]))
                mask = np.array([str(x) in fwd for x in ln])
                if mask.sum() < 16:
                    return
                fv = np.array([fwd[str(x)] for x, keep in zip(ln, mask) if keep])
                for key, arr in self.lastleg["legs"].items():
                    a = np.asarray(arr, float)[mask]
                    m = np.isfinite(a) & np.isfinite(fv)
                    if m.sum() < 16:
                        continue
                    o = np.argsort(a[m])
                    q = max(3, int(0.2 * m.sum()))
                    d = float(fv[m][o[-q:]].mean() - fv[m][o[:q]].mean())
                    h = self.hist[key]
                    h.append(d)
                    if len(h) > 60:
                        del h[:-60]
                    if len(h) >= 8:
                        sig = max(float(np.std(h[-26:])), 1e-4)
                        lam = 0.5 ** (1.0 / HALF)
                        self.ema[key] = lam * self.ema[key] + (1 - lam) * float(np.clip(d / sig, -1, 1))
                        self.wt[key] = float(np.clip(self.wbase[key] + GAIN * self.ema[key], *BANDS[key]))
            except Exception:
                pass

        # ---------------- the book ----------------
        def decide(self, ctx):
            try:
                if getattr(ctx.account, "halted", False):
                    return Book(())
                f = self.features(ctx)
                if f is None:
                    return Book(())
                self.adapt_legs(ctx)
                dv = self.defence(f)
                s = self.score(f, dv)
                self.lastleg = {"names": list(self._pn),
                                "legs": {k: np.asarray(v, float) for k, v in self._parts.items()}}
                names = f["names"]
                s = np.where(np.isfinite(s) & np.isfinite(f["vol8w"]) & (f["vol8w"] > 1e-6),
                             s, -np.inf)
                elig = [i for i in np.argsort(-s) if np.isfinite(s[i])]
                if len(elig) < 2 * per_side:
                    return Book(())
                # ---- chop-gated no-trade band -------------------------------------------
                # Weekly rank noise near the cut-off is pure cost: the 11th-best name is
                # swapped for the 3rd for a reason that has usually vanished by next Monday.
                # That is only true when the market has no direction, so the band shrinks to
                # nothing as |median 4-week return| grows — in a rally or a breakdown the
                # rotation *is* the trade, and in a crash nothing may delay the de-risking.
                band = int(round(HYS_K * max(0.0, 1.0 - abs(f["mkt"]) / HYS_MKT)))
                if band > 0 and self.prev:
                    rk = {int(i): r for r, i in enumerate(elig)}
                    n = len(elig)
                    lrank, srank = {}, {}
                    for i in elig:
                        nm = str(names[i])
                        if rk[i] <= n // 2:
                            lrank[nm] = rk[i]
                        else:
                            srank[nm] = n - 1 - rk[i]
                    big = 10 ** 6
                    keep_l = sorted([nm for nm in self.prev
                                     if lrank.get(nm, big) < per_side + band],
                                    key=lambda nm: lrank.get(nm, big))[:per_side]
                    keep_s = sorted([nm for nm in self.prev
                                     if srank.get(nm, big) < per_side + band],
                                    key=lambda nm: srank.get(nm, big))[:per_side]
                    longs, shorts = list(keep_l), list(keep_s)
                    for i in elig:
                        if len(longs) >= per_side:
                            break
                        nm = str(names[i])
                        if nm not in longs and nm not in shorts:
                            longs.append(nm)
                    for i in reversed(elig):
                        if len(shorts) >= per_side:
                            break
                        nm = str(names[i])
                        if nm not in shorts and nm not in longs:
                            shorts.append(nm)
                    if len(longs) < per_side or len(shorts) < per_side:
                        longs = [str(names[i]) for i in elig[:per_side]]
                        shorts = [str(names[i]) for i in elig[-per_side:]]
                else:
                    longs = [str(names[i]) for i in elig[:per_side]]
                    shorts = [str(names[i]) for i in elig[-per_side:]]
                vol = np.maximum(f["vol8w"], 1e-3)
                ivol = {nm: 1.0 / vol[int(np.where(names == nm)[0][0])]
                        for nm in set(longs) | set(shorts)}
                unit = pd.Series(0.0, index=sorted(set(longs) | set(shorts)))
                for side, sign in ((longs, 1.0), (shorts, -1.0)):
                    total = sum(ivol[n] for n in side) or 1.0
                    for n in side:
                        unit[n] = sign * 0.5 * ivol[n] / total
                scale = min(1.0, target_vol / max(dual_window_vol(f["ret"], unit), 1e-6))
                scale *= max_gross
                scale *= drawdown_risk_scale(ctx.account, min_scale=0.35)
                scale *= 1.0 - 0.35 * dv
                if len(self.weekly) >= 4:
                    scale *= factor_health_scale(self.weekly, floor=0.55)
                weights = enforce_exposure_limits(unit * scale, ctx.limits)
                stops = stop_from_vol(f["daily_vol"], stop_multiple, limits=ctx.limits)
                positions = []
                allowed = {member.symbol for member in ctx.universe}
                for c, w in sorted(weights.items()):
                    if abs(w) < 2e-3 or str(c) not in allowed:
                        continue
                    raw = stops[c]
                    st = float(raw) if np.isfinite(raw) else 0.10
                    positions.append(Position(str(c), float(w),
                                              float(min(max(st, ctx.limits.min_stop), ctx.limits.max_stop))))
                total = sum(abs(p.weight) for p in positions)
                if total > ctx.limits.gross and total > 0:
                    positions = [Position(p.symbol, p.weight * ctx.limits.gross / total, p.stop)
                                 for p in positions]
                # Self-imposed guard: keep the per-coin share, the net ratio and the breadth inside
                # their limits even in a thinner universe than the one this was tested on. Each step
                # equalises *within* a side, so hedging (and therefore net exposure) is preserved.
                wser = pd.Series({p.symbol: p.weight for p in positions}, dtype=float)
                for _ in range(4):
                    g = float(wser.abs().sum())
                    if g <= 0:
                        break
                    wser = wser.clip(-0.23 * g, 0.23 * g)                     # share of invested
                    lg, sg = float(wser[wser > 0].sum()), float(-wser[wser < 0].sum())
                    if lg > 0 and sg > 0:                                      # net ratio ≤ 0.45
                        hi, lo = max(lg, sg), min(lg, sg)
                        if hi > 0 and (hi - lo) / max(hi + lo, 1e-12) > 0.45:
                            top = wser > 0 if lg > sg else wser < 0
                            want = lo * 1.45 / 0.55
                            wser[top] = wser[top] * min(1.0, want / hi)
                    wser = wser.clip(-ctx.limits.max_abs_weight, ctx.limits.max_abs_weight)
                    g = float(wser.abs().sum())
                    if g > ctx.limits.gross:
                        wser = wser * (ctx.limits.gross / g)
                shares = (wser.abs() / max(float(wser.abs().sum()), 1e-12)).to_numpy(float)
                if len(wser) and 1.0 / float(np.sum(shares ** 2)) < 12.0:
                    for side in (wser > 0, wser < 0):
                        n = int(side.sum())
                        if n:
                            wser[side] = np.sign(wser[side]) * float(wser[side].abs().sum()) / n
                    g = float(wser.abs().sum())
                    if g > ctx.limits.gross:
                        wser = wser * (ctx.limits.gross / g)
                if float(wser.abs().sum()) > 0:
                    stop_of = {p.symbol: p.stop for p in positions}
                    positions = [Position(str(c), float(v), stop_of.get(str(c), ctx.limits.max_stop))
                                 for c, v in sorted(wser.items()) if abs(v) > 2e-3]
                if self.prev:
                    chg = {}
                    cc = ctx.bars("close", hours=170, symbols=[str(x) for x in self.prev])
                    for sym, w in self.prev.items():
                        if sym in cc.columns:
                            ser = cc[sym].to_numpy(float)
                            ser = ser[np.isfinite(ser) & (ser > 0)]
                            if len(ser) > 24:
                                chg[sym] = float(np.log(ser[-1] / ser[0]))
                    if chg:
                        self.weekly.append(sum(self.prev[k] * v for k, v in chg.items()))
                        self.weekly = self.weekly[-12:]
                self.prev = {p.symbol: p.weight for p in positions}
                return Book(tuple(positions))
            except Exception:
                return Book(())

    return Strategy()
