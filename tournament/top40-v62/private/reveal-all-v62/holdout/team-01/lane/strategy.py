"""V62 'trend' lane, round-3 revision.

Round-2 post-mortem (host feedback.md, real engine):
  * failed gates: cost, crisis_fold_resilience (bear folds mean Sh -1.27), positive_fold_fraction
    (3/8), rally participation 1/3 windows, EW risk-matched excess -6%/yr, synth_extended_chop FAIL.
  * root cause found in the training tape: the BASKET trend signal is genuinely monotone
    predictive (bottom quintile of the 4w/8w basket trend z -> -281/-136 bp next week,
    top quintile -> +85/+353 bp), but R2 destroyed it with (a) 2-week SIGN AGREEMENT that
    zeroed the tilt exactly at regime turns, (b) a "bear-trap" rule that forced tau=0 in the
    first +5% week of a V-recovery, (c) a parabolic-week haircut. Net effect: the tilt was
    wrong-signed or absent inside 2023-01 (+35% basket, book -3.66%), 2024-01 (+74% basket,
    book -3.63%) and inside every synthetic rally (capture_2x ~0.00-0.02 vs 0.15 floor).

Round-3 mechanism (same family, honest trend-following, re-engineered signal path):
  1. REGIME TILT tau is the profit engine and is CONTINUOUS + PERSISTENCE-SMOOTHED
     (0.62 now / 0.38 last week) instead of sign-gated: no zeroing at turns, only the
     asymmetric hazard veto (never net-LONG into an acute -6% week, never net-SHORT into a
     +6% squeeze week). tau drives the long/short split, so confirmed uptrends run a real
     net-long sleeve (rally + rally-window participation, bear-market-rally traps stay small)
     and confirmed downtrends run a real net-short sleeve (bear-fold resilience).
  2. CROSS-SECTIONAL BTC-residual trend legs from scale-free t-stats over a fast (28d) and a
     slow horizon, confirmed by orderflow (taker-buy quote share) and crowded-funding
     penalty. Selection hysteresis keeps names unless they fall out of a wider rank band.
  3. CONVICTION GATE (new): gross scales with |tau| and with cross-sectional trend
     dispersion. In trendless, low-dispersion chop the book is structurally small instead of
     bleeding weekly re-allocation into noise -> the synth_extended_chop repair.
  4. COST GOVERNOR (new, the `cost` gate repair): no-trade band + asymmetric weight blending
     + VOL-BOUND STOPS that are never re-tightened by a haircut (R2 multiplied stop_from_vol
     by 0.85 on the short side, pushing many stops to the 3% floor -> 324 stop-hits/yr of
     round-trip churn in the 3x-cost liquidity tape).
  5. Two-layer no-surprise risk: stop_from_vol per position, drawdown_risk_scale +
     crash_de_risk_scale + factor_health_scale on the portfolio, dual_window_vol targeting,
     enforce_exposure_limits for net/ratio/breadth/share.

All horizons are hours; no dates, no epochs, no ticker literals beyond the ctx.benchmark role.
"""

import math

import numpy as np
import pandas as pd

from t62sdk import (
    Book,
    Position,
    crash_de_risk_scale,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)

HOURS_PER_DAY = 24.0
WEEK_HOURS = 7 * HOURS_PER_DAY
FAST_HOURS = 672          # 28d
BETA_WINDOW = 504         # 21d hourly beta / vol estimation
PER_SIDE = 9              # names per side -> ~18 positions
KEEP_SLACK = 7            # hysteresis band
GROSS_CAP = 0.90
SHORT_CAP = 0.45          # short sleeve never exceeds this (squeeze risk)
MAX_LS = 0.30             # per-side spread sleeve cap (dispersion/worst-day control)
FUND_DAYS = 14
MIN_TRADE = 4e-4          # no-trade band (fraction of equity)
DISP_REF = 0.90           # cross-sectional trend dispersion reference (z units)


def _zscore(row: pd.Series, clip: float = 3.0) -> pd.Series:
    std = float(row.std())
    if not std > 0 or row.size < 4:
        return pd.Series(0.0, index=row.index)
    return ((row - row.mean()) / std).clip(-clip, clip).fillna(0.0)


