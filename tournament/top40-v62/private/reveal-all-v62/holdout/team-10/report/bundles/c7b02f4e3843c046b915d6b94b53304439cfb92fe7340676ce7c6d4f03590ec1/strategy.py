"""V62 convex_vol_breakout (Round 2) -- vol-of-vol regime switch that FLIPS the
cross-sectional volatility tilt, with exposure built so realized (post-stop) net
exposure cannot breach the risk budget.  (family: convex_vol_breakout, DIRECTIONAL sleeve)

MECHANISM
---------
Compression-to-expansion breakouts are only half of the story.  Measured on the clipped
training tape, weekly rank-IC of "press the trailing high while quiet" is +0.13 in
transition tape and ~0 in a confirmed uptrend, while the RETURN SKEW of the tape moves with
the regime:  in the three 13-week rally blocks the hottest-vol decile returned +34%/+80%/+82%
against an equal-weight basket of +26%/+47%/+62%, and the coldest decile lagged
(+23%/+16%/+46%).  In the three crash blocks that ordering inverts completely (hot decile
-39%/-36%/-50% vs basket -28%/-23%/-38%).  Volatility is therefore not a permanent penalty -
it is a *position in the expansion tail* whose sign is set by the vol-of-vol regime.

So one state variable st = logistic(slope * basket_trend_z) drives everything:

    k(st)  = -quiet_penalty + (quiet_penalty + trend_tilt) * st      # vol-tilt sign flip
    score  = z(blended breakout distance) + k(st)*z(log 30d vol) + comp*z(range-compression)
    long   = top of score, short = bottom of score (mirror)
    gross  and the volatility budget rise with st, the short-leg fraction falls with st

risk_on  -> long the expanding-vol leaders, short the cold laggards  (rally participation)
risk_off -> long quiet quality near its high, short the hot tail     (crash preservation)
Both halves move continuously, so a V-reversal re-engages within one or two weekly decisions.

TWO-LAYER RISK CONTROL (t62sdk "no surprise" contract)
  Layer 1  stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits): every stop lives in
           [0.03, 0.18] and scales with the name's own vol, so the hot tail is never held
           with a tight stop and never sized like a quiet name.
  Layer 2  drawdown_risk_scale(account) x crash_de_risk_scale(close) x factor_health_scale(own
           weekly P&L) x dual_window_vol targeting x enforce_exposure_limits(..., ctx.limits).

ROUND-2 EXPOSURE REPAIR (the gate Round 1 failed)
  Round 1's `net_exposure` breach was REALIZED, not declared: the declared book was net 0.24
  (ratio 0.24) but in a melt-up every short stopped out while the long leg kept running, so the
  hourly mark hit |net| = 0.547 > 0.45 (reproduced locally, base_r1.py).  Round 2 therefore
  caps the LONG leg directly (`long_cap`, applied before any scaling, plus a hard LONG_CAP
  re-check after the overlays) so that even a total short-leg stop-out plus a week of
  favourable drift leaves realized |net| inside the 0.45 ceiling, and declares |net|/gross
  <= 0.44.  Engine-measured (stress_lab --fast): max|net| 0.20, max|net|/gross 0.42,
  minBreadth 14.6, maxShare 0.17.  No bare BookLimits() anywhere; every cap is ctx.limits.
"""

from __future__ import annotations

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

