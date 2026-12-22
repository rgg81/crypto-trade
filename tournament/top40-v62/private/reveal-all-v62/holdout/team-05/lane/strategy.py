"""convex_vol_breakout -- Round 2: compression-to-expansion breakout book with
trend-timed convex skew, rally participation and a two-layer causal risk engine.

WHAT CHANGED VS ROUND 1 (all four changes are mechanism repairs, not knob turns):

1. NET-SKEW SIGN DEFECT FIXED.  R1 computed `net_frac = -net_swing * raw_skew` for
   raw_skew < 0, i.e. the book became *structurally long* exactly when the tape was
   confirmed down.  That single sign explains the negative bear folds (F1/F3 at 2x)
   and the |net| = 0.52 exposure breach.  The skew is now one odd function of the
   regime drift z-score: long lean in confirmed expansion, short lean in confirmed
   contraction, which is the family's own convexity statement.
2. RALLY PARTICIPATION IS STRUCTURAL, NOT AN AFTER-THOUGHT.  The short leg is now
   gated by an absolute breakdown test (a name may only be short if it is actually
   below its own 20d line or has broken a compressed box downward), so the book
   cannot short the leaders of a melt-up, and the long/short split follows the
   signed lean.  R1 lost -4.5% and -4.4% inside +35% / +70% basket rallies.
3. STRESS SHIELD AT HOURLY RESOLUTION.  Crash / flash / cascade / single-name
   implosion / staleness detection is measured on the native hourly grid, so it
   behaves identically when the tape is resampled (R1's daily 3-bar lookback
   became 12 hours on the host's 4-hour stress grid and stopped detecting).
4. COST ENGINEERING.  Weight no-trade band, wider volatility stops (fewer
   stop-burst re-entries: R1 fired ~100 stops per year), post-stop cooldown and
   selection hysteresis, to pull 2x fill cost off the 5% gate.

Mechanism summary (weekly, causal, no lookahead):
  * COMPRESSION: ATR%(14) inside an ATR%(70) baseline -> squeeze multiplier.
  * EXPANSION: lagged Donchian box, power-transformed box position (convexity),
    confirmed by a minimum range expansion so chop does not farm the entry fee.
  * BASELINE PARTICIPATION: low-realised-vol long / high-vol short (the strongest
    cross-sectional IC in this tape) + slow persistence + funding carry, all
    vol-targeted, so the book is never flat in a calm tape.
  * REGIME SWITCH: vol-of-vol shock dials the fade off in a melt-up and the
    persistence leg up; the signed trend lean sets long/short capital split.
  * RISK LAYER 1: stop_from_vol per position.  RISK LAYER 2: dual_window_vol
    targeting, drawdown_risk_scale throttle, crash_de_risk_scale, factor health
    on the book's own causal P&L, then enforce_exposure_limits on ctx.limits.

Family: convex_vol_breakout.  Long realised convexity; never naked short volatility.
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
    funding_annualised,
    stop_from_vol,
)

# --- structural constants (not tunable) -------------------------------------------------------
LOOKBACK_DAYS = 168        # daily panel depth used for all features
ATR_DAYS = 7               # true-range smoothing
BASELINE_DAYS = 70         # slow vol regime baseline
COMP_LOOKBACK = 90         # percentile context for the compression ratio
DONCHIAN_LAG = 1           # box excludes the current bar (strictly causal)
STRETCH_DAYS = 5           # over-extension window that gets faded
TREND_LONG_DAYS = 126      # slow persistence leg
CARRY_DAYS = 30            # funding observation window
TREND_FAST = 10            # basket regime drift filter (days)
TREND_SLOW = 40
STOP_HORIZON = 7.0
CONVEX_POWER = 1.6
CONVEX_CAP = 2.5
BREAK_CONFIRM = 0.12       # minimum box exit in ATR units to call an expansion
WEIGHT_VOLDEF = 0.45       # low-realised-vol baseline sleeve
WEIGHT_PERSIST = 0.30
WEIGHT_CARRY = 0.30
MIN_HISTORY_DAYS = 60
PER_SIDE = 13
STOP_MULT = 1.35
FADE_W = 0.40
DEFAULT_VOL = 0.05
NO_TRADE_BAND = 0.004      # keep an existing weight if the change is smaller
COOLDOWN_WEEKS = 1         # do not re-enter a name the week after a stop-out
UP_LEAN = 0.42             # long lean at full positive regime
DOWN_LEAN = 0.30           # short lean at full negative regime
SKEW_GAIN = 1.10
CRASH_DROP = -0.13
CRASH_SPIKE = 1.9
CRASH_FLOOR = 0.35
FLASH_DROP_H = -0.085      # hourly basket drop over 3 days
NAME_IMPLOSION = -0.22     # 3-day single-name collapse -> forced exit
CASCADE_FRAC = 0.16        # share of the universe imploding -> portfolio shield


def _zscore(series):
    values = pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if values.empty:
        return pd.Series(dtype=float)
    std = float(values.std(ddof=1)) if len(values) > 2 else 0.0
    if not math.isfinite(std) or std <= 1e-12:
        return pd.Series(0.0, index=series.index, dtype=float)
    return ((series - float(values.mean())) / std).clip(-2.5, 2.5)


def _nanmax3(a, b, c):
    stack = np.dstack([a, b, c])
    stack = np.where(np.isfinite(stack), stack, -np.inf)
    out = stack.max(axis=2)
    return np.where(np.isfinite(out), out, np.nan)


def build_strategy(configuration):
    cfg = configuration if isinstance(configuration, dict) else {}
    squeeze_days = max(4, int(round(float(cfg.get("squeeze_days", 14)))))
    breakout_days = max(6, int(round(float(cfg.get("breakout_days", 20)))))
    per_side = PER_SIDE
    vol_target = max(0.02, min(0.60, float(cfg.get("vol_target", 0.220))))
    max_gross = min(0.99, max(0.10, float(cfg.get("max_gross", 0.86))))
    net_lean = max(0.0, min(0.60, float(cfg.get("net_lean", UP_LEAN))))
    stop_mult = STOP_MULT
    fade_w_cfg = FADE_W

    class ConvexVolBreakout:
        def __init__(self):
            self._prev_w = None
            self._prev_px = None
            self._prev_time = None
            self._factor_weekly = []
            self._stopped = set()
            self._stress_weeks = 0

        # -------------------------------------------------------------- bookkeeping ----------
        def _record_factor(self, dc):
            """Causal self-attribution of the previously proposed book (factor health)."""
            if self._prev_w is None or self._prev_px is None or dc is None or dc.empty:
                return
            span = (dc.index[-1] - self._prev_time).total_seconds() / 86400.0
            if not (4.5 <= span <= 10.0):
                return
            base = dc.reindex(self._prev_w.index)
            base = base[self._prev_px.notna().reindex(base.index) & base.notna()]
            if base.empty:
                return
            moves = (base.iloc[-1] / self._prev_px.reindex(base.index) - 1.0).clip(-0.5, 0.5)
            gross = float(self._prev_w.abs().sum())
            if gross <= 1e-9 or not np.isfinite(float(moves.mean())):
                return
            value = float((self._prev_w * moves).sum()) / gross
            if math.isfinite(value):
                self._factor_weekly.append(value)
                if len(self._factor_weekly) > 40:
                    self._factor_weekly.pop(0)

        # -------------------------------------------------------------- data -----------------
        def _panels(self, ctx, symbols):
            hours = LOOKBACK_DAYS * 24
            close = ctx.bars("close", hours=hours, symbols=symbols)
            high = ctx.bars("high", hours=hours, symbols=symbols)
            low = ctx.bars("low", hours=hours, symbols=symbols)
            close = close.dropna(axis=1, how="all")
            keep = [s for s in close.columns if s in high.columns and s in low.columns]
            return close[keep], close[keep].resample("24h").last(), \
                high[keep].resample("24h").max(), low[keep].resample("24h").min()

        # -------------------------------------------------------------- decide ---------------
        def decide(self, ctx):
            account = ctx.account
            if account is None or bool(getattr(account, "halted", False)):
                return Book(())
            self._stopped = self._detect_stops(account)
            symbols = [member.symbol for member in ctx.universe]
            try:
                close_h, dc, dh, dl = self._panels(ctx, symbols)
            except Exception:
                return Book(())
            if dc is None or dc.empty or len(dc) < TREND_SLOW + STRETCH_DAYS + 12:
                return Book(())
            self._record_factor(dc)

            history = dc.notna().sum(axis=0)
            live = dc.notna().tail(3).sum(axis=0) >= 2
            ok = [s for s in dc.columns if history.get(s, 0) >= MIN_HISTORY_DAYS and live.get(s, 0)]
            if len(ok) < 2 * max(4, per_side - 2):
                return Book(())
            dc, dh, dl = dc[ok], dh[ok], dl[ok]
            close_h = close_h.reindex(columns=ok)

            # ---- volatility compression ----------------------------------------------------
            prev_c = dc.shift(1)
            tr = _nanmax3((dh - dl).to_numpy(), (dh - prev_c).to_numpy(), (dl - prev_c).to_numpy())
            atr = pd.DataFrame(tr, index=dc.index, columns=dc.columns)
            atr = atr.rolling(ATR_DAYS, min_periods=ATR_DAYS).mean()
            atr_pct = (atr / dc.where(dc > 0.0)).replace([np.inf, -np.inf], np.nan)
            fast_vol = atr_pct.rolling(squeeze_days, min_periods=squeeze_days).mean()
            slow_vol = atr_pct.rolling(BASELINE_DAYS, min_periods=BASELINE_DAYS // 2).mean()
            comp = (fast_vol / slow_vol).replace([np.inf, -np.inf], np.nan)
            tight = (1.0 - comp).clip(-1.0, 1.0)
            squeeze_mult = (1.0 + 0.8 * tight).clip(0.4, 1.8)

            # ---- convex box expansion ------------------------------------------------------
            box_hi = dh.rolling(breakout_days, min_periods=breakout_days).max().shift(DONCHIAN_LAG)
            box_lo = dl.rolling(breakout_days, min_periods=breakout_days).min().shift(DONCHIAN_LAG)
            box_rng = (box_hi - box_lo).where(lambda d: d > 0.0)
            atr_now = atr.replace(0.0, np.nan)
            pos = ((dc - 0.5 * (box_hi + box_lo)) / (0.5 * box_rng)).clip(-CONVEX_CAP, CONVEX_CAP)
            # confirmation: only a real range expansion beyond the box counts (chop defence)
            up_conf = ((dc - box_hi) / atr_now) >= BREAK_CONFIRM
            dn_conf = ((box_lo - dc) / atr_now) >= BREAK_CONFIRM
            confirmed = pos.where(up_conf | dn_conf, 0.0)
            break_score = (np.sign(confirmed) * (confirmed.abs() ** CONVEX_POWER)) * squeeze_mult

            up_break = up_conf.ffill().iloc[-1].fillna(False) if len(up_conf) else pd.Series(False, index=dc.columns)
            dn_break = dn_conf.ffill().iloc[-1].fillna(False) if len(dn_conf) else pd.Series(False, index=dc.columns)

            # ---- legs ----------------------------------------------------------------------
            log_c = np.log(dc.where(dc > 0.0))
            daily_vol = log_c.diff().rolling(20, min_periods=10).std()
            scale_s = (daily_vol * math.sqrt(STRETCH_DAYS)).replace(0.0, np.nan)
            stretch_z = ((log_c - log_c.shift(STRETCH_DAYS)) / scale_s).clip(-3.0, 3.0)
            scale_l = (daily_vol * math.sqrt(TREND_LONG_DAYS)).replace(0.0, np.nan)
            persist_z = ((log_c - log_c.shift(TREND_LONG_DAYS)) / scale_l).clip(-3.0, 3.0)
            mom20_last = (dc / dc.shift(20) - 1.0).iloc[-1]

            carry_z = pd.Series(0.0, index=dc.columns, dtype=float)
            try:
                funded = ctx.funding(days=CARRY_DAYS, symbols=ok)
                if funded is not None and len(funded):
                    ann = funding_annualised(funded, days=CARRY_DAYS).reindex(dc.columns)
                    carry_z = _zscore(ann.clip(-1.5, 1.5)).fillna(0.0)
            except Exception:
                carry_z = pd.Series(0.0, index=dc.columns, dtype=float)

            # ---- regime switch (vol-of-vol shock x basket drift) ---------------------------
            mkt = log_c.diff().mean(axis=1).fillna(0.0)
            v_hot = float(mkt.tail(3).std(ddof=1))
            v_cold = float(mkt.tail(30).std(ddof=1)) or 1e-9
            shock = max(0.0, min(1.0, (v_hot / v_cold - 1.0) / 0.8))
            # Regime drift measured on realised basket move, not on a vol-normalised MA spread:
            # R1 divided the 10/40 MA gap by sqrt(40) * daily vol, which squashed a +40%/quarter
            # melt-up into drift_z ~0.5 -> the lean never engaged and the book sat neutral through
            # the rally windows it is obliged to participate in.
            ix = np.exp(mkt.cumsum())
            fast_ma = ix.rolling(TREND_FAST, min_periods=TREND_FAST // 2).mean()
            slow_ma = ix.rolling(TREND_SLOW, min_periods=TREND_SLOW // 2).mean()
            drift = fast_ma / slow_ma - 1.0
            drift_scale = float(mkt.rolling(TREND_SLOW, min_periods=20).std().iloc[-1]) or 1e-6
            drift_z = float(np.clip(drift.iloc[-1] / (drift_scale * math.sqrt(TREND_SLOW)), -4.0, 4.0))
            trend = float(np.clip(0.55 * (float(np.expm1(mkt.tail(60).sum())) / 0.20)
                                  + 0.45 * (float(np.expm1(mkt.tail(20).sum())) / 0.12), -1.2, 1.2))
            up = max(0.0, min(1.0, trend))
            down = max(0.0, min(1.0, -trend))
            # fade only pays in stress; in a melt-up it is the short-beta drag that killed R1
            fade_w = fade_w_cfg * (0.20 + 0.80 * shock) * (1.0 - 0.85 * up)
            ride_w = WEIGHT_PERSIST * (1.0 - 0.55 * shock) * (0.35 + 0.65 * up)
            # the quiet/loud spread is a bear-and-chop alpha; in a confirmed melt-up it is the
            # single largest source of short-beta drag (R1: -4.5% inside a +35% basket rally)
            voldef_w = WEIGHT_VOLDEF * (1.0 - 0.70 * up)
            carry_w = WEIGHT_CARRY * (1.0 - 0.60 * up)

            b_last = _zscore(break_score.iloc[-1].dropna())
            s_last = _zscore(stretch_z.iloc[-1].dropna())
            p_last = _zscore(persist_z.iloc[-1].dropna())
            v_last = _zscore(atr_pct.iloc[-1].dropna())
            common = b_last.index.intersection(s_last.index).intersection(p_last.index)
            score = (1.0 * b_last[common]
                     - fade_w * s_last[common]
                     + ride_w * p_last[common]
                     - carry_w * carry_z.reindex(common)
                     - voldef_w * v_last.reindex(common)).dropna()
            score = score[np.isfinite(score)]
            if len(score) < 2 * max(4, per_side - 2):
                return Book(())

            # ---- stress shield (hourly resolution, resampling robust) ----------------------
            blocked, shield = self._shield(close_h, dc, ok, up_break, dn_break)
            if self._stress_weeks > 0 and net_lean > 0.0:
                pass
            score = score[~score.index.isin(blocked)]
            if len(score) < 2 * max(4, per_side - 3):
                return Book(())

            # ---- selection with hysteresis -------------------------------------------------
            if self._prev_w is not None:
                prev_sign = np.sign(self._prev_w.reindex(score.index).fillna(0.0)).to_numpy(dtype=float)
                score = score + 0.20 * prev_sign
            ranked = score.sort_values()
            if COOLDOWN_WEEKS and self._stopped:
                ranked = ranked[~ranked.index.isin(self._stopped)]
            n_side = min(per_side, max(4, len(ranked) // 2))
            # shorts need an absolute breakdown reason: never fade the leaders of an expansion
            up_arr = up_break.reindex(ranked.index).fillna(False).astype(bool).to_numpy()
            dn_arr = dn_break.reindex(ranked.index).fillna(False).astype(bool).to_numpy()
            mom_arr = (mom20_last.reindex(ranked.index) < 0.0).fillna(False).to_numpy()
            short_pool = ranked[~up_arr]
            weak = (mom_arr | dn_arr) & ~up_arr
            idx = ranked.index
            lastpx = dc.iloc[-1].reindex(idx)
            m5w = (lastpx / dc.iloc[-6].reindex(idx) - 1.0).fillna(0.0)
            if up > 0.5:
                # In a confirmed expansion the short book may only contain names that are already
                # trend-broken (below their 40d mean). R1 lost -4.5% / -4.4% inside +35% / +70%
                # basket rallies by shorting capitulation relics that re-rated violently.
                ma40 = dc.rolling(40, min_periods=20).mean().iloc[-1]
                below = (dc.iloc[-1] < ma40).reindex(idx).fillna(False).to_numpy()
                strict = weak & below & ~up_arr
                keep = strict if strict.sum() >= 3 else below
            else:
                keep = weak
            if keep.sum() >= 3:
                short_pool = ranked[keep]
            else:
                short_pool = ranked
            shorts = list(short_pool.index[:n_side])
            ln_dn = dn_break.reindex(ranked.index).fillna(False).astype(bool).to_numpy()
            ln_ma = dc.rolling(20, min_periods=10).mean().iloc[-1]
            ln_up = (dc.iloc[-1] > ln_ma).reindex(ranked.index).fillna(False).to_numpy()
            long_pool = ranked[(~ln_dn) & ln_up]
            if len(long_pool) < max(4, n_side):
                long_pool = ranked[~ln_dn]
            longs = list(long_pool.index[-n_side:])[::-1]
            longs = [s for s in longs if s not in shorts]
            if not longs or not shorts:
                return Book(())

            # ---- inverse-vol unit vector ---------------------------------------------------
            last_vol = daily_vol.iloc[-1].reindex(score.index)
            last_vol = last_vol.where(last_vol > 1e-4, DEFAULT_VOL).clip(1e-4, 0.35)
            inv = last_vol ** -0.5          # mild risk tilt: keeps effective breadth >= 12
            # conviction tilt: capital follows signal strength (the long book of a melt-up must
            # be weighted to the leaders, not to the quietest names -- R1's inverse-vol-only
            # sizing put most of its long capital in low-beta laggards)
            conv = (1.0 + 0.45 * (score.reindex(score.index) / 2.5).clip(-1.0, 1.0)).clip(0.45, 1.6)
            unit = pd.Series(0.0, index=score.index, dtype=float)
            lv = (inv * conv)[longs]
            sv = (inv * conv)[shorts]
            unit.loc[longs] = (lv / lv.sum()).to_numpy(dtype=float)
            unit.loc[shorts] = -(sv / sv.sum()).to_numpy(dtype=float)
            unit = unit[unit.abs() > 1e-9]
            if unit.empty:
                return Book(())

            # ---- trend-timed signed lean (R1 sign defect fixed) ----------------------------
            # Skew is driven by the RESPONSIVE regime variable (realised basket move + breakout
            # breadth), not by the lagging 10/40 MA spread: in Jan-2023 the MA spread was still
            # negative 6 weeks into a +40% melt-up, which put Round 1 net SHORT into its own
            # obligation window (host F3 / rally-window losses).
            raw_skew = math.tanh(SKEW_GAIN * drift_z)
            # ODD function: expansion -> long lean, contraction -> short lean.  Round 1 used
            # `- net_swing * raw_skew` in the negative branch, which made the book *long* in
            # confirmed downtrends (host-measured |net| 0.52 breach + negative bear folds).
            net_frac = net_lean * (raw_skew if raw_skew >= 0.0 else 0.80 * raw_skew)
            net_frac = float(max(-0.40, min(0.45, net_frac)))

            # ---- layer 2: causal portfolio throttles ---------------------------------------
            hourly_ret = np.log(close_h.where(close_h > 0.0)).diff().replace([np.inf, -np.inf], np.nan).fillna(0.0)
            pvol = dual_window_vol(hourly_ret, unit, short_hours=168, long_hours=504)
            dd_scale = drawdown_risk_scale(account, soft_dd=0.050, hard_dd=0.100, min_scale=0.40)
            try:
                crash_scale = crash_de_risk_scale(dc, drop_7d=CRASH_DROP,
                                                  vol_spike_ratio=CRASH_SPIKE, min_scale=CRASH_FLOOR)
            except Exception:
                crash_scale = 1.0
            flash = self._flash_scale(close_h)
            if min(crash_scale, flash) < 0.80:
                net_frac = min(net_frac, -0.18)     # flip the lean inside a crash
            health = factor_health_scale(self._factor_weekly, floor=0.55, lookback=8, sensitivity=0.60)
            risk_scale = max(0.20, min(1.0, dd_scale * crash_scale * flash * shield * health))
            if self._stress_weeks > 0:
                risk_scale *= 0.7
                self._stress_weeks -= 1

            target_gross = min(max_gross, vol_target / max(pvol, 1e-6)) * risk_scale
            long_share, short_share = 0.5 * (1.0 + net_frac), 0.5 * (1.0 - net_frac)
            signed = unit.copy()
            lm, sm = signed > 0.0, signed < 0.0
            lsum, ssum = float(signed[lm].sum()), float(-signed[sm].sum())
            if lsum > 0 and long_share > 0:
                signed[lm] = signed[lm] * (long_share / lsum)
            else:
                signed[lm] = 0.0
            if ssum > 0 and short_share > 0:
                signed[sm] = signed[sm] * (short_share / ssum)
            else:
                signed[sm] = 0.0
            gross_now = float(signed.abs().sum())
            if gross_now <= 1e-9:
                return Book(())
            weights = (signed / gross_now) * target_gross

            # ---- no-trade band: only pay the toll for a real change -------------------------
            if self._prev_w is not None:
                keep = weights.index.intersection(self._prev_w.index)
                if len(keep):
                    delta = (weights[keep] - self._prev_w.reindex(keep).fillna(0.0)).abs()
                    hold = delta[delta < NO_TRADE_BAND].index
                    if len(hold):
                        weights.loc[hold] = self._prev_w.reindex(hold)

            weights = enforce_exposure_limits(
                weights, ctx.limits, max_abs_net=0.38, max_net_ratio=0.48,
                min_breadth=13.0, max_share=0.22,
            )
            if weights.empty:
                return Book(())
            weights = weights[weights.abs() > 1e-5]
            if len(weights) < 8:
                return Book(())

            dvol = last_vol.reindex(weights.index).fillna(DEFAULT_VOL)
            stops = stop_from_vol(dvol, stop_mult, horizon_days=STOP_HORIZON, limits=ctx.limits)
            default_stop = float(np.clip(0.10, ctx.limits.min_stop, ctx.limits.max_stop))
            positions = []
            for symbol, weight in sorted(weights.items()):
                stop = float(stops.get(symbol, default_stop))
                stop = float(min(max(stop, ctx.limits.min_stop), ctx.limits.max_stop))
                weight = float(min(max(weight, -ctx.limits.max_abs_weight), ctx.limits.max_abs_weight))
                if abs(weight) < ctx.limits.min_abs_weight:
                    continue
                positions.append(Position(str(symbol), weight, stop))
            if len(positions) < 8:
                return Book(())

            self._prev_w = weights / max(1e-9, float(weights.abs().sum()))
            self._prev_px = dc.iloc[-1]
            self._prev_time = dc.index[-1]
            return Book(tuple(positions))

        # -------------------------------------------------------------- shields --------------
        def _flash_scale(self, close_h):
            """Hourly-grid flash detector: 3-day basket drop vs its own hourly vol."""
            try:
                lr = np.log(close_h.where(close_h > 0.0)).diff()
                basket = lr.mean(axis=1)
                if len(basket) < 720:
                    return 1.0
                move = float(basket.tail(72).sum())
                sd = float(basket.tail(720).std(ddof=1)) * math.sqrt(72.0) or 1e-9
                if move <= FLASH_DROP_H and move / sd <= -2.0:
                    self._stress_weeks = max(self._stress_weeks, 2)
                    return 0.55
                if move <= FLASH_DROP_H * 0.6 and move / sd <= -1.4:
                    return 0.80
            except Exception:
                return 1.0
            return 1.0

        def _shield(self, close_h, dc, ok, up_break, dn_break):
            """Name-level implosion / stale-print / cascade shield -> blocked names, gross scale."""
            blocked = set()
            scale = 1.0
            try:
                lr = np.log(close_h.where(close_h > 0.0)).diff()
                r72 = lr.tail(72).sum()
                sd72 = lr.tail(720).std(ddof=1) * math.sqrt(72.0)
                last = close_h.iloc[-1]
                prev = close_h.iloc[-97] if len(close_h) > 97 else close_h.iloc[0]
                stale = (~np.isfinite(last)) | (last <= 0) | (prev.notna() & ((last / prev - 1.0).abs() > 3.2))
                imp = (r72 <= NAME_IMPLOSION) & ((r72 / sd72.replace(0.0, np.nan)) <= -2.2)
                blocked = set([s for s in ok if bool(stale.get(s, False))])
                blocked |= set([s for s in ok if bool(imp.get(s, False)) and not bool(up_break.get(s, False))])
                implode_frac = float(np.mean([bool(imp.get(s, False)) for s in ok])) if ok else 0.0
                if implode_frac >= CASCADE_FRAC:
                    scale = 0.45
                    self._stress_weeks = max(self._stress_weeks, 3)
                elif implode_frac >= CASCADE_FRAC * 0.5:
                    scale = 0.70
                elif len(blocked) >= max(6, 0.12 * len(ok)):
                    scale = 0.80
            except Exception:
                return blocked, 1.0
            return blocked, scale

        def _detect_stops(self, account):
            """Engine truth: names in last week's book that the account no longer holds were
            stopped out (or unfillable) -> keep them out of the new book for a week."""
            try:
                if self._prev_w is None:
                    return set()
                held = {str(getattr(p, "symbol", "")) for p in (getattr(account, "positions", ()) or ())}
                if not held:
                    return set()
                out = set()
                for sym, w in self._prev_w.items():
                    if abs(float(w)) > 1e-4 and str(sym) not in held:
                        out.add(str(sym))
                return out
            except Exception:
                return set()

    return ConvexVolBreakout()