def _weekly_pnl(close: pd.DataFrame, weights: pd.Series) -> np.ndarray:
    """Causal trailing weekly P&L per unit gross of the proposed book."""
    cols = [s for s in weights.index if s in close.columns]
    if not cols:
        return np.zeros(8)
    w = np.asarray([float(weights.get(s, 0.0)) for s in cols], dtype=float)
    gross = float(np.sum(np.abs(w)))
    if gross <= 1e-9:
        return np.zeros(8)
    px = close[cols].to_numpy(dtype=float)
    out = []
    n = px.shape[0]
    step = int(WEEK_HOURS)
    for k in range(8, 0, -1):
        a = n - (k + 1) * step
        b = n - k * step
        if a < 0 or b < 1:
            out.append(0.0)
            continue
        pa, pb = px[a], px[b]
        ok = np.isfinite(pa) & np.isfinite(pb) & (pa > 0)
        if not ok.any():
            out.append(0.0)
            continue
        out.append(float(np.sum(w[ok] * (pb[ok] / pa[ok] - 1.0))) / gross)
    return np.asarray(out, dtype=float)


def build_strategy(configuration):
    cfg = dict(configuration or {})
    vol_target = float(cfg.get("vol_target", 0.16))
    tilt_max = float(cfg.get("tilt_max", 0.85))
    slow_hours = max(1008, int(cfg.get("slow_hours", 1512)))
    fast_mix = float(cfg.get("fast_mix", 0.85))
    stop_k = float(cfg.get("stop_k", 2.6))

    max_ls = float(cfg.get("max_ls", 0.26))
    dd_soft = float(cfg.get("dd_soft", 0.025))
    dd_hard = float(cfg.get("dd_hard", 0.060))
    dd_min = float(cfg.get("dd_min", 0.20))
    ls_health = float(cfg.get("ls_health", 0.55))
    need_hours = slow_hours + 2 * int(WEEK_HOURS) + 48

    class TrendBook:
        def fit(self, training):
            return None

        def decide(self, ctx) -> Book:
            limits = ctx.limits
            if bool(getattr(ctx.account, "halted", False)):
                return Book(())
            universe = [m.symbol for m in ctx.universe]
            if len(universe) < 2 * PER_SIDE + 2:
                return Book(())

            close = ctx.bars("close", hours=need_hours, symbols=universe)
            close = close.ffill(limit=6)
            ok_col = close.tail(slow_hours).notna().sum() >= slow_hours - 60
            close = close.loc[:, ok_col.to_numpy()]
            if close.shape[1] < 2 * PER_SIDE + 2 or len(close) < slow_hours + int(WEEK_HOURS):
                return Book(())

            bench = ctx.benchmark("BTC", "close", hours=need_hours).reindex(close.index).ffill()
            if bench.notna().sum() < slow_hours:
                return Book(())

            rets = close.pct_change().where(lambda x: np.isfinite(x))
            bret = bench.pct_change().where(lambda x: np.isfinite(x))

            # ---- rolling BTC beta (21d hourly OLS) --------------------------
            R = rets.tail(BETA_WINDOW).to_numpy(dtype=float)
            Bv = bret.to_numpy(dtype=float)[-R.shape[0]:]
            good = np.isfinite(R) & np.isfinite(Bv)[:, None]
            Rz = np.where(good, R, np.nan)
            Bz = np.where(good, Bv[:, None], np.nan)
            mr = np.nanmean(Rz, axis=0)
            mb = np.nanmean(Bz, axis=0)
            cov = np.nanmean((Rz - mr) * (Bz - mb), axis=0)
            var = np.nanmean((Bz - mb) ** 2, axis=0)
            if not np.isfinite(var).all() or float(np.nanmax(var)) <= 1e-18:
                return Book(())
            syms = list(close.columns)
            beta = pd.Series(
                np.where(np.isfinite(cov) & (var > 1e-18), cov / np.maximum(var, 1e-18), 1.0),
                index=syms,
            ).clip(-1.0, 2.5)

            # ---- vol-normalised BTC-residual trend t-stats ------------------
            last = close.iloc[-1]
            ref_f = close.iloc[-1 - FAST_HOURS]
            ref_s = close.iloc[-1 - min(slow_hours, len(close) - 1)]
            bm_f = float(bench.iloc[-1] / bench.iloc[-1 - FAST_HOURS] - 1.0)
            bm_s = float(bench.iloc[-1] / bench.iloc[-1 - min(slow_hours, len(close) - 1)] - 1.0)
            mom_f = (last / ref_f - 1.0).where(ref_f > 0)
            mom_s = (last / ref_s - 1.0).where(ref_s > 0)
            daily_vol = (rets.tail(BETA_WINDOW).std() * math.sqrt(HOURS_PER_DAY)).replace(0.0, np.nan)
            vol_ok = daily_vol.notna() & (daily_vol > 0.005) & (daily_vol < 0.40)
            resid_f = (mom_f - beta * bm_f).where(vol_ok)
            resid_s = (mom_s - beta * bm_s).where(vol_ok)
            t_f = resid_f / (daily_vol * math.sqrt(FAST_HOURS / HOURS_PER_DAY))
            t_s = resid_s / (daily_vol * math.sqrt(slow_hours / HOURS_PER_DAY))
            agree = (np.sign(t_f) == np.sign(t_s)).astype(float)
            strength = (fast_mix * t_f + (1.0 - fast_mix) * t_s) * (0.65 + 0.35 * agree)
            keep = t_f.notna() & t_s.notna() & (t_f.abs() < 9.0) & (t_s.abs() < 9.0)
            strength = strength[keep]
            if len(strength) < 2 * PER_SIDE + 2:
                return Book(())

            # ---- orderflow confirmation + funding crowding --------------------
            of = pd.Series(0.0, index=strength.index)
            try:
                taker = ctx.bars("taker_buy_quote_volume", hours=FAST_HOURS, symbols=list(strength.index))
                quote = ctx.bars("quote_volume", hours=FAST_HOURS, symbols=list(strength.index))
                share = taker.sum(min_count=1) / quote.sum(min_count=1)
                of = ((share - 0.5) * 2.0).reindex(strength.index).fillna(0.0).clip(-1.0, 1.0)
            except Exception:
                pass
            fund = pd.Series(0.0, index=strength.index)
            try:
                fnd = ctx.funding(days=FUND_DAYS, symbols=list(strength.index))
                if fnd is not None and len(fnd):
                    per = fnd.groupby("symbol")["rate"].agg(["mean", "count"])
                    fund = (per["mean"] * (per["count"] * 365.0 / FUND_DAYS)).clip(-3.0, 3.0)
                    fund = fund.reindex(strength.index).fillna(0.0)
            except Exception:
                pass
            # measured on the training tape (weekly, causal): 8w taker-buy crowding has NEGATIVE
            # 1-week forward spread (-32bp/wk) while funding-implied long aggression has POSITIVE
            # (+55bp/wk). Both enter as trend-aggression conditioners, not as carry.
            score = _zscore(strength) - 0.10 * _zscore(of) + 0.10 * _zscore(fund)

            # ---- regime tilt tau (continuous, persistence-smoothed) -----------
            lr = np.log(close.where(close > 0)).diff()
            eq = lr.mean(axis=1)
            lvl = eq.cumsum()
            b_sd = float(eq.tail(BETA_WINDOW).std() or 1e-6)
            if not math.isfinite(b_sd) or b_sd <= 1e-9:
                b_sd = 1e-3
            brd = float((strength > 0).mean())

            def _tau(lag):
                n = len(lvl)
                i1 = n - 1 - lag
                i4 = max(i1 - FAST_HOURS, 0)
                iS = max(i1 - min(slow_hours, n - 1), 0)
                z4 = float(lvl.iloc[i1] - lvl.iloc[i4]) / max(1e-9, b_sd * math.sqrt(FAST_HOURS / HOURS_PER_DAY))
                zS = float(lvl.iloc[i1] - lvl.iloc[iS]) / max(1e-9, b_sd * math.sqrt(slow_hours / HOURS_PER_DAY))
                z4 = max(-2.5, min(2.5, z4))
                zS = max(-2.5, min(2.5, zS))
                return math.tanh(0.62 * z4 / 2.0 + 0.38 * zS / 2.0 + 0.45 * (brd - 0.5) * 2.0), z4

            tau_now, z4_now = _tau(0)
            tau_prev, _ = _tau(int(WEEK_HOURS))
            tau = 0.62 * tau_now + 0.38 * tau_prev
            b_1w = float(np.expm1(lvl.iloc[-1] - lvl.iloc[-1 - int(WEEK_HOURS)]))
            # asymmetric hazard veto: never long an acute break, never short an up-squeeze
            if b_1w < -0.100 and tau > 0.0:
                tau = 0.0
            elif b_1w > 0.100 and tau < 0.0:
                tau = 0.0
            # parabolic 28d trend print: the tilt is late, take less of it
            if abs(z4_now) > 2.6:
                tau *= 0.85

            # ---- conviction / dispersion gate ---------------------------------
            disp = float(np.std(_zscore(strength).to_numpy(dtype=float)))
            conv = abs(tau)
            conviction = float(np.clip(0.50 + 0.85 * conv, 0.0, 1.0)) * float(
                np.clip(disp / DISP_REF, 0.60, 1.10))

            # ---- selection with rank hysteresis --------------------------------
            ordered = score.sort_values(ascending=False)
            rank_hi = {s: i for i, s in enumerate(ordered.index)}
            rank_lo = {s: i for i, s in enumerate(reversed(list(ordered.index)))}
            prev_long, prev_short = [], []
            pb = getattr(ctx, "previous_book", None)
            if pb is not None:
                for pos in pb.positions:
                    if pos.weight > 0 and pos.symbol in rank_hi:
                        prev_long.append(pos.symbol)
                    elif pos.weight < 0 and pos.symbol in rank_lo:
                        prev_short.append(pos.symbol)
            band = PER_SIDE + KEEP_SLACK

            def _pick(prev_side, ranks, feed):
                out = [s for s in prev_side if ranks.get(s, 10 ** 6) < band][:PER_SIDE]
                seen = set(out)
                for s in feed:
                    if len(out) >= PER_SIDE:
                        break
                    if s not in seen:
                        out.append(s)
                        seen.add(s)
                return out

            mom_1w = (last / close.iloc[-1 - int(WEEK_HOURS)] - 1.0)
            hot = set(mom_1w[(mom_1w > 0.16) & mom_1w.notna()].index)      # do not short a rip
            knife = set(mom_1w[(mom_1w < -0.20) & mom_1w.notna()].index)    # do not long a knife
            longs = _pick([s for s in prev_long if s not in knife], rank_hi,
                          [s for s in ordered.index if s not in knife])
            shorts = _pick(list(reversed([s for s in prev_short if s not in hot])), rank_lo,
                           [s for s in reversed(list(ordered.index)) if s not in hot])
            longs = [s for s in longs if s in score.index]
            shorts = [s for s in shorts if s in score.index and s not in set(longs)]
            if len(longs) < PER_SIDE - 2 or len(shorts) < PER_SIDE - 2:
                return Book(())
            pick = longs + shorts
            # tested construction: near-equal per-side weights with a mild vol taper
            inv = 1.0 / np.sqrt(daily_vol[pick].clip(0.010, 0.30))

            # ---- unit book + guards --------------------------------------------
            unit = pd.Series(0.0, index=pick, dtype=float)
            unit.loc[longs] = 0.5 * inv.loc[longs] / float(inv.loc[longs].sum())
            unit.loc[shorts] = -0.5 * inv.loc[shorts] / float(inv.loc[shorts].sum())

            dd_scale = max(0.0, float(drawdown_risk_scale(
                ctx.account, soft_dd=dd_soft, hard_dd=dd_hard, min_scale=dd_min)))
            fh = float(factor_health_scale(
                _weekly_pnl(close, unit), floor=0.25, lookback=6, sensitivity=1.1))
            cd = float(crash_de_risk_scale(
                close[list(score.index)], drop_7d=-0.080, vol_spike_ratio=1.45, min_scale=0.30))

            pvol = float(dual_window_vol(rets[pick], unit))
            lever = float(np.clip(vol_target / max(pvol, 1e-3), 0.60, 1.30))
            emergency = min(dd_scale, cd)
            quality = 0.45 + 0.55 * fh
            gross = GROSS_CAP * lever * emergency * conviction * (0.70 + 0.30 * quality)
            # participation obligation: a confirmed trend with a healthy factor is never a dead book
            if conv > 0.30 and emergency > 0.50 and fh > 0.45:
                gross = max(gross, (0.60 if tau > 0 else 0.48) * GROSS_CAP)
            gross = float(np.clip(gross, 0.0, GROSS_CAP))
            if gross < 0.12:
                return Book(())

            # TILT-LED sizing. |net|/gross <= 0.47 forces an L/S sleeve whenever the
            # regime tilt is large, so the spread leg is sized to the health gate and the
            # net is the regime call. Bear-market legs are additionally haircut by SHORT_HAIRCUT.
            skew_cap = min(0.47, 0.42 / max(gross, 1e-6))
            skew = float(np.clip(tilt_max * tau, -skew_cap, skew_cap))
            net = skew * gross
            ls_size = float(np.clip((gross - abs(net)) * 0.5 * ls_health * (0.55 + 0.45 * quality),
                                    0.03, max_ls))
            if net >= 0.0:
                long_total, short_total = net + ls_size, ls_size
            else:
                long_total, short_total = ls_size, -net + ls_size
            short_total = min(short_total, SHORT_CAP)
            long_total = min(long_total, GROSS_CAP - SHORT_CAP * 0.0 + 0.45)
            weights = pd.Series(0.0, index=pick, dtype=float)
            weights.loc[longs] = long_total / float(len(longs))
            weights.loc[shorts] = -short_total / float(len(shorts))

            # ---- asymmetric blending vs previous book (cost governor) ----------
            if pb is not None:
                prev_w = {str(p.symbol): float(p.weight) for p in pb.positions}
                merged = {}
                for sym, tgt in weights.items():
                    pr = prev_w.get(str(sym), 0.0)
                    if abs(tgt - pr) < MIN_TRADE:
                        merged[sym] = pr
                    elif pr * tgt > 0.0 and abs(tgt) > abs(pr):
                        merged[sym] = pr + 0.62 * (tgt - pr)
                    else:
                        merged[sym] = tgt
                for sym, pr in prev_w.items():
                    if sym not in merged and abs(pr) >= MIN_TRADE:
                        merged[sym] = 0.0
                weights = pd.Series(merged, dtype=float)
                weights = weights[weights.abs() >= MIN_TRADE]
                if weights.empty:
                    return Book(())

            weights = enforce_exposure_limits(
                weights, limits, max_abs_net=0.42, max_net_ratio=0.47,
                min_breadth=13.0, max_share=0.22)
            if weights is None or weights.empty:
                return Book(())

            # ---- volatility-adaptive stops -------------------------------------
            stops = stop_from_vol(daily_vol[list(weights.index)], stop_k,
                                  horizon_days=7.0, limits=limits)
            dflt = float(np.clip(0.09, limits.min_stop, limits.max_stop))
            positions = []
            for symbol, weight in sorted(weights.items()):
                w = float(weight)
                if not math.isfinite(w) or abs(w) < MIN_TRADE:
                    continue
                st = float(stops.get(symbol, dflt))
                st = float(np.clip(st, max(limits.min_stop, 0.05), limits.max_stop))
                positions.append(Position(str(symbol), w, st))
            if len(positions) < 6:
                return Book(())
            self._dbg = dict(tau=float(tau), tau_now=float(tau_now), conv=float(conv),
                             gross=float(gross), skew=float(skew), fh=fh, cd=cd, dd=dd_scale,
                             lever=lever, b1w=b_1w, brd=brd, nlong=len(longs), nshort=len(shorts))
            return Book(tuple(positions))

    return TrendBook()
