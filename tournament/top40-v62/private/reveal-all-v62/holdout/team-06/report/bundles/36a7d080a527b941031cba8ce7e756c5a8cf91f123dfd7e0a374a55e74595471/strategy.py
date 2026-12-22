"""V62 trend sleeve v3: split-leg XS trend (quality-trend longs vs momentum-losers shorts) +
fast magnitude net sleeve (rally participation) + two-speed causal factor guard w/ bull override,
deadband rebalancing, two-layer risk (stop_from_vol + drawdown/crash/vol throttles).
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

_FAST = 672            # 4w hourly
_MID = 336             # 2w hourly
_SLOW = 2184           # 13w hourly
_LONGW = 1344          # 8w hourly
_LOOKBACK = 2856
_WEEK = 168
_N_LONG = 12
_N_SHORT = 10
_MIN_COVER = 0.55
_TINY = 1e-12
_GUARD_WEEKS = 8
# long leg: trend + quality ; short leg: pure fast-momentum losers (split scan r5)
_LW = (0.28, 0.12, 0.18, 0.14, -0.40)   # m4, m8, tres, flow, vol
_SW = (0.55, 0.30, 0.15)                # m4, m2, tres (as losers)
_BOUNCE_CUT = 0.035


def _trend_moments(a, mm):
    fin = np.isfinite(a)
    c = np.maximum(fin.sum(axis=0).astype(float), 1.0)
    z = np.where(fin, a, 0.0)
    mean = z.sum(axis=0) / c
    zm = np.where(fin, mm[:, None], 0.0)
    mean_m = zm.sum(axis=0) / c
    var = np.maximum((np.where(fin, a * a, 0.0).sum(axis=0) - c * mean * mean) / np.maximum(c - 1.0, 1.0), _TINY)
    cov = (np.where(fin, a * mm[:, None], 0.0).sum(axis=0) - c * mean * mean_m) / np.maximum(c - 1.0, 1.0)
    varm = np.maximum((np.where(fin, mm[:, None] ** 2, 0.0).sum(axis=0) - c * mean_m * mean_m)
                      / np.maximum(c - 1.0, 1.0), _TINY)
    beta = np.clip(cov / varm, 0.0, 2.5)
    rmean = mean - beta * mean_m
    rvar = np.maximum(var - 2.0 * beta * cov + beta * beta * varm, _TINY)
    t_res = rmean * np.sqrt(c) / np.sqrt(rvar)
    return t_res, fin.sum(axis=0) / float(a.shape[0])


def _clip1(x):
    return float(max(-1.0, min(1.0, x))) if np.isfinite(x) else 0.0


def _zs(v):
    v = np.asarray(v, dtype=float)
    ok = np.isfinite(v)
    out = np.full(v.shape, np.nan)
    if ok.sum() < 4:
        return out
    mu, sd = float(np.mean(v[ok])), float(np.std(v[ok], ddof=1))
    if not np.isfinite(sd) or sd <= _TINY:
        return out
    out[ok] = np.clip((v[ok] - mu) / sd, -2.5, 2.5)
    return out


def build_strategy(configuration):
    cfg = configuration or {}
    vol_target = float(cfg.get("vol_target", 0.20))
    max_gross = float(cfg.get("max_gross", 0.72))
    tilt_frac = float(cfg.get("tilt_frac", 0.42))
    stop_multiple = float(cfg.get("stop_multiple", 2.6))
    guard_floor = 0.28           # fixed: guard depth in factor distress
    deadband = float(cfg.get("deadband", 0.010))
    crash_drop = -0.08         # fixed: 7d basket drop that arms the crash throttle
    dd_soft = 0.045            # fixed: soft drawdown threshold for the account throttle
    # fixed research constants
    bull_boost = 0.65      # guard override strength in confirmed bull regimes
    mag_w = 0.55           # weight of magnitude regime vs t-stat regime
    bear_asym = 0.75       # damp short-side tilt

    class TrendBook:
        def decide(self, ctx):
            account = getattr(ctx, "account", None)
            if account is not None and bool(getattr(account, "halted", False)):
                return Book(())
            limits = ctx.limits
            universe = [str(m.symbol) for m in ctx.universe]
            if len(universe) < _N_LONG + _N_SHORT + 4:
                return Book(())
            try:
                close = ctx.bars("close", hours=_LOOKBACK, symbols=universe)
            except Exception:
                return Book(())
            close = close.where(close > 0.0)
            close = close.loc[:, close.notna().tail(_FAST).any(axis=0)]
            if len(close) < _SLOW + 40 or close.shape[1] < _N_LONG + _N_SHORT + 4:
                return Book(())
            cols = list(close.columns)
            logc = np.log(close.to_numpy(dtype=float))
            lr = np.full_like(logc, np.nan)
            lr[1:] = logc[1:] - logc[:-1]
            finite = np.isfinite(lr)
            mk = np.where(finite, lr, 0.0).sum(axis=1) / np.maximum(finite.sum(axis=1), 1.0)

            t_res_f, cover_f = _trend_moments(lr[-_FAST:], mk[-_FAST:])
            _, cover_s = _trend_moments(lr[-_SLOW:], mk[-_SLOW:])
            usable = (cover_s >= _MIN_COVER) & (cover_f >= 0.60) & np.isfinite(t_res_f)

            flow = np.zeros(len(cols))
            vol4 = np.zeros(len(cols))
            try:
                qv = ctx.bars("quote_volume", hours=_FAST, symbols=cols).to_numpy(dtype=float)
                tb = ctx.bars("taker_buy_quote_volume", hours=_FAST, symbols=cols).to_numpy(dtype=float)
                good = np.isfinite(qv) & np.isfinite(tb) & (qv > 0.0)
                sq = np.where(good, qv, 0.0).sum(axis=0)
                st = np.where(good, tb, 0.0).sum(axis=0)
                with np.errstate(divide="ignore", invalid="ignore"):
                    flow = np.where(sq > 0.0, st / np.maximum(sq, _TINY) - 0.5, np.nan)
                vol4 = np.nanstd(lr[-_FAST:], axis=0) * math.sqrt(24.0 * 365.0)
            except Exception:
                pass

            mom2 = logc[-1] - logc[-_MID - 1]
            mom4 = logc[-1] - logc[-_FAST - 1]
            mom8 = logc[-1] - logc[-_LONGW - 1]

            # ---------- regime tilt (magnitude fast + t-stat robust) -----------------
            m1v = float(np.sum(mk[-_WEEK:]))
            m2v = float(np.sum(mk[-_MID:]))
            m4v = float(np.sum(mk[-_FAST:]))
            m13v = float(np.sum(mk[-_SLOW:]))
            mf = mk[-_FAST:]
            t4 = float(np.mean(mf) / max(np.std(mf, ddof=1), _TINY) * math.sqrt(len(mf)))
            raw_mag = 0.45 * _clip1(m4v / 0.12) + 0.35 * _clip1(m2v / 0.08) + 0.20 * _clip1(m13v / 0.35)
            regime = mag_w * raw_mag + (1.0 - mag_w) * math.tanh(2.2 * t4)
            knife = _clip1((-m1v - 0.04) / 0.06)              # falling knife this week: no long-boost
            if regime > 0.0:
                regime *= (1.0 - 0.6 * knife)
            else:
                regime *= bear_asym
            regime = float(np.clip(regime, -1.0, 1.0))
            up_frac = float(np.nanmean(np.where(np.isfinite(mom4), (mom4 > 0.0).astype(float), np.nan)))
            if up_frac > 0.62 and regime > -0.2 and knife < 0.5:
                regime = max(regime, 0.15)
            if regime > 0.0:
                regime = min(regime * 1.25, 1.0)   # bulls saturate faster: participation must be decisive
            tau = float(np.clip(tilt_frac * regime, -0.42, 0.44))
            panic = 0.0
            for kk in range(1, 5):                            # stateless recent-crash flag
                a0 = -_WEEK * kk
                a1 = -_WEEK * (kk - 1)
                seg = float(np.sum(mk[a0:a1])) if a1 != 0 else float(np.sum(mk[a0:]))
                if seg < -0.08:
                    panic = 1.0
            # squeeze governor: the SHORT leg is the rally/squeeze risk; shrink it hard when
            # the tape itself is rising or has just crashed (V-bottoms). Long leg keeps trend.
            mom1 = logc[-1] - logc[-1 - _WEEK]
            sq_shrink = 1.0
            up1 = float(np.mean([(x > 0.0) for x in mom1 if np.isfinite(x)]))
            if m1v > 0.04 and up1 > 0.52:
                sq_shrink = min(sq_shrink, 1.0 - min((m1v - 0.04) / 0.06, 1.0) * (0.65 if up1 < 0.65 else 0.80))
            if panic > 0.0:
                sq_shrink = min(sq_shrink, 0.50 if up1 < 0.60 else 0.40)
                tau = min(tau, 0.10)              # no net-long sleeve while the tape is post-crash


            def _c(v):
                z = _zs(np.where(usable, v, np.nan))
                return np.where(np.isfinite(z), z, 0.0)

            vw = _LW[4]                                   # quality/low-vol long leg is the edge; rally beta comes from the net sleeve
            L = (_LW[0] * _c(mom4) + _LW[1] * _c(mom8) + _LW[2] * _c(t_res_f)
                 + _LW[3] * _c(flow) + vw * _c(vol4))
            Sh = -(_SW[0] * _c(mom4) + _SW[1] * _c(mom2) + _SW[2] * _c(t_res_f))
            L = np.where(usable, L, -1e9)
            Sh = np.where(usable, Sh, -1e9)

            # ---------- legs ------------------------------------------------------------
            colidx = {c: j for j, c in enumerate(cols)}
            ranked_l = [cols[j] for j in np.argsort(-L, kind="stable") if L[j] > -1e8]
            ranked_s = [cols[j] for j in np.argsort(-Sh, kind="stable") if Sh[j] > -1e8]
            lset = set(ranked_l[:_N_LONG])
            longs = ranked_l[:_N_LONG]
            shorts = []
            strict_s = regime > 0.15
            dvol1 = np.nanstd(lr[-_WEEK:, :], axis=0)
            vmed = float(np.nanmedian(dvol1)) if np.isfinite(dvol1).any() else 0.0
            for sym in ranked_s:
                if sym in lset:
                    continue
                j = colidx.get(sym, -1)
                if j < 0:
                    continue
                m1s = float(mom1[j]) if np.isfinite(mom1[j]) else 0.0
                m4s = float(mom4[j]) if np.isfinite(mom4[j]) else 0.0
                if m1s > _BOUNCE_CUT:
                    continue                       # bouncing loser: momentum-crash victim
                if vmed > 0 and np.isfinite(dvol1[j]) and dvol1[j] > 1.8 * vmed:
                    continue                       # hyper-volatile: squeeze fuel, do not short
                if strict_s and m1s > 0.0 and m4s > 0.0:
                    continue                       # confirmed rebounder in a bull: never short
                shorts.append(sym)
                if len(shorts) >= _N_SHORT:
                    break
            if len(shorts) < 5:
                for sym in ranked_s:
                    if len(shorts) >= _N_SHORT:
                        break
                    if sym not in lset and sym not in shorts:
                        shorts.append(sym)
            if len(longs) < 8 or len(shorts) < 5:
                return Book(())

            leg_l, leg_s = (1.0 + tau) / 2.0, (1.0 - tau) / 2.0
            if regime > 0.35:
                shr = 1.0 - 0.55 * (regime - 0.35)
                leg_s *= shr
                leg_l = 1.0 - leg_s
            leg_s *= sq_shrink
            leg_l = 1.0 - leg_s
            colidx = {c: j for j, c in enumerate(cols)}
            def leg_w(syms, arr):
                raw = [0.55 + 0.45 * min(max(arr[colidx[s]], 0.0) / 2.0, 1.0) for s in syms]
                tot = sum(raw) + 1e-12
                return [r / tot for r in raw]
            wl = leg_w(longs, L)
            ws = leg_w(shorts, Sh)
            unit = pd.Series(0.0, index=longs + shorts, dtype=float)
            for s, wv in zip(longs, wl):
                unit.loc[s] = leg_l * wv
            for s, wv in zip(shorts, ws):
                unit.loc[s] = -leg_s * wv

            lr_df = pd.DataFrame(lr, index=close.index, columns=cols)
            pvol = dual_window_vol(lr_df, unit)

            # ---------- causal factor guard: the spread's own weekly P&L ----------------
            fseries = []
            for k in range(_GUARD_WEEKS, 0, -1):
                off = _WEEK * k
                if len(logc) - off - _FAST - 1 <= 0:
                    continue
                past = logc[-off - 1] - logc[-off - 1 - _FAST]
                pv = _zs(np.where(np.isfinite(past), past, np.nan))
                if np.isfinite(pv).sum() < _N_LONG + _N_SHORT:
                    continue
                ordr = np.argsort(-np.nan_to_num(pv, nan=-1e9), kind="stable")
                lg = ordr[:_N_LONG]
                sh = ordr[-_N_SHORT:]
                wk = logc[-off + _WEEK - 1] - logc[-off - 1]
                val = float(np.nanmean(np.where(np.isfinite(wk[lg]), wk[lg], 0.0))
                            - np.nanmean(np.where(np.isfinite(wk[sh]), wk[sh], 0.0)))
                fseries.append(val)
            health = factor_health_scale(fseries, floor=guard_floor, lookback=_GUARD_WEEKS, sensitivity=1.0)
            health_fast = factor_health_scale(fseries, floor=guard_floor, lookback=3, sensitivity=1.2)
            health = min(health, max(health_fast, 0.5 * (health + 1.0)))
            health_eff = health + (1.0 - health) * bull_boost * max(regime, 0.0) * (1.0 - panic)

            dd_scale = drawdown_risk_scale(account, soft_dd=dd_soft, hard_dd=0.09, min_scale=0.20)
            crash = crash_de_risk_scale(close, drop_7d=crash_drop, vol_spike_ratio=1.8, min_scale=0.30)
            # directionality: a vol spike under a CONFIRMED uptrend is upside rotation, not a crash.
            # only the downside part of the crash throttle de-risks in a bull (keeps tail protection
            # via the drop leg, keeps participation via the vol leg).
            bull_conf = min(max(regime, 0.0), 1.0)
            m7 = float(np.sum(mk[-_WEEK:]))
            crash_eff = 1.0 - (1.0 - crash) * (1.0 - 0.65 * bull_conf * (1.0 if m7 > -0.03 else 0.0))
            scale = max(0.10, min(1.0, dd_scale * health_eff * crash_eff))
            gross = min(max_gross, float(limits.gross) * 0.99, vol_target * scale / max(pvol, 1e-6))

            weights = unit * gross
            pb = getattr(ctx, "previous_book", None)
            if pb is not None and deadband > 0.0:
                for p in pb.positions:
                    s = str(p.symbol)
                    if s in weights.index:
                        wv = float(p.weight)
                        wn = float(weights.loc[s])
                        if np.sign(wn) == np.sign(wv) and abs(wn - wv) < deadband:
                            weights.loc[s] = wv

            weights = enforce_exposure_limits(weights, limits)
            if weights.empty:
                return Book(())

            names = list(weights.index)
            dvol = pd.Series({s: float(np.nanstd(lr[-_WEEK:, colidx[s]], ddof=1)) * math.sqrt(24.0)
                              for s in names if s in colidx})
            default_stop = float(np.clip(0.10, limits.min_stop, limits.max_stop))
            stops = stop_from_vol(dvol, stop_multiple, limits=limits).fillna(default_stop)
            positions = [
                Position(str(sym), float(wt),
                         float(np.clip(stops.get(sym, default_stop), limits.min_stop, limits.max_stop)))
                for sym, wt in sorted(weights.items()) if abs(float(wt)) > 2e-5
            ]
            return Book(tuple(positions))

    return TrendBook()