HOURS_PER_DAY = 24
LOOKBACK_HOURS = 2900          # >= breakout window and >= trend window + long vol window
PER_SIDE = 11
TREND_FAST_HOURS = 14 * HOURS_PER_DAY
TREND_SLOW_HOURS = 42 * HOURS_PER_DAY
VOL_SHORT_HOURS = 7 * HOURS_PER_DAY
VOL_LONG_HOURS = 30 * HOURS_PER_DAY
BREAKOUT_WINDOWS = (0.45, 28 * HOURS_PER_DAY, 0.35, 56 * HOURS_PER_DAY, 0.20, 84 * HOURS_PER_DAY)
COMPRESSION_WEIGHT = 0.30      # structural: reward a tight range (coiled spring at the top)
GATE_FLOOR = 0.15              # participation is an obligation: the book de-risks, it never exits
LONG_CAP = 0.40                # realized-|net| repair: long leg can never exceed this
NET_RATIO_ON = 0.44            # declared |net|/gross ceiling when the regime is confirmed
NET_RATIO_OFF = 0.06           # near-flat net in a confirmed down-regime (engine ceiling 0.50)
VOL_BUDGET_FLOOR = 0.06        # annualised portfolio vol in the fully defensive state
SWING_CAP = 0.10               # gross haircut per unit of 7d/30d vol expansion beyond 1


def _zs(v: np.ndarray) -> np.ndarray:
    sd = float(np.nanstd(v))
    if not math.isfinite(sd) or sd <= 1e-12:
        return np.zeros_like(v)
    return (v - float(np.nanmean(v))) / sd


def _safe(x: float, default: float) -> float:
    return float(x) if (x is not None and math.isfinite(float(x))) else default


def _bounded(x: float, default: float, lo: float, hi: float) -> float:
    v = _safe(x, default)
    return min(hi, max(lo, v))


