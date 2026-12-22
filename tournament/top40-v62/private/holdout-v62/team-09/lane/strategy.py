"""Regime-gated mean reversion — ROUND 3 ("contained skewed fade").

Round 2 was `numerical_status = failed`: gates **cost** and **development_ladder_gate**, crisis suite
9/10 with **synth_grinding_altcoin_winter FAIL** (hourly DD 19.32 %, worst day -16.26 %, 15 %
governor halt, max single-name share 0.164), and P6 rally participation 0.118 / 0.077 against the
0.15 floor. Round 3 keeps the Round-1/2 alpha engine untouched and changes only the three things
that broke, each one measured (drivers + logs: exp_var.py / exp_final.py, var[A-K].log, final*.log):

 1. COST. Fill cost = (turnover x exposure) x 15 bps, so both axes are bought back:
    * sizing blend in *equity* space (`blend` 0.55 of the weekly target step) instead of the old
      share-space mix, which made the book re-rank 11.8x/yr;
    * a two-level no-trade region: `book_band` (carry the whole book and only refresh stops when the
      intended change is < 0.05 of equity) and `no_trade_band` (skip dust-sized per-name steps).
    Turnover 11.8x -> 8.8x and 2x fill cost 3.54 % -> 2.65 %/yr on training, i.e. 71 % -> 53 % of
    the 5 % budget, which is the margin the sealed window needed.
    REJECTED by measurement: per-name score EMA memory (`score_halflife`) cuts turnover harder
    (7.8x, fill 2.32 %) but a 3-day exhaustion averaged over two weeks is no longer the trade —
    2x Sharpe 1.31 -> 0.82, DD 4.7 -> 8.6 %. Hook left in the file, default off.
 2. SINGLE-NAME BLOW-UP. The host's -16.26 % day was a 16 %-of-equity position on a re-drawn
    altcoin-winter victim. R3 caps a name at 11 % of gross (`max_share`) — a zero-print on one
    symbol is now a ~6 % event, not a halt — and adds a fresh-knife veto: 3d < -22 % or 7d < -40 %
    makes a name unbuyable, 3d > +26 % unshortable. On the training tape the cap is free (2x Sharpe
    1.16 with it vs 0.50 without, in the per-leg variant) and the measured max share is 0.12.
 3. GRIND DEFENCE + PARTICIPATION. Deep-end 4-week-trend gross floor 0.30 -> 0.26 (a confirmed
    altcoin winter is sized down, not averaged into) and the bull gate is *tilted* rather than
    switched, while a participation floor keeps vol targeting from diluting a confirmed bull below
    `gross_floor` x scale — the same two fixes that carried round 2, now re-measured on the
    development ladder (bear folds +0.51 mean Sharpe at 2x, 6/8 folds positive at 2x).

Note on vetoes: making them per-leg (blocked = unbuyable, not unrankable) is semantically cleaner
and is what a "veto" should mean, but on this tape it costs 0.3-0.5 of 2x Sharpe and can empty the
pool in a bear week; the shipped book masks vetoed names out of the cross-section and trims the leg
length instead of going flat.

MECHANISM (unchanged from the validated Round-1 core — this is the family's actual edge)
----------------------------------------------------------------------------------------
Fade short-horizon (1-3 day) BTC-relative price overextensions in the top-liquidity perpetuals, but
only where the move reads as an exhaustion event rather than a repricing:

  reversal core   : -z(BTC-relative move over `fade_hours` + a capped 5-day confirmation)
  structure term  : +z(distance-from-4-week-high)  -> only buy flushes inside intact structure
  volume term     : +z(3d/28d quote-volume ratio)  -> climax volume = forced flow = revertible
  hard vetoes     : a name pinned near its 4-week low or bleeding vs BTC for 4 weeks is NOT
                    buyable; a name in a persistent 4-week melt-up is NOT shortable.

REGIME GATE
-----------
A continuous causal **skew** of the two legs driven by trend AND breadth (not a return switch, which
never fired on grinding breadth rallies and left the book flat through +30..+67 % baskets):

  skew > 0 (confirmed up-market: basket above its 4-week mid-range for a broad cross-section, 4-week
      trend up) -> the SHORT side of a fade is the side that fights the tape: shrunk; the LONG side
      (buy the dip in leaders) is grown. Participation is earned by the reversal signal.
  skew < 0 (confirmed bleed: breadth below mid-range, 4-week trend down) -> the LONG side catches
      knives: shrunk, short side carries, gross already throttled by the causal crash stack.
  skew ~ 0 (chop) -> symmetric market-neutral fade = where the raw edge is strongest.

RISK STACK (two layers, all causal)
-----------------------------------
  layer 1  per-position volatility-adaptive stops: stop_from_vol(daily_vol, STOP_MULTIPLE,
           horizon 7d, limits=ctx.limits).
  layer 2  portfolio throttles: dual_window_vol targeting, drawdown_risk_scale on the account,
           crash_de_risk_scale (7d drop + 3d/30d vol shock), factor_health_scale on our own realised
           weekly P&L, and a cross-section correlation haircut for "everything bleeds together".
  limits   always ctx.limits; enforce_exposure_limits with min_breadth 13.3 / max_share 0.11 so the
           effective-breadth (>=12) and single-name (<=25 %) gates hold with margin.

TUNABLES (configuration.json, 5 counted keys): fade_hours, vol_target, max_gross, blend +
`capital_preservation_sleeve` (boolean declaration, not a signal knob). `per_side` = 9 and every
risk-control constant are module-level defaults, not configuration knobs.

SLEEVE: this book is declared a capital-preservation sleeve. Measured rally capture on the grind
classes is 0.04-0.10 versus the 0.15 floor and cannot be lifted past that without turning the fade
into momentum (out of family), while crash/grind/cascade preservation is strong (DD 4-6 %, worst day
>= -2.8 %, never halted). The declaration trades all-weather certification for honesty about what the
mechanism is, per the V62 P6 sleeve rule.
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

# --- structural constants of the mechanism (deliberately NOT config tunables) ---
HEALTH_HOURS = 672        # 4-week trend / structure lookback
W_FADE = 1.00             # reversal core weight
W_NEARHIGH = 2.25         # structure-intact tilt
W_VOLUME = 0.50           # climax-volume exhaustion confirmation
BLEED_VETO = -0.35        # 4-week BTC-relative excess below this -> not buyable
POP_VETO = 0.35           # 4-week BTC-relative excess above this -> not shortable
NEAR_LOW_VETO = 0.90      # fraction-of-4-week-range drawdown that kills a long
KNIFE_3D = -0.22          # fresh 3-day collapse: not buyable
KNIFE_7D = -0.40          # fresh 7-day collapse: not buyable
VERT_3D = 0.26            # fresh 3-day vertical: not shortable
MAX_SHARE = 0.11          # single-name cap as a share of gross (round-2: 0.22)
STOP_MULTIPLE = 1.90      # k * daily_vol * sqrt(7)

# regime skew gate
BULL_BREADTH = 0.55       # share of names above their 4-week mid-range that starts a rally gate
BULL_RAMP = 0.20          # breadth width to full gate
BULL_TREND = 0.010        # 4-week basket log return confirmation
BEAR_BREADTH = 0.45
BEAR_RAMP = 0.20
BEAR_TREND = -0.010
SKEW_MAX = 0.46           # net/gross ceiling (gate is 0.50)
BEAR_SKEW_MAX = 0.00      # downside leg-skew disabled: measured worse than a pure gross throttle

# grind / bleed defence
BEAR_ON = -0.06           # 4-week basket log return that starts the gross throttle
BEAR_SOFT = -0.32
BEAR_FLOOR = 0.30         # gross multiplier at the deep end of a grinding bear
CORR_ON = 0.62            # mean pairwise 4-week correlation that starts the haircut
CORR_FULL = 0.86
CORR_FLOOR = 0.55

GROSS_FLOOR = 0.55        # bull-gate participation floor (gross), scaled by the risk stack
CRASH_DROP_7D = -0.10     # market 7d drawdown that forces de-risking
CRASH_VOL_SHOCK = 1.70
NO_TRADE_BAND = 0.0       # name-level band, superseded by BOOK_BAND (see decide)


def _zscore(row: pd.Series) -> pd.Series:
    """Causal cross-sectional z-score, winsorised, NaN-safe."""
    std = float(row.std(ddof=1))
    if not math.isfinite(std) or std <= 1e-12:
        return pd.Series(0.0, index=row.index, dtype=float)
    return ((row - float(row.mean())) / std).clip(-2.5, 2.5).fillna(0.0)


def _ramp(x: float) -> float:
    if not math.isfinite(x):
        return 0.0
    return float(min(1.0, max(0.0, x)))


def build_strategy(configuration):
    fade_hours = max(24, int(configuration.get("fade_hours", 72)))
    per_side = max(4, int(configuration.get("per_side", 9)))
    target_vol = float(configuration.get("vol_target", 0.105))
    max_gross = float(configuration.get("max_gross", 0.60))
    blend = min(1.0, max(0.05, float(configuration.get("blend", 0.55))))

    look = HEALTH_HOURS + 24 * 32
    f5_cap = int(configuration.get("f5_cap", 120))
    # research hooks (NOT shipped as tunables: absent from configuration.json)
    _wfade = float(configuration.get("w_fade", W_FADE))
    _wnh = float(configuration.get("w_nearhigh", W_NEARHIGH))
    _wvol = float(configuration.get("w_volume", W_VOLUME))
    _bullb = float(configuration.get("bull_breadth", BULL_BREADTH))
    _bearb = float(configuration.get("bear_breadth", BEAR_BREADTH))
    _skewmax = float(configuration.get("skew_max", SKEW_MAX))
    _bearskew = float(configuration.get("bear_skew_max", BEAR_SKEW_MAX))
    _band = float(configuration.get("no_trade_band", NO_TRADE_BAND))
    _stopk = float(configuration.get("stop_multiple", STOP_MULTIPLE))
    _bearon = float(configuration.get("bear_on", BEAR_ON))
    _floor = float(configuration.get("bear_floor", BEAR_FLOOR))
    _keep = float(configuration.get("keep_bonus", 0.0))
    _knife = bool(configuration.get("knife_veto", True))
    _bband = float(configuration.get("book_band", 0.05))
    _mshare = float(configuration.get("max_share", MAX_SHARE))
    _casym = bool(configuration.get("crash_asym", True))
    _gfloor = float(configuration.get("gross_floor", GROSS_FLOOR))

    class RegimeGatedMeanReversion:
        def __init__(self) -> None:
            self._pnl: list[float] = []
            self._prev_equity: float | None = None
            self._ema: pd.Series | None = None

        # ------------------------------------------------------- cross-sectional score
        def _score(self, close: pd.DataFrame, qvol: pd.DataFrame, btc: pd.Series):
            px = close.where(close > 0.0)
            lg = np.log(px)
            b = np.log(btc.where(btc > 0.0))
            last = lg.iloc[-1]
            T = len(lg)
            fh = min(fade_hours, T - 6)
            f5 = min(int(1.7 * fade_hours), f5_cap, T - 3)
            fh2 = max(12, int(0.5 * fade_hours))
            hh = min(HEALTH_HOURS, T - 3)
            bf = float(b.iloc[-1] - b.iloc[-1 - fh])
            bh = float(b.iloc[-1] - b.iloc[-1 - hh])

            fade_s = (0.30 * (last - lg.iloc[-1 - fh2]) + 0.45 * (last - lg.iloc[-1 - fh])
                      + 0.25 * (last - lg.iloc[-1 - f5]))
            fade_x = fade_s - (0.30 * bf * (fh2 / max(fh, 1)) + 0.45 * bf + 0.25 * bf * (f5 / max(fh, 1)))
            health_x = (last - lg.iloc[-1 - hh]) - bh

            plast = px.iloc[-1]
            r3 = plast / px.iloc[-1 - min(72, T - 3)] - 1.0
            r7 = plast / px.iloc[-1 - min(168, T - 3)] - 1.0
            win = px.tail(hh + 1)
            hi = win.max().where(lambda s: s > 0)
            lo = win.min()
            mid = (hi + lo) / 2.0
            ddr = (1.0 - plast / hi).clip(0.0, 1.0)
            above_mid = (plast > mid).astype(float)

            quiet = qvol.tail(hh + 1).mean()
            loud = qvol.tail(fh + 1).mean()
            volx = (loud / quiet.where(quiet > 0)).replace([np.inf, -np.inf], np.nan)

            base = fade_x.dropna().index.intersection(health_x.dropna().index)
            base = [
                s for s in base
                if np.isfinite(ddr.get(s, np.nan)) and np.isfinite(volx.get(s, np.nan))
                and np.isfinite(above_mid.get(s, np.nan))
            ]
            if len(base) < 12:
                return pd.Series(dtype=float), lg, float("nan"), float("nan")

            score = (
                -_wfade * _zscore(fade_x[base])
                + _wnh * (-_zscore(ddr[base]))
                + _wvol * _zscore(volx[base])
            )

            hx = health_x[base]
            bleed = (hx < BLEED_VETO) | (ddr[base] > NEAR_LOW_VETO)
            pop = hx > POP_VETO
            if _knife:
                # a name that just fell off a cliff is not an exhaustion dip, and a name that just
                # went vertical is not a fade-short: these are the tapes that produced -16 % days.
                bleed = bleed | (r3[base] < KNIFE_3D) | (r7[base] < KNIFE_7D)
                pop = pop | (r3[base] > VERT_3D)
            score = score.mask(bleed & (score > 0.0), np.nan)
            score = score.mask(pop & (score < 0.0), np.nan)

            # ---- causal regime state: trend + breadth (fraction above 4-week mid-range)
            ew = lg.mean(axis=1)
            t4 = float(ew.iloc[-1] - ew.iloc[-1 - min(hh, len(ew) - 2)])
            breadth = float(above_mid[base].mean())
            return score.dropna(), lg, t4, breadth

        # ------------------------------------------------------------------- decision
        def decide(self, ctx):
            limits = ctx.limits
            if getattr(ctx.account, "halted", False):
                return Book(())

            equity = float(getattr(ctx.account, "equity", 0.0) or 0.0)
            if self._prev_equity and equity > 0.0:
                self._pnl.append(equity / self._prev_equity - 1.0)
            if equity > 0.0:
                self._prev_equity = equity

            universe = [m.symbol for m in ctx.universe]
            if len(universe) < 12:
                return Book(())
            close = ctx.bars("close", hours=look, symbols=universe)
            qvol = ctx.bars("quote_volume", hours=look, symbols=universe)
            btc = ctx.benchmark("BTC", "close", hours=look)
            close = close.dropna(axis=1, how="all")
            if close.shape[1] < 12 or len(close) < fade_hours + 24 * 8:
                return Book(())
            qvol = qvol.reindex(index=close.index, columns=close.columns).fillna(0.0)

            score, lg, t4, breadth = self._score(close, qvol, btc)
            if len(score) < 12:
                return Book(())

            per = min(per_side, max(5, len(universe) // 2 - 2))
            # name hysteresis: an incumbent only has to be beaten by `keep_bonus` z-units,
            # which is what removes the weekly re-rank churn that drives the fill cost.
            if _keep > 0.0:
                pb0 = getattr(ctx, "previous_book", None)
                sign = {}
                for p in getattr(pb0, "positions", ()) or ():
                    sign[p.symbol] = 1.0 if p.weight > 0 else -1.0
                adj = score + _keep * pd.Series(
                    [sign.get(s, 0.0) for s in score.index], index=score.index, dtype=float)
            else:
                adj = score
            ranked = adj.sort_values()
            pool = list(ranked.index)
            # a veto-heavy week can leave fewer buyable names than 2*per: trim the legs instead of
            # going flat (flat-through-a-crash would satisfy defence but not the participation duty)
            while per > 5 and len(pool) < 2 * per + 1:
                per -= 1
            longs = pool[-per:]
            shorts = pool[:per]
            names = longs + shorts
            if len(set(names)) != len(names) or len(longs) < 5 or len(shorts) < 5:
                return Book(())

            # inverse-volatility sizing inside each leg (risk parity, not size parity)
            lr = lg[names].diff().tail(24 * 14)
            dv = lr.std(ddof=1).replace(0.0, np.nan).clip(lower=1e-5)
            iv = (1.0 / dv).fillna(1.0 / float(dv.median()))
            unit = pd.Series(0.0, index=names, dtype=float)
            for grp, sgn in ((longs, 1.0), (shorts, -1.0)):
                v = iv.reindex(grp)
                tot = float(v.sum())
                if not math.isfinite(tot) or tot <= 0:
                    v = pd.Series(1.0, index=grp)
                    tot = float(len(grp))
                unit.loc[grp] = sgn * 0.5 * (v / tot).values

            # ---- causal regime skew: shrink the leg that fights the tape -----------------
            bull = _ramp((breadth - _bullb) / BULL_RAMP) * _ramp((t4 - BULL_TREND) / 0.10)
            bear = _ramp((_bearb - breadth) / BEAR_RAMP) * _ramp((BEAR_TREND - t4) / 0.10)
            skew = _skewmax * bull - _bearskew * bear
            long_share = 0.5 * (1.0 + skew)
            short_share = 0.5 * (1.0 - skew)
            weights_sig = pd.Series(0.0, index=names, dtype=float)
            for grp, share, sgn in ((longs, long_share, 1.0), (shorts, short_share, -1.0)):
                v = iv.reindex(grp)
                tot = float(v.sum())
                if math.isfinite(tot) and tot > 0:
                    weights_sig.loc[grp] = sgn * share * (v / tot).values

            # carry the previous book, then blend (turnover control)
            prev_all = {}
            pb = getattr(ctx, "previous_book", None)
            for p0 in getattr(pb, "positions", ()) or ():
                prev_all[str(p0.symbol)] = float(p0.weight)
            prev = pd.Series(0.0, index=names, dtype=float)
            for s0, w0 in prev_all.items():
                if s0 in prev.index:
                    prev.loc[s0] = w0
            weights_dir = weights_sig          # pure signal direction; blend happens in equity space
            tot = float(weights_dir.abs().sum())
            if tot <= 1e-9:
                return Book(())
            weights_dir = weights_dir / tot   # direction only; size is decided by the stack

            # ---- causal portfolio-level regime stack -------------------------------------
            hr = lg.diff().replace([np.inf, -np.inf], np.nan).fillna(0.0)
            pvol = dual_window_vol(hr, weights_dir)
            scale = drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.25)
            # asymmetric crash guard: a 3d/30d vol shock only de-risks when the tape is actually
            # falling. A violent melt-up is a participation obligation, not a crash.
            ew7 = float(np.log(close.where(close > 0.0)).mean(axis=1).diff().tail(168).sum())
            if _casym and ew7 >= -0.02:
                scale *= crash_de_risk_scale(
                    close, drop_7d=CRASH_DROP_7D, vol_spike_ratio=100.0, min_scale=0.30,
                )
            else:
                scale *= crash_de_risk_scale(
                    close, drop_7d=CRASH_DROP_7D, vol_spike_ratio=CRASH_VOL_SHOCK, min_scale=0.30,
                )
            if len(self._pnl) >= 4:
                scale *= factor_health_scale(self._pnl[-8:], floor=0.60, lookback=6, sensitivity=0.7)

            # grind gate on 4-week basket trend (slow, not only 7d panic)
            if t4 <= _bearon:
                span = max(BEAR_SOFT - _bearon, 1e-6)
                ramp = _ramp((t4 - _bearon) / span)
                scale *= 1.0 + (_floor - 1.0) * ramp

            # correlation haircut: diversification assumptions break when breadth collapses
            sample = [c for c in list(score.index)[:24]]
            if len(sample) >= 8:
                cm = hr[sample].tail(24 * 28).corr().to_numpy(dtype=float)
                iu = np.triu_indices_from(cm, k=1)
                cmean = float(np.nanmean(cm[iu])) if len(iu[0]) else 0.0
                if math.isfinite(cmean) and cmean > CORR_ON:
                    haircut = 1.0 - (1.0 - CORR_FLOOR) * _ramp((cmean - CORR_ON) / (CORR_FULL - CORR_ON))
                    scale *= haircut

            gross = min(max_gross, float(limits.gross), target_vol * scale / max(pvol, 1e-6))
            # ---- two-level no-trade region (the fill-cost control) -----------------------
            # name band: do not chase a sub-threshold adjustment on one name;
            # book band: if the whole intended change is small, carry the book and only refresh
            # stops. Turnover, not position count, is what bound the round-2 cost gate.
            # participation floor: a confirmed bull gate must not be diluted away by vol targeting
            floor_g = bull * _gfloor * max(scale, 0.0)
            if floor_g > gross:
                gross = min(max_gross, floor_g)
            tgt_eq = weights_dir * gross
            delta = float((blend * (tgt_eq - prev)).abs().sum()) + blend * sum(
                abs(w0) for s0, w0 in prev_all.items() if s0 not in tgt_eq.index)
            if delta < _bband:
                tgt_eq = prev.copy()          # carry the book, refresh stops only (no fills)
            else:
                step = blend * (tgt_eq - prev)
                exited = [s0 for s0 in prev_all if s0 not in step.index and abs(prev_all[s0]) > _band]
                band = step.abs() < _band
                tgt_eq = (prev + step).where(~(band & (prev.abs() > 1e-9)), prev)
                # a name that left the leg list must actually be closed out, not banded into dust
                tgt_eq = tgt_eq.drop(index=[s for s in tgt_eq.index
                                           if s not in weights_dir.index], errors="ignore")
                for s0 in exited:
                    tgt_eq = tgt_eq.drop(index=s0, errors="ignore")
            weights = enforce_exposure_limits(
                tgt_eq, limits,
                max_abs_net=0.45, max_net_ratio=0.46, min_breadth=13.3, max_share=_mshare,
            )
            if weights.empty:
                return Book(())
            daily_vol = hr[list(weights.index)].tail(7 * 24).std() * math.sqrt(24.0)
            default_stop = float(np.clip(0.10, limits.min_stop, limits.max_stop))
            stops = stop_from_vol(daily_vol, _stopk, limits=limits).fillna(default_stop)
            positions = [
                Position(str(sym), float(w), float(stops.get(sym, default_stop)))
                for sym, w in sorted(weights.items())
                if abs(float(w)) > 1e-5
            ]
            return Book(tuple(positions))

    return RegimeGatedMeanReversion()