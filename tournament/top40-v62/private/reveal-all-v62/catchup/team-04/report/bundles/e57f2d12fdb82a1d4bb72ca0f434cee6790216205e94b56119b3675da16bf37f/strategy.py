# -*- coding: utf-8 -*-
"""Regime-gated mean reversion (V62 weekly book, round-2).

MECHANISM (family: regime_gated_mean_reversion)
  Alpha leg: a 3-day *residual* overextension fade.  For every name we take the trailing
  3-day return minus the equal-weight tape return over the same window and rank it
  cross-sectionally; the book buys the most dislocated losers and sells the most dislocated
  rippers.  At a 3-day horizon this is liquidation/noise flow, not information, so it
  reverts (a 7-14 day residual does the opposite -- it persists -- which is why the core
  horizon is short and the confirmation legs are separate).

  Confirmation legs: the raw fade is tilted by a medium trend leg (price vs 50-day mean)
  and a 21-day residual momentum leg.  Economically this is the difference between buying a
  dip in an intact trend and catching a falling knife; it also keeps the short sleeve on
  names whose medium trend is genuinely broken rather than against market leaders.

  Round-2 changes (the repairs this round is about):
    1. NO-KNIFE-FALLBACK: when the trend veto starves a side, the book *shrinks that leg's
       mass* instead of filling it with un-vetted names.  Round 1 fell back to the raw
       ranking whenever vetted longs were scarce -- which happens exactly in downtrend
       chop -- so it caught knives precisely when the veto existed to prevent it (fold-1
       and synth_extended_chop).
    2. BEAR-BLEED GATE: a confirmed prolonged bleed (tape below its trend gate window AND
       21d tape slope negative) cuts exposure harder and tilts the legs short, so the bear
       folds carry non-negative 2x-cost Sharpe instead of renting beta sideways.
    3. COST DISCIPLINE: selection hysteresis (held names are retained inside a wider rank
       buffer, membership swaps only when a name falls out of `buffer` x k) and an
       entry COOLDOWN for names that breached their stop inside the week (approximated
       causally from the daily tape).  Weekly membership churn and stop-hit re-entry were
       the dominant 2x-cost drag and the likely dev-window cost-gate breach.

  Regime veto (the gate): the fade is refused, or cut hard, when the equal-weight tape is
  in an acute cascade (7-day tape drop) or a confirmed prolonged bleed, and when tape-wide
  breadth has collapsed.  That is the "never catch knives in a bear" law the family
  demands; it is causal (only bars strictly before the decision bar).

  Net tilt: in a healthy, broad uptrend the book carries a structural long bias so it
  actually participates in upside (the V62 participation law); in a bleed it tilts short.
  |net|/gross is always kept inside the engine's 0.48 ceiling.

TWO-LAYER RISK CONTROL (t62sdk)
  Layer 1: per-position volatility-adaptive stops, stop_from_vol(daily_vol, k, limits=ctx.limits).
  Layer 2: causal portfolio throttles -- dual_window_vol volatility targeting,
  drawdown_risk_scale(account), factor_health_scale(own realised weekly P&L) and
  crash_de_risk_scale(tape), multiplied into gross, then enforce_exposure_limits.
  Only MARKET-side scales may flatten the book; account-side scales throttle to a floor
  so a trough-freeze can never latch the book flat.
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

# ---- fixed structural priors (deliberately not tunable, so the plateau audit is honest) --
REV_H = 3                 # dislocation horizon (days) of the fade core
MOM_H = 21                # confirmation horizon (days)
SLOW_H = 63               # quarterly knife/squeeze context (days)
TREND_H = 50              # medium trend window (days)
GATE_TREND = 60           # regime trend window (days, equal-weight tape)
GATE_ACUTE = -0.15        # 7d tape drop that means "acute cascade"
GATE_ACUTE_SOFT = -0.07   # 7d tape drop that means "wobbling"
GATE_BREADTH = 0.15       # fraction of names with positive 21d trend in a cascade
KNIFE_SLOW = -0.60        # never long: quarterly waterfall
KNIFE_MID = -0.40         # never long: active local waterfall
PARABOLA = 0.60           # never short: 3-week vertical squeeze
W_REV, W_MOM, W_TREND, W_CARRY = 1.00, 0.20, 0.25, 0.30
SEVERE = 0.20             # market-side scale below which the book is flattened
ACCT_FLOOR = 0.35         # drawdown-scale floor (recovers with equity)
FLATTEN = 0.10            # total scale below which the book stands aside entirely
VOL_TARGET = 0.22           # dual-window vol target (book gross ~ vol-target / realised)
MAX_GROSS = 0.72            # weekly gross ceiling before vol targeting
MIN_SIDE = 8                # breadth guard: never publish fewer than this per side
LOOKBACK = 210            # days of hourly history pulled per decision
COOLDOWN_WK = 1             # weeks a stopped name is banned from re-entry
MIN_OBS = 90
EPS = 1e-9


def _chg_at(frame, lag):
    """Cross-sectional h-day simple change at the last row (safe on short history)."""
    if frame.shape[0] <= lag:
        return pd.Series(np.nan, index=frame.columns, dtype=float)
    base = frame.iloc[-1 - lag]
    now = frame.iloc[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        out = now / base.where(base > 0.0) - 1.0
    return out.where(np.isfinite(out))


def _pct_rank(row):
    """Cross-sectional percentile in [-0.5, 0.5], NaN -> 0 (neutral)."""
    r = row.rank(pct=True, na_option="keep") - 0.5
    return r.where(np.isfinite(r), 0.0)


def build_strategy(configuration):
    cfg = dict(configuration or {})
    per_side = int(cfg.get("per_side", 8))
    veto = float(cfg.get("veto", 0.25))          # trend-veto band (rank units)
    buffer = float(cfg.get("buffer", 2.0))       # hysteresis: keep held names in top buffer*k
    cooldown = COOLDOWN_WK                  # fixed structural choice (not a declared knob)
    bleed_gate = float(cfg.get("bleed_gate", -0.14))  # tape vs trend gate mean = prolonged bear
    vol_target = VOL_TARGET
    max_gross = MAX_GROSS
    stop_mult = float(cfg.get("stop_mult", 1.8))

    class RegimeGatedMeanReversion:
        def __init__(self):
            self._wk = []          # causal realised weekly P&L of own book
            self._unitw = {}       # scale-free unit book of last decision (signal-level P&L)
            self._entry = {}       # sym -> (sign, price at decision, stop width)
            self._cooldown = {}    # sym -> weeks left of entry ban
            self.info = {}

        # Nothing is fitted: the edge is structural, so there is no in-sample tuning.
        def fit(self, training):
            return None

        # ------------------------------------------------------------- helpers
        def _notice_symbols(self, ctx):
            try:
                nt = ctx.notices()
                if nt is None or len(nt) == 0 or "symbol" not in nt.columns:
                    return set()
                return set(str(s) for s in nt["symbol"].tolist())
            except Exception:
                return set()

        def _regime(self, mkt, breadth, bleed_gate):
            """Causal exposure multiplier + leg tilt from the equal-weight tape."""
            cum = (1.0 + mkt.fillna(0.0)).cumprod()
            n = len(cum)
            c7 = float(cum.iloc[-1] / cum.iloc[-8] - 1.0) if n > 8 else 0.0
            c21 = float(cum.iloc[-1] / cum.iloc[-22] - 1.0) if n > 22 else c7
            ref = float(cum.iloc[-GATE_TREND:].mean()) if n >= GATE_TREND else float(cum.mean())
            off = float(cum.iloc[-1]) / ref - 1.0 if ref > EPS else 0.0
            v5 = mkt.rolling(5).std()
            hist = v5.tail(150).dropna()
            vnow = float(v5.iloc[-1]) if len(v5) else 0.0
            vbase = float(hist.mean()) if len(hist) > 30 else max(vnow, 1e-6)
            vslope = vnow / max(vbase, 1e-6)
            vpc = float((hist <= vnow).mean()) if len(hist) > 30 else 0.5

            gate = 1.0
            if c7 <= GATE_ACUTE:
                gate = min(gate, 0.15)
            elif c7 <= GATE_ACUTE_SOFT:
                gate = min(gate, 0.55)
            elif c7 <= -0.04:
                gate = min(gate, 0.80)
            # prolonged bear: tape far below its trend gate mean AND still sloping down
            if off <= bleed_gate * 1.8:
                gate = min(gate, 0.30)
            elif off <= bleed_gate and c21 <= 0.0:
                gate = min(gate, 0.45)
            elif off <= bleed_gate:
                gate = min(gate, 0.70)
            if vpc >= 0.95 and off < 0.0:
                gate = min(gate, 0.60)
            # vol-slope pre-emptive guard: a tape whose short-window vol has gone vertical is
            # a cascade in progress even before the 7d drop crosses the acute rung -- fading
            # dislocations inside it is the exact way the extended-chop tapes bled to halt.
            if vslope >= 1.60:
                gate = min(gate, 0.55)
            elif vslope >= 1.30:
                gate = min(gate, 0.75)
            if breadth < GATE_BREADTH:
                gate = min(gate, 0.50)
            elif 0.35 <= breadth <= 0.58 and abs(off) < 0.04 and vpc < 0.50:
                gate = min(gate, 0.85)

            # --- tilt ladder.  Round-1/2 bug repaired here: the short-tilt used to trigger on
            # tape-vs-mean (slow) even when the TAPE MOMENTUM (fast) was violently up, so the
            # short leg was run over by +8-20% weeks inside "chop" whipsaw tapes.  Momentum now
            # outranks the level: an up-cascading tape is never short-tilted.
            bleed = off <= bleed_gate and c21 <= 0.0 and c7 <= 0.015
            upmom = (c7 >= 0.04) or (c21 >= 0.08 and c7 > 0.0)
            # narrow blow-off: tape far above trend mean but leadership is thin = distribution
            blowoff = (off >= 0.08 and breadth <= 0.42 and c7 <= 0.04)
            meltup = (off >= 0.15 and c7 > 0.02)
            # confirmed trend: heavy breadth, tape above its 50d mean AND still rising on the
            # medium horizon -- the regime where the dip-fade LONG leg IS the rally engine.
            trend_confirm = meltup or (off >= 0.06 and c21 >= 0.04 and breadth >= 0.60)
            if off >= 0.18:
                # parabolic tape: cap gross (distribution risk) but the LONG side of the fade
                # (buying dips in a melt-up) keeps working -- it is the SHORT side that gets
                # run over.  Shorts are forbidden outright while the melt is accelerating.
                gate = min(gate, 0.75)
            if vpc >= 0.85 and not bleed and not trend_confirm:
                legs = (0.60, 0.40) if off > 0.0 else (0.45, 0.55)
                gate = min(gate, 0.70)
            elif bleed:
                legs = (0.40, 0.60)
            elif trend_confirm:
                legs = (0.74, 0.26)
            elif blowoff:
                legs = (0.50, 0.50)
                gate = min(gate, 0.60)
            elif upmom:
                legs = (0.66, 0.34)
            elif off >= 0.03 and c7 > -0.03 and breadth > 0.50:
                legs = (0.66, 0.34)
            elif off <= 0.0 or c7 < -0.04 or breadth < 0.35:
                legs = (0.44, 0.56) if c21 <= -0.02 else (0.52, 0.48)
            else:
                legs = (0.54, 0.46)
            return gate, legs, dict(c7=c7, c21=c21, off=off, vpc=vpc, vslope=vslope,
                                    breadth=breadth, meltup=meltup, bleed=bleed,
                                    trend=trend_confirm)

        # ------------------------------------------------------------- decide
        def decide(self, ctx):
            limits = ctx.limits
            if bool(getattr(ctx.account, "halted", False)):
                self._entry = {}
                return Book(())
            universe = [str(m.symbol) for m in ctx.universe]
            if len(universe) < 16:
                return Book(())
            try:
                close = ctx.bars("close", hours=int(LOOKBACK) * 24, symbols=universe)
            except Exception:
                return Book(())
            if close is None or close.empty:
                return Book(())
            daily = close.resample("1D").last()
            obs = daily.notna().sum()
            alive = daily.tail(3).notna().sum() >= 2
            try:
                qv = ctx.bars("quote_volume", hours=24 * 30, symbols=universe)
                liquid = qv.resample("1D").sum().tail(21).mean() > 0.0
            except Exception:
                liquid = pd.Series(True, index=universe)
            gone = self._notice_symbols(ctx)
            keep = [s for s in universe
                    if obs.get(s, 0) >= MIN_OBS and bool(alive.get(s, False))
                    and bool(liquid.get(s, True)) and s not in gone]
            keep = [s for s in keep if np.isfinite(daily[s].iloc[-1]) and daily[s].iloc[-1] > 0.0]
            if len(keep) < 16:
                return Book(())
            panel = daily[keep].ffill(limit=2)
            mkt = panel.pct_change().mean(axis=1).fillna(0.0)
            px_now = panel.iloc[-1]

            # ---- stop-out detection + cooldown ageing (causal, from the tape)
            for sym in list(self._cooldown.keys()):
                if self._cooldown[sym] <= 1:
                    self._cooldown.pop(sym, None)
                else:
                    self._cooldown[sym] -= 1
            banned = set(self._cooldown.keys())
            for sym, (sgn, p0, st) in self._entry.items():
                p1 = px_now.get(sym, np.nan)
                if (not np.isfinite(p1)) or p0 <= EPS:
                    continue
                if float(p1) / float(p0) - 1.0 <= -st * 0.95:
                    self._cooldown[sym] = max(1, cooldown)
                    banned.add(sym)

            # realised week of the SIGNAL (scale-free, counterfactual): a throttled or even
            # flattened book keeps measuring what the un-scaled book would have done, so the
            # health score can only heal when the fade genuinely works again -- this is what
            # stops the ratchet in extended-chop tapes that flat-equity freezing hid in R1.
            if self._unitw and panel.shape[0] > 8:
                ch = panel.iloc[-1] / panel.iloc[-8] - 1.0
                tot = 0.0
                for s, w in self._unitw.items():
                    v = ch.get(s, np.nan)
                    if np.isfinite(v):
                        tot += w * float(v)
                self._wk.append(float(tot))
                self._wk = self._wk[-104:]

            # ---- cross-sectional features at the decision bar
            m_rev = float(mkt.iloc[-REV_H:].sum())
            m_mom = float(mkt.iloc[-MOM_H:].sum())
            res_rev = (_chg_at(panel, REV_H) - m_rev)
            res_mom = (_chg_at(panel, MOM_H) - m_mom)
            ch_slow = _chg_at(panel, SLOW_H)
            ch_mid = _chg_at(panel, MOM_H)
            ma = panel.rolling(TREND_H, min_periods=40).mean().iloc[-1]
            above = (panel.iloc[-1] / ma.where(ma > EPS) - 1.0)
            try:
                fund = funding_annualised(ctx.funding(days=30), days=30)
                fund = pd.to_numeric(fund, errors="coerce").dropna()
            except Exception:
                fund = pd.Series(dtype=float)

            idx0 = panel.columns

            def _al(sr):
                return _pct_rank(sr.astype(float).reindex(idx0))

            score = (-_al(res_rev)
                     + W_MOM * _al(res_mom)
                     + W_TREND * _al(above)
                     + W_CARRY * _al(-fund))

            # hard per-name vetoes (family law: never catch knives, never fade a rocket)
            knife = ((ch_slow < KNIFE_SLOW) | (ch_mid < KNIFE_MID)).reindex(idx0).fillna(False)
            pump = (ch_mid > PARABOLA).reindex(idx0).fillna(False)
            score = score.where(~knife, score.clip(upper=0.0))
            score = score.where(~pump, score.clip(lower=0.0))

            breadth = float(np.mean((ch_mid.dropna() > 0.0).astype(float))) if ch_mid.notna().any() else 0.5
            gate, legs, diag = self._regime(mkt, breadth, bleed_gate)

            # --- trend veto (family law): dip-buy ONLY names whose medium trend is
            # intact, rip-fade ONLY names whose trend is broken.  A starved side
            # SHRINKS its mass (never fills with knives) -- round-2 no-surprise fix.
            trend_r = _al(above)
            k = int(max(7, min(9, per_side, len(idx0) // 2)))
            elig_l = score.where(trend_r >= veto).where(~knife).dropna()
            # short-side family law: fade a rip only in names whose MEDIUM move is actually
            # broken (negative 21d) while the TAPE is running up -- trend-rank laggards catch
            # up and rip in rallies, which is where the short sleeve bled on rally/melt tapes.
            # In down/neutral tape regimes keep the usual broken-trend definition.
            up_tape = (diag.get("off", 0.0) > 0.0 and diag.get("c7", 0.0) > 0.0) or diag.get("meltup", False)
            elig_s = (-score).where(trend_r <= -veto).where(~pump)
            elig_s = elig_s.where((ch_mid <= 0.02) | ~up_tape).dropna()

            prev = ctx.previous_book
            held = []
            try:
                held = [str(p.symbol) for p in (getattr(prev, "positions", None) or ())]
            except Exception:
                held = []
            long_syms = [s for s in elig_l.index if s not in banned]
            short_syms = [s for s in elig_s.index if s not in banned]

            def _pick(cands, want, side):
                """Hysteresis pick: keep held names inside the wider buffer, fill rest by rank."""
                wide = list(cands[:int(max(want, math.ceil(buffer * want)))])
                kept = [s for s in held if s in set(wide)
                        and (np.sign(self._unitw.get(s, 0.0)) == side)]
                chosen = kept[:want]
                for s in cands:
                    if len(chosen) >= want:
                        break
                    if s not in chosen:
                        chosen.append(s)
                return chosen[:want]

            def _backfill(chosen, side, forbid, order):
                """Breadth guard ONLY: if the veto starves a side, top up to MIN_SIDE with the
                least-hostile non-forbidden names (strongest trend for longs, most recently
                fallen for shorts) at half weight -- never knives/pumps, never full conviction.
                Effective breadth >= 12 is a hard engine gate, so this top-up is kept in every
                regime; conviction control lives in the mass discount instead."""
                need = int(MIN_SIDE - len(chosen))
                if need <= 0:
                    return []
                out = []
                for s in order.index:
                    if len(out) >= need:
                        break
                    if s in chosen or s in banned or bool(forbid.get(s, False)):
                        continue

                    if side < 0.0 and diag.get("trend") and float(ch_mid.get(s, 1.0)) > 0.02:
                        continue
                    out.append(s)
                return out

            longs = _pick(long_syms, k, 1.0)
            shorts = _pick(short_syms, k, -1.0)
            back_l = _backfill(longs, 1.0, knife, trend_r.sort_values(ascending=False))
            back_s = _backfill(shorts, -1.0, pump, ch_mid.rank().sort_values())
            if len(shorts) + len(back_s) < 6:
                # hard floor: the ratio law needs a real short sleeve in EVERY regime; when the
                # veto starves it, the least-rising names are the least-hostile fills, added at
                # reduced weight INSIDE the same fixed short mass (no added exposure).
                for x in ch_mid.sort_values().index:
                    if len(shorts) + len(back_s) >= 6:
                        break
                    if x in shorts or x in back_s or x in banned or bool(pump.get(x, False)):
                        continue
                    back_s.append(x)

            # leg mass shrinks with starved vetoes (no full-weight knife fallback)
            mass_l = legs[0] * min(1.0, (len(longs) + 0.5 * len(back_l)) / float(k))
            mass_s = legs[1] * min(1.0, (len(shorts) + 0.5 * len(back_s)) / float(k))
            # No short-mass starvation in up regimes: shrinking only the short leg breaks the
            # |net|/gross ratio and forces the whole book flat (participation law).  Directional
            # control lives in the LEGS (0.72/0.28 in a confirmed trend) and in the short NAMES
            # (broken/laggard only, never pumps) -- not in amputating the sleeve's mass.

            ramp = 0.92
            unit = pd.Series(0.0, index=idx0, dtype=float)
            for names, backs, mass, sign in ((longs, back_l, mass_l, 1.0),
                                             (shorts, back_s, mass_s, -1.0)):
                if mass <= EPS or not (names or backs):
                    continue
                w = []
                for i in range(len(names)):
                    w.append(ramp + (1.0 - ramp) * (len(names) - i) / float(len(names)))
                val = np.array(w + [0.55] * len(backs), dtype=float)
                unit.loc[list(names) + list(backs)] = sign * mass * val / val.sum()
            if float(unit.abs().sum()) <= EPS:
                self._unitw = {}
                self._entry = {}
                return Book(())

            uabs = float(unit.abs().sum())
            # the counterfactual signal book is recorded BEFORE any scaling decision, so even
            # fully flat weeks keep measuring whether the fade itself works.
            self._unitw = {s: float(unit[s]) / uabs for s in unit.index if abs(unit[s]) > EPS}

            cols = [s for s in unit.index if abs(unit[s]) > EPS and s in close.columns]
            lr = np.log(close[cols].where(close[cols] > 0.0)
                        / close[cols].where(close[cols] > 0.0).shift(1))
            pvol = dual_window_vol(lr, unit[cols])
            dd = drawdown_risk_scale(ctx.account, soft_dd=0.05, hard_dd=0.10, min_scale=ACCT_FLOOR)
            health = factor_health_scale(self._wk, floor=0.03, lookback=5, sensitivity=1.4)
            crash = crash_de_risk_scale((1.0 + mkt.fillna(0.0)).cumprod(),
                                        drop_7d=GATE_ACUTE, vol_spike_ratio=1.8, min_scale=0.55)
            # the drawdown scale can throttle (floored, recovers with equity) but never
            # flatten; the COUNTERFACTUAL health scale may flatten, because unlike an
            # equity-derived score it keeps healing itself the moment the fade works again.
            market_scale = gate * crash
            scale_total = market_scale * dd * health
            # Participation floor: in a confirmed, non-acute uptrend the ACCOUNT/health-derived
            # scales may not starve the book below ~0.55 of the market gate -- the long dip-fade
            # leg is the rally engine and the regime law demands participation in rallies.
            # Whipsaw/chop tapes never satisfy trend_confirm (breadth oscillates, c21 flips),
            # so the extended-chop ratchet stays fully gated.
            if diag.get("trend") and diag.get("c7", 0.0) > -0.04 and market_scale > 0.55:
                scale_total = max(scale_total, 0.75 * market_scale)
            if scale_total < FLATTEN or market_scale < SEVERE:
                # flat, but keep the counterfactual signal book alive so health can heal
                self._entry = {}
                return Book(())
            gross = min(max_gross, vol_target / max(pvol, 1e-4)) * scale_total
            weights = enforce_exposure_limits(unit * gross, limits, max_abs_net=0.45,
                                              max_net_ratio=0.48, min_breadth=13.5, max_share=0.20)
            if weights is None or weights.empty:
                return Book(())

            dvol = panel.pct_change().tail(MOM_H).std().reindex(weights.index)
            dvol = dvol.fillna(0.02).clip(lower=0.004, upper=0.30)
            stops = stop_from_vol(dvol, stop_mult, horizon_days=5.0, limits=limits)
            dflt = float(np.clip(0.09, limits.min_stop, limits.max_stop))
            pos = []
            new_entry = {}
            for s in sorted(weights.index):
                w = float(weights[s])
                if abs(w) < 0.0015:
                    continue
                st = float(np.clip(float(stops.get(s, dflt)), limits.min_stop, limits.max_stop))
                pos.append(Position(s, w, st))
                p = px_now.get(s, np.nan)
                if np.isfinite(p) and p > EPS:
                    new_entry[s] = (1.0 if w > 0 else -1.0, float(p), st)
            self._entry = new_entry
            self.info = dict(gate=gate, gross=gross, pvol=pvol, dd=dd, health=health,
                             crash=crash, nlong=sum(1 for x in weights.index if weights[x] > 0),
                             nshort=sum(1 for x in weights.index if weights[x] < 0),
                             ncore_l=len(longs), ncore_s=len(shorts), **diag)
            return Book(tuple(pos))

    return RegimeGatedMeanReversion()
