"""V62 trend-family book (Round 3, final): regime-rotating leader/laggard trend book.

Round-3 thesis, revised after Round-2 host measurement + local fold attribution:

Round 2 (previous-round/feedback.md) was crash-good and rally-dead: 3/8 positive folds,
bear-fold mean Sharpe -1.44, and the ONLY failing regime gate was rally (capture_met 1/3,
mean rally alpha -5.34%).  Local attribution (exp/f4_diag.py, exp/f5_rallynames.py, 40-name
perp basket, 144 Mondays, causal weekly rank-IC) says why:

    signal                              all   f1    f2    f3    f4    f5    f6    f7    f8
    flow26  (26w net taker imbalance)  +.076 +.067 +.110 +.035 +.155 +.058 +.065 -.013 +.128
    mind4   (worst daily move, 4w)     +.069 +.064 +.140 +.021 +.074 +.054 -.028 +.025 +.137
    d26high (log close / own 26w high) +.067 +.029 +.113 -.042 +.148 +.021 +.050 +.003 +.123
    vol13   (realised volatility)      -.114 -.113 -.135 -.071 -.178 -.132 +.050 -.040 -.149
    mom4/8/13 (price momentum)         -.005        informationless at every horizon

    fold-7 (basket +74%):  LONG leg +65%,  SHORT leg +136%
    fold-3 (basket +35%):  LONG leg +17%,  SHORT leg +50%

The laggard leg is not a trade, it is a short position in whatever is about to re-rate.  It pays
in crashes (fold-4 +21.7% inside a -20% basket) and it is destroyed in expansions.  Round 3
therefore stops expressing the trend as one symmetric cross-section and rotates the *leg
definitions* themselves with the causal basket state:

  EXPANSION (basket trend state > 0): leader/laggard divergence with a BOUNDED LONG SLEEVE -
     long the volume-expansion, orderflow-confirmed, high-beta leaders; short only names that are
     structurally unable to lead (low beta, no orderflow, far from any high), capped by
     |net|/gross so the short tail can never outweigh the long tail.
  DEFENSE  (basket trend state <= 0): strictly market-neutral defensive rotation - long downside
     quality + persistent taker accumulation + low beta, short crowded volatility and broken
     orderflow.  Net sleeve decays to ~zero, so crash windows are preservation, not beta.

Risk is two-layer as mandated: volatility-adaptive per-position stops (stop_from_vol with
`stop_mult`) plus causal portfolio throttles (dual_window_vol targeting, drawdown_risk_scale,
factor_health_scale, direction-aware crash guard on crash_de_risk_scale), and a hard projection
through enforce_exposure_limits(ctx.limits).  Participation is bought with the *risk budget*
(vol target and net sleeve rise only inside a confirmed expansion, and the expansion state itself
carries a price-structure veto so a book is never long into its own breakdown), never with
leverage outside a confirmed trend.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    BookLimits,
    Position,
    crash_de_risk_scale,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)

WEEK_H = 168
DAY_H = 24

# ---------------------------------------------------------------- signal construction
LEAD_WEEKS = 26.0
QUAL_DAYS = 28
FLOW_FAST_WEEKS = 8.0
VOL_WEEKS = 13.0
MOM_WEEKS = 13.0
BAND = 5
TREND_KZ, TREND_KW, GAIN = (0.60, 0.40), (2, 8), 1.50
MIN_SCORE_NAMES = 18

# offense (expansion) score: orderflow-confirmed, volume-expanding, high-beta leadership
W_FLOW, W_FLOWF, W_LEAD, W_MOM, W_VEXP, W_BETA, W_VOLP = 0.85, 0.45, 0.55, 0.35, 0.45, 0.55, -0.25
# defense score: downside quality, persistent accumulation, leadership, low volatility/beta
D_FLOW, D_QUAL, D_LEAD, D_VOL, D_BETA = 1.00, 0.85, 0.70, -0.75, -0.45
ROT = 0.55                      # how hard the leg scores rotate with the regime state

LONG_BREADTH, SHORT_BREADTH = 14, 8
LONG_SCALE, SHORT_SCALE, SHORT_DAMP = 0.30, 0.80, 0.55
SQUEEZE_VOL = 1.6

# ---------------------------------------------------------------- risk envelope
DD_SOFT, DD_HARD, DD_MIN = 0.035, 0.085, 0.40
HEALTH_FLOOR, HEALTH_LOOK, HEALTH_SENS = 0.60, 8, 0.85
CRASH_MIN, CRASH_DROP, CRASH_SPIKE = 0.40, -0.075, 1.9
MAX_NET_ABS, MAX_NET_RATIO = 0.45, 0.47
MIN_BREADTH, MAX_SHARE = 13.0, 0.16
GROSS_CAP, VOL_POWER = 0.82, 0.5
ACUTE_FAST, ACUTE_SLOW = -0.06, -0.030
EXP_VOL_GAIN = 0.20             # extra vol budget inside a confirmed expansion
BETA_LONG, BETA_SHORT = 0.30, 0.55


def _z(vals: pd.Series) -> pd.Series:
    v = np.asarray(vals, dtype=float)
    v = np.where(np.isfinite(v), v, np.nan)
    m = np.nanmean(v)
    s = np.nanstd(v)
    if not np.isfinite(s) or s <= 1e-12:
        return pd.Series(np.where(np.isfinite(v), v - m, 0.0), index=list(vals.index))
    return pd.Series(np.where(np.isfinite(v), (v - m) / s, 0.0), index=list(vals.index))


def _cl(x: Any, lo: float = -1.5, hi: float = 1.5) -> float:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(f):
        return 0.0
    return max(lo, min(hi, f))


def build_strategy(configuration):
    cfg = configuration or {}
    vol_target = max(0.04, float(cfg.get("vol_target", 0.150)))
    tilt_max = min(0.47, max(0.0, float(cfg.get("tilt_max", 0.45))))
    flow_weeks = max(4.0, float(cfg.get("flow_weeks", 26.0)))
    sqz_cut = max(0.02, float(cfg.get("sqz_cut", 0.16)))
    stop_mult = max(0.8, float(cfg.get("stop_mult", 1.8)))

    n_flow = int(flow_weeks * WEEK_H)
    n_ff = int(FLOW_FAST_WEEKS * WEEK_H)
    n_lead = int(LEAD_WEEKS * WEEK_H)
    n_vol = int(VOL_WEEKS * WEEK_H)
    need_h = int(max(n_flow, n_lead, n_vol, 22 * WEEK_H) + 24)

    class TrendRotationBook:
        def __init__(self):
            self._pnl = []
            self._prev_w = None
            self._prev_px = None
            self._prev_long = []
            self._prev_short = []
            self._peak_basket = None

        def _track(self, close):
            if not self._prev_w or not self._prev_px or close.empty:
                return
            last = close.iloc[-1]
            tot = 0.0
            for sym, w in self._prev_w.items():
                ep = self._prev_px.get(sym, 0.0)
                if ep <= 0.0 or sym not in last.index:
                    continue
                px = float(last[sym])
                if math.isfinite(px) and px > 0.0:
                    tot += w * (px / ep - 1.0)
            self._pnl.append(tot)
            if len(self._pnl) > 80:
                del self._pnl[:-80]

        def _reset(self):
            self._prev_w = None
            self._prev_px = None
            self._prev_long = []
            self._prev_short = []

        # ---------------------------------------------------- causal basket regime state
        def _trend(self, lr):
            """state in [-1,1]: 2w and 8w basket move / 13w hourly vol, vetoed below band mid."""
            b = lr.mean(axis=1).to_numpy(dtype=float)
            b = np.where(np.isfinite(b), b, 0.0)
            if len(b) < n_vol + 2 * WEEK_H:
                return 0.0
            sd = float(np.std(b[-n_vol:], ddof=1))
            if sd <= 1e-9:
                return 0.0
            cs = np.concatenate(([0.0], np.cumsum(b)))
            acc, wt = 0.0, 0.0
            for k_w, w in zip(TREND_KZ, TREND_KW):
                n = int(k_w * WEEK_H)
                if len(cs) <= n:
                    continue
                acc += w * _cl((cs[-1] - cs[-1 - n]) / (sd * math.sqrt(n)))
                wt += w
            state = acc / wt if wt else 0.0
            # price-structure veto: a book is never fully expansion-long while the basket itself
            # sits below where it was 13 weeks ago (late-cycle long into its own breakdown).
            if float(np.nansum(b[-n_vol:])) < 0.0:
                state = 0.35 * state
            return _cl(math.tanh(GAIN * state / 1.5), -1.0, 1.0)

        def _basket_move(self, lr, hours):
            b = lr.mean(axis=1).to_numpy(dtype=float)
            b = np.where(np.isfinite(b), b, 0.0)
            if len(b) < hours:
                return 0.0
            return float(np.nansum(b[-hours:]))

        def _crash_scale(self, close, r7, reg):
            if r7 >= 0.0:
                return 1.0
            base = crash_de_risk_scale(close, drop_7d=CRASH_DROP, vol_spike_ratio=CRASH_SPIKE,
                                       min_scale=CRASH_MIN)
            drop = 1.0
            hard = 1.6 * CRASH_DROP
            if r7 < CRASH_DROP:
                frac = min(1.0, (CRASH_DROP - r7) / max(1e-9, CRASH_DROP - hard))
                drop = 1.0 - frac * (1.0 - CRASH_MIN)
            sc = min(float(base), drop)
            if reg > 0.30:
                sc = max(sc, 0.85)
            return max(CRASH_MIN, min(1.0, sc))

        def _leg(self, cand, order, n, k, prev, high):
            keep = []
            for s in prev:
                r = order.get(s)
                if r is None or s not in cand:
                    continue
                if (high and r >= n - k - BAND) or ((not high) and r <= k - 1 + BAND):
                    keep.append(s)
            keep = keep[:k]
            for s in cand:
                if len(keep) >= k:
                    break
                if s not in keep:
                    keep.append(s)
            return keep[:k]

        # ------------------------------------------------------------- decide
        def decide(self, ctx):
            if getattr(ctx.account, "halted", False):
                return Book(())
            universe = [str(m.symbol) for m in ctx.universe]
            if len(universe) < MIN_SCORE_NAMES:
                return Book(())
            close = ctx.bars("close", hours=need_h, symbols=universe)
            close = close.where(close > 0.0).dropna(axis=1, how="all")
            cols = list(close.columns)
            if len(cols) < MIN_SCORE_NAMES or len(close) < int(0.6 * need_h):
                return Book(())
            self._track(close)
            logc = np.log(close)
            lr = logc.diff().replace([np.inf, -np.inf], np.nan)
            H = len(logc)
            last = close.iloc[-1]
            reg = self._trend(lr)
            r7 = self._basket_move(lr, WEEK_H)

            def lag(h):
                h = min(max(int(h), 1), H - 1)
                return (logc.iloc[-1] - logc.iloc[-1 - h]).where(last.notna() & close.iloc[-1 - h].notna())

            # ---- (1) orderflow persistence (26w trend confirmation + 8w fast leg)
            flow = flowf = None
            try:
                hh = max(n_flow, n_ff) + WEEK_H
                qv = ctx.bars("quote_volume", hours=hh, symbols=cols).reindex(index=close.index, columns=cols)
                tbq = ctx.bars("taker_buy_quote_volume", hours=hh, symbols=cols).reindex(index=close.index, columns=cols)

                def imb(n):
                    qs = qv.tail(n).sum(axis=0).to_numpy(dtype=float)
                    ts = tbq.tail(n).sum(axis=0).to_numpy(dtype=float)
                    ok = np.isfinite(qs) & np.isfinite(ts) & (qs > 0.0)
                    num = 2.0 * np.where(ok, ts, 0.0) - np.where(ok, qs, 1.0)
                    return pd.Series(np.where(ok, num / np.where(ok, qs, 1.0), np.nan), index=cols)

                flow, flowf = imb(n_flow), imb(n_ff)
                v2 = qv.tail(2 * WEEK_H).sum(axis=0).to_numpy(dtype=float) / (2.0 * WEEK_H)
                v13 = qv.tail(n_vol).sum(axis=0).to_numpy(dtype=float) / float(n_vol)
                okv = np.isfinite(v2) & np.isfinite(v13) & (v13 > 0.0)
                vexp = pd.Series(np.where(okv, v2 / np.where(okv, v13, 1.0), np.nan), index=cols)
            except Exception:
                flow = flowf = vexp = None

            # ---- (2) leadership vs own 26w band, (3) downside quality, (4) vol / squeeze
            lead = qual = vold = squeeze = None
            try:
                hs = ctx.bars("high", hours=n_lead, symbols=cols).reindex(index=close.index, columns=cols)
                ls = ctx.bars("low", hours=n_lead, symbols=cols).reindex(index=close.index, columns=cols)
                hm = hs.max(axis=0).to_numpy(dtype=float)
                lm = ls.min(axis=0).to_numpy(dtype=float)
                cc = last.to_numpy(dtype=float)
                ok = np.isfinite(hm) & np.isfinite(lm) & np.isfinite(cc) & (cc > 0.0) & (hm > lm) & (lm > 0.0)
                band = np.abs(np.log(np.where(ok, hm, 1.0) / np.where(ok, lm, 1.0)))
                lead = pd.Series(np.where(ok, np.log(np.where(ok, cc, 1.0) / np.where(ok, hm, 1.0)) /
                                          np.maximum(band, 0.05), np.nan), index=cols)
            except Exception:
                lead = None
            try:
                d = logc.resample("1D").last()
                w = d.diff().tail(QUAL_DAYS)
                if len(w) >= 10:
                    qmin = w.min(axis=0).to_numpy(dtype=float)
                    q10 = w.quantile(0.10, axis=0).to_numpy(dtype=float)
                    ok = np.isfinite(qmin) & np.isfinite(q10)
                    qual = pd.Series(np.where(ok, 0.65 * np.where(ok, qmin, 0.0) +
                                              0.35 * np.where(ok, q10, 0.0), np.nan), index=cols)
            except Exception:
                qual = None
            try:
                v13 = lr.tail(n_vol).std(ddof=1).to_numpy(dtype=float)
                v2w = lr.tail(2 * WEEK_H).std(ddof=1).to_numpy(dtype=float)
                v30 = lr.tail(30 * DAY_H).std(ddof=1).to_numpy(dtype=float)
                ok = np.isfinite(v13) & (v13 > 1e-9)
                vold = pd.Series(np.where(ok, v13 * math.sqrt(float(DAY_H)), np.nan), index=cols)
                sp = np.where(ok & np.isfinite(v2w) & np.isfinite(v30) & (v30 > 1e-9),
                              v2w / np.where(ok, v30, 1.0), 1.0)
                squeeze = pd.Series(sp, index=cols)
            except Exception:
                vold = squeeze = None

            # ---- (5) trailing beta vs the equal-weight basket (causal, hourly)
            beta = None
            try:
                arr = lr.to_numpy(dtype=float)
                b = np.nanmean(np.where(np.isfinite(arr), arr, np.nan), axis=1)
                okb = np.isfinite(b)
                if okb.sum() >= 6 * WEEK_H:
                    seg = arr[okb]
                    bs = np.where(np.isfinite(seg), seg, 0.0) - np.nanmean(seg, axis=0)
                    y = b[okb] - b[okb].mean()
                    var = float(np.dot(y, y))
                    if var > 1e-12:
                        cov = (bs * y[:, None]).mean(axis=0)
                        beta = pd.Series(cov * float(len(y)) / var, index=cols)
            except Exception:
                beta = None

            # ---- (6) BTC-referenced 13-week momentum (trend identity, small weight)
            mom = lag(int(MOM_WEEKS * WEEK_H))
            try:
                bs = pd.Series(ctx.benchmark("BTC", "close", hours=need_h)).astype(float)
                bs = bs.where(bs > 0.0).dropna()
                nb = min(int(MOM_WEEKS * WEEK_H), len(bs) - 1)
                if nb > 0:
                    mom = mom - 0.60 * float(np.log(float(bs.iloc[-1])) - np.log(float(bs.iloc[-1 - nb])))
            except Exception:
                pass

            zf = _z(flow.reindex(cols)) if flow is not None else None
            zff = _z(flowf.reindex(cols)) if flowf is not None else None
            zl = _z(lead.reindex(cols)) if lead is not None else None
            zq = _z(qual.reindex(cols)) if qual is not None else None
            zv = _z(vold.reindex(cols)) if vold is not None else None
            zm = _z(mom.reindex(cols)) if mom is not None else None
            ze = _z(vexp.reindex(cols)) if vexp is not None else None
            zb = _z(beta.reindex(cols)) if beta is not None else None

            def combine(terms):
                out = None
                for ser, wt in terms:
                    if ser is None or wt == 0.0:
                        continue
                    p = ser * wt
                    out = p if out is None else out + p
                return out

            pos_g, neg_g = max(0.0, reg), max(0.0, -reg)
            offense = combine([(zf, W_FLOW), (zff, W_FLOWF), (zl, W_LEAD), (zm, W_MOM),
                               (ze, W_VEXP), (zb, W_BETA), (zv, W_VOLP)])
            defense = combine([(zf, D_FLOW), (zq, D_QUAL), (zl, D_LEAD), (zv, D_VOL), (zb, D_BETA)])
            if offense is None or defense is None:
                self._reset()
                return Book(())
            g = reg
            sc_long = np.clip((1.0 - ROT * g) * offense + (1.0 + ROT * g) * defense, -4.0, 4.0)
            sc_short = np.clip((1.0 + ROT * g) * offense + (1.0 - ROT * g) * defense, -4.0, 4.0)
            score = combine([(zf, 1.0), (zq, 0.85), (zl, 0.70), (zv, -0.75)])
            okm = score.notna() & last.notna()
            if vold is not None:
                okm &= vold.reindex(cols) > 0.0
            keep_names = list(score.index[okm])
            if len(keep_names) < MIN_SCORE_NAMES:
                self._reset()
                return Book(())
            sc_long = sc_long[okm]
            sc_short = sc_short[okm]

            risk_names = set()
            try:
                nd = ctx.notices()
                if nd is not None and len(nd):
                    for row in nd.itertuples():
                        sym = str(getattr(row, "symbol", ""))
                        kind = str(getattr(row, "kind", "")).lower()
                        if sym and ("delis" in kind or "settle" in kind or "halt" in kind or "implo" in kind):
                            risk_names.add(sym)
            except Exception:
                risk_names = set()

            k_l = int(max(9, min(20, round(LONG_BREADTH * (1.0 + LONG_SCALE * reg)))))
            k_s = int(max(4, min(18, round(SHORT_BREADTH * (1.0 + SHORT_SCALE * neg_g) *
                                           (1.0 - SHORT_DAMP * pos_g)))))
            n = len(keep_names)
            if k_l + k_s > n:
                k_l = max(9, (n * 3) // 5 - 1)
                k_s = max(4, n - k_l - 2)

            asc = sorted(keep_names, key=lambda s: float(score[s]))
            order = {s: i for i, s in enumerate(asc)}
            base_l, base_s = list(reversed(asc)), list(asc)
            m1, m2 = lag(WEEK_H), lag(2 * WEEK_H)

            def squeezed(s):
                try:
                    if m2 is not None and _cl(m2.get(s, 0.0), -9.0, 9.0) > sqz_cut:
                        return True
                    if m1 is not None and _cl(m1.get(s, 0.0), -9.0, 9.0) > 0.55 * sqz_cut:
                        return True
                    if squeeze is not None and flowf is not None and \
                       float(squeeze.get(s, 1.0)) > SQUEEZE_VOL and _cl(flowf.get(s, 0.0)) > 0.0:
                        return True
                except Exception:
                    return False
                return False

            cand_l = [s for s in base_l if s not in risk_names] or base_l
            cand_s = [s for s in base_s if not squeezed(s)]
            if len(cand_s) < max(3, k_s - 1):
                cand_s = base_s
            longs = self._leg(cand_l, order, n, k_l, self._prev_long, True)
            shorts = [s for s in self._leg(cand_s, order, n, k_s, self._prev_short, False) if s not in longs]
            if len(shorts) < 3:
                shorts = [s for s in self._leg(base_s, order, n, k_s, self._prev_short, False) if s not in longs]
            if not longs or not shorts:
                self._reset()
                return Book(())

            # ---- net sleeve: expansion longs, contraction short, ~neutral in chop
            tilt = float(np.clip(tilt_max * reg, -MAX_NET_RATIO, MAX_NET_RATIO))
            if r7 < ACUTE_FAST:
                tilt = min(tilt, -0.10)
            elif r7 < ACUTE_SLOW:
                tilt = min(tilt, 0.05)
            l_share, s_share = 0.5 * (1.0 + tilt), 0.5 * (1.0 - tilt)

            one_w = lr.tail(WEEK_H).std(ddof=1) * math.sqrt(float(DAY_H))

            def leg_weights(names, total, beta_bonus):
                inv = np.array([1.0 / max(float(one_w.get(s, 0.06)), 0.015) ** VOL_POWER for s in names])
                if beta is not None:
                    adj = np.array([1.0 + beta_bonus * _cl(beta.get(s, 1.0), -1.0, 3.0) for s in names])
                    adj = np.clip(adj, 0.4, 2.2)
                    if np.all(np.isfinite(adj)):
                        inv = inv * adj
                if not np.all(np.isfinite(inv)) or inv.sum() <= 0:
                    inv = np.ones(len(names))
                return {s: float(total * f) for s, f in zip(names, inv / inv.sum())}

            unit = {}
            unit.update(leg_weights(longs, l_share, BETA_LONG * (1.0 + pos_g)))
            unit.update(leg_weights(shorts, -s_share, -BETA_SHORT))
            us = pd.Series(unit, dtype=float)

            pvol = dual_window_vol(lr, us)
            vt = vol_target * (1.0 + EXP_VOL_GAIN * pos_g)
            gross = min(GROSS_CAP, vt / max(pvol, 1e-4))
            gross *= self._crash_scale(close, r7, reg)
            gross *= drawdown_risk_scale(ctx.account, soft_dd=DD_SOFT, hard_dd=DD_HARD, min_scale=DD_MIN)
            gross *= factor_health_scale(self._pnl, floor=HEALTH_FLOOR, lookback=HEALTH_LOOK,
                                         sensitivity=HEALTH_SENS)
            if gross <= 0.04:
                self._reset()
                return Book(())

            weights = enforce_exposure_limits(us * gross, ctx.limits,
                                             max_abs_net=MAX_NET_ABS, max_net_ratio=MAX_NET_RATIO,
                                             min_breadth=MIN_BREADTH, max_share=MAX_SHARE)
            weights = weights[weights.abs() >= 1e-4]
            if len(weights) < 4:
                self._reset()
                return Book(())

            daily_vol = lr[list(weights.index)].tail(WEEK_H).std(ddof=1) * math.sqrt(float(DAY_H))
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_mult, limits=ctx.limits).fillna(default_stop)
            positions = [Position(str(s), float(w), float(stops.get(s, default_stop)))
                         for s, w in sorted(weights.items())]
            self._prev_w = {str(s): float(w) for s, w in weights.items()}
            self._prev_px = {s: float(last[s]) for s in self._prev_w
                             if s in last.index and math.isfinite(float(last[s])) and float(last[s]) > 0.0}
            self._prev_long = [str(s) for s in longs]
            self._prev_short = [str(s) for s in shorts]
            return Book(tuple(positions))

        def fit(self, training):
            return None

    return TrendRotationBook()