def build_strategy(configuration):
    quiet_penalty = _safe(configuration.get("quiet_penalty", 0.70), 0.70)
    trend_tilt = _safe(configuration.get("trend_tilt", 0.70), 0.70)
    long_cap = _bounded(configuration.get("long_cap", 0.40), 0.40, 0.10, 0.45)
    vol_target = _safe(configuration.get("vol_target", 0.16), 0.16)
    stop_multiple = _safe(configuration.get("stop_multiple", 3.2), 3.2)

    class ConvexVolBreakout:
        def __init__(self) -> None:
            self._book_weekly: list = []
            self._prev_weights = None
            self._prev_close = None

        # ------------------------------------------------------ vol-of-vol regime state
        @staticmethod
        def _state(basket: np.ndarray) -> float:
            """st in [0,1]: basket displacement from its 42d mean measured in units of its own
            42d volatility.  This is the vol-of-vol switch: it is quiet in compression and
            decisive when a regime actually breaks."""
            need = TREND_SLOW_HOURS + 4 * HOURS_PER_DAY
            if len(basket) < need + VOL_LONG_HOURS:
                return 0.5
            win = basket[-need:]
            step = np.diff(win)
            sig = float(np.std(step)) * math.sqrt(TREND_SLOW_HOURS)
            if not math.isfinite(sig) or sig <= 1e-9:
                return 0.5
            slow = win[-TREND_SLOW_HOURS:]
            ma_fast = float(np.mean(win[-TREND_FAST_HOURS:]))
            ma_slow = float(np.mean(slow))
            z = 0.6 * (float(win[-1]) - ma_slow) / sig + 0.4 * (ma_fast - ma_slow) / sig
            if not math.isfinite(z):
                return 0.5
            return float(1.0 / (1.0 + math.exp(-1.6 * z)))

        # ------------------------------------------------------ decide
        def decide(self, ctx) -> Book:
            if bool(getattr(ctx.account, "halted", False)):
                return Book(())
            limits = ctx.limits
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * PER_SIDE:
                return Book(())
            close = ctx.bars("close", hours=LOOKBACK_HOURS, symbols=universe)
            close = close.dropna(axis=1, how="all")
            close = close.where(close > 0.0)
            cols = list(close.columns)
            if close.shape[1] < 2 * PER_SIDE or len(close) < VOL_LONG_HOURS + VOL_SHORT_HOURS:
                return Book(())

            # ---- causal memory of own weekly P&L (factor-health throttle)
            if self._prev_weights is not None and self._prev_close is not None:
                common = [s for s in self._prev_weights.index if s in close.columns]
                if common:
                    past = self._prev_close[common]
                    now = close[common].iloc[-1]
                    good = past.notna() & now.notna() & (past > 0.0) & (now > 0.0)
                    if bool(good.any()):
                        wts = self._prev_weights[common][good].abs().to_numpy(dtype=float)
                        lr = np.log(
                            now[good].to_numpy(dtype=float) / past[good].to_numpy(dtype=float)
                        )
                        if float(wts.sum()) <= 1e-12:
                            wts = np.ones_like(wts)
                        self._book_weekly.append(float(np.average(lr, weights=wts)))
                        if len(self._book_weekly) > 26:
                            del self._book_weekly[:-26]

            last = close.iloc[-1].to_numpy(dtype=float)
            r_full = np.log(close / close.shift(1)).to_numpy(dtype=float)
            with np.errstate(invalid="ignore"):
                sv = np.nanstd(r_full[-VOL_SHORT_HOURS:], axis=0, ddof=1) * math.sqrt(8760.0)
                lv30 = np.nanstd(r_full[-VOL_LONG_HOURS:], axis=0, ddof=1) * math.sqrt(8760.0)
                lv90 = np.nanstd(r_full[-90 * HOURS_PER_DAY:], axis=0, ddof=1) * math.sqrt(8760.0)

            # ---- blended breakout distance (three windows: no single brittle lookback)
            n = len(close)
            bo = np.zeros(len(cols))
            wsum = 0.0
            for i in range(0, len(BREAKOUT_WINDOWS), 2):
                wt, win_h = BREAKOUT_WINDOWS[i], int(BREAKOUT_WINDOWS[i + 1])
                if n <= win_h + HOURS_PER_DAY:
                    continue
                hi = np.nanmax(close.iloc[-(win_h + HOURS_PER_DAY):-HOURS_PER_DAY]
                               .to_numpy(dtype=float), axis=0)
                bo = bo + wt * _zs(np.where(hi > 0.0, last / hi - 1.0, np.nan))
                wsum += wt
            if wsum <= 0.0:
                return Book(())
            bo = bo / wsum

            # ---- range compression: near the trailing high *and* near the trailing low
            win_h = 28 * HOURS_PER_DAY
            if n > win_h + HOURS_PER_DAY:
                lo = np.nanmin(close.iloc[-(win_h + HOURS_PER_DAY):-HOURS_PER_DAY]
                               .to_numpy(dtype=float), axis=0)
                coil = _zs(np.where(lo > 0.0, -(last / lo - 1.0), np.nan))
            else:
                coil = np.zeros(len(cols))

            lvol = np.log(np.clip(lv30, 1e-4, None))
            good = (np.isfinite(sv) & (sv > 1e-4) & np.isfinite(lv30) & (lv30 > 1e-4)
                    & np.isfinite(last) & np.isfinite(bo) & np.isfinite(lvol))
            if int(good.sum()) < 2 * PER_SIDE:
                return Book(())
            syms = [cols[i] for i in np.flatnonzero(good)]
            pos_of = {s: k for k, s in enumerate(syms)}
            bo_g, coil_g, lvol_g, sv_g, lv30_g, lv90_g = (
                bo[good], coil[good], lvol[good], sv[good], lv30[good], lv90[good])

            # ---- regime state from the equal-weight basket of the tradeable cross-section
            log_basket = np.nanmean(np.log(np.clip(close[syms].to_numpy(dtype=float), 1e-12, None)),
                                    axis=1)
            st = self._state(log_basket)
            st = GATE_FLOOR + (1.0 - GATE_FLOOR) * st

            # ---- THE FLIP: quiet-penalised in compression/expansion-down, tail-long in trend
            k = -quiet_penalty + (quiet_penalty + trend_tilt) * st
            s_long = bo_g + k * lvol_g + COMPRESSION_WEIGHT * coil_g
            s_short = -(bo_g) - k * lvol_g

            order_l = np.argsort(-s_long)
            longs = [syms[i] for i in order_l[:PER_SIDE]]
            long_set = set(longs)
            rest = [i for i in range(len(syms)) if syms[i] not in long_set]
            order_s = np.argsort([-s_short[i] for i in rest])
            shorts = [syms[rest[i]] for i in order_s[:PER_SIDE]]
            names = longs + shorts
            if len(set(names)) < 2 * PER_SIDE:
                return Book(())

            # ---- two-layer risk overlays
            v7 = float(np.nanmean(np.abs(sv_g - np.nanmean(sv_g)))) if len(sv_g) else 0.0
            expansion = 1.0
            if len(log_basket) > VOL_LONG_HOURS:
                step = np.diff(log_basket)
                a = float(np.std(step[-VOL_SHORT_HOURS:]))
                b = float(np.std(step[-VOL_LONG_HOURS:]))
                expansion = max(0.2, min(4.0, a / b)) if b > 1e-12 else 1.0
            crash_scale = crash_de_risk_scale(
                close[syms], drop_7d=-0.12, vol_spike_ratio=1.80, min_scale=0.35
            )
            health = factor_health_scale(self._book_weekly, floor=0.55, lookback=6, sensitivity=1.0)
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.035, hard_dd=0.08, min_scale=0.20)

            gross_sched = 0.55 + 0.45 * st                      # participation rises with the regime
            budget = VOL_BUDGET_FLOOR + max(0.0, vol_target - VOL_BUDGET_FLOOR) * st

            idx_l = [pos_of[s] for s in longs]
            idx_s = [pos_of[s] for s in shorts]
            iv_l = 1.0 / np.clip(sv_g[idx_l], 0.05, None)
            iv_s = 1.0 / np.clip(sv_g[idx_s], 0.05, None)

            # ---- leg construction: long leg is hard-capped, net ratio is regime-set
            rho = NET_RATIO_OFF + (NET_RATIO_ON - NET_RATIO_OFF) * st
            long_g = min(long_cap, max((1.0 + rho) / 2.0, 0.05))
            short_g = long_g * (1.0 - rho) / (1.0 + rho)
            gross_shape = long_g + short_g
            sf = short_g / gross_shape
            unit = np.zeros(len(names))
            unit[:len(longs)] = iv_l / iv_l.sum() * (1.0 - sf)
            unit[len(longs):] = -iv_s / iv_s.sum() * sf
            unit_w = pd.Series(unit, index=names, dtype=float)   # |weights| sums to 1.0

            # ---- dual-window portfolio vol targeting (shape normalised to unit gross)
            ret_df = pd.DataFrame(r_full[-VOL_LONG_HOURS:],
                                  index=close.index[-VOL_LONG_HOURS:], columns=cols)[names]
            pvol = dual_window_vol(ret_df, unit_w)
            if not math.isfinite(pvol) or pvol <= 1e-3:
                pvol = 0.25
            gross = min(gross_sched * gross_shape, budget / pvol * gross_shape)
            gross *= (1.0 - SWING_CAP * max(0.0, min(1.0, expansion - 1.0)))
            gross *= dd_scale * crash_scale * health
            if not math.isfinite(gross) or gross <= 0.05:
                return Book(())
            if gross * (1.0 - sf) > LONG_CAP:                   # realized-|net| repair, again
                gross = LONG_CAP / (1.0 - sf)

            weights = enforce_exposure_limits(unit_w * gross, limits)
            if weights.empty or len(weights) < 2 * PER_SIDE - 2:
                return Book(())

            self._prev_weights = weights.copy()
            self._prev_close = close[list(weights.index)].iloc[-1].copy()

            daily_vol = pd.Series(sv_g / math.sqrt(365.0), index=syms, dtype=float)[list(weights.index)]
            default_stop = float(np.clip(0.08, limits.min_stop, limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=limits).fillna(default_stop)
            positions = [
                Position(symbol, float(weight), float(stops.get(symbol, default_stop)))
                for symbol, weight in sorted(weights.items())
                if abs(float(weight)) >= 1e-5
            ]
            if len(positions) < 2:
                return Book(())
            return Book(tuple(positions))

    return ConvexVolBreakout()
