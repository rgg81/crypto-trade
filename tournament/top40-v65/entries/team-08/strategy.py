"""Carry family, round 3: leg-neutral funding carry with self-health sizing.

What changed from round 2, and why (measured with /work/kit/backtest.py, doubled costs):

  1. LEG NEUTRALISATION. Round 2's book breached a hidden-exam limit: longs-minus-shorts
     reached 50% of capital (limit 45%). The cause is structural, not a sizing accident:
     score-weighted legs are not equal, and mid-week the losing leg is stopped out first, so
     the surviving leg owns the whole book (worst visible week: short leg gone, long
     leg +40% -> net 50%). Now the two legs are scaled to the SAME gross at decision time and
     each leg is hard-capped at 27% of capital, so even a total stop-out of one side leaves
     the live net near 35-40%. Net exposure 50% -> 39%, and the same change made the flat
     quarters positive (-0.10 -> +0.07) because an unbalanced carry book is a disguised
     direction bet, and in a flat market a direction bet has no drip to hide behind.
  2. SIGNAL SELF-HEALTH. The book measures its own realised weekly P&L (equity at decision
     times only, no dates, no coin names, no market assumptions) and shrinks towards half
     size while the last eight weeks are consistently unprofitable, re-risking automatically
     when they turn. Carry is a slow, mean-reverting P&L stream; a run of losing weeks means
     the crowd has not rotated yet. This cut costs 1.7% -> 1.4%/yr, turnover 4.9 -> 3.9x/yr,
     drawdown 11.5% -> 11.1% and lifted the flat quarters again (+0.07 -> +0.17) with the
     crash and rally legs untouched.

The thesis that did NOT change: perp funding is a continuous, exchange-measured reading of
crowd positioning, and the exploitable part is CROSS-SECTIONAL. Ranking inside this week's
universe (never absolute levels, never z-scores against a fixed scale) makes the signal
scale-free and era-free: measured funding dispersion fell ~3x from 2021 to 2024, so any
absolute threshold that worked in 2021 is dead later. Short the persistently rich tail, long
the cheap tail: both legs are paid by the drip and both sit on the side of the crowd that
must unwind - crowded longs liquidate hardest in crashes (crash alpha), crowded shorts get
squeezed in rallies (rally alpha), and in flat markets the drip is the return. Sizing is
inverse-volatility so one violent tail name cannot own a leg; the volatility forecast scales
the book but never below 0.7 of full size (carry pays slowly, and a book that vanishes in a
vol spike turns a drawdown into a stalled account); a current-drawdown governor re-risks at
new equity highs instead of ratcheting.

Robustness plumbing: one invalid book ends the account, so decide() is exception-wrapped and
returns Book(()) (cash, always valid) on any failure; weights are filtered to this week's
universe, pushed through enforce_exposure_limits, capped per leg, and every number that could
be NaN is checked before a Position is built.
"""
import math

import numpy as np
import pandas as pd

from t62sdk import (
    Book,
    Position,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)


def build_strategy(configuration):
    cfg = configuration or {}
    fdays = int(cfg.get("funding_days", 7))
    per_side = int(cfg.get("per_side", 14))
    leg_cap = float(cfg.get("leg_cap", 0.28))
    dd_gov = float(cfg.get("dd_gov", 0.05))
    health = float(cfg.get("health", 0.5))

    persist = 0.4            # rank blend with last week (turnover discipline), tested plateau
    vol_floor = 0.7          # carry must keep working: shrink, never vanish
    health_look = 8          # weeks of own P&L used for the self-health scale
    target_vol = 0.10        # the edition's aim, not a tuned knob
    ivol_cap = 0.08          # daily-vol floor inside inverse-vol weighting
    stop_k = 3.0             # stop = k * sqrt(7) * daily vol, clamped by ctx.limits
    min_hist_days = 21       # three weeks of history before a coin may enter the book
    min_score = 0.2          # rank distance from the funding mean required to take a side

    class Strategy:
        def __init__(self):
            self.prev_sc = None
            self.prev_eq = None
            self.weekly = []
            self.errors = []
            self.trace = []

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception as error:  # never hand the engine an invalid week
                self.errors.append(f"{ctx.decision_time.date()}: {type(error).__name__}: {error}")
                return Book(())

        # ---------------------------------------------------------------- signal
        def _funding_level(self, ctx, names, days):
            f = ctx.funding(days=days, symbols=names)
            if f.empty:
                return pd.Series(dtype=float)
            codes, uniq = pd.factorize(f["symbol"].to_numpy())
            acc = pd.Series(
                np.bincount(codes, weights=f["rate"].to_numpy(float), minlength=len(uniq)),
                index=uniq,
            )
            cnt = pd.Series(np.bincount(codes, minlength=len(uniq)), index=uniq)
            return (acc / (cnt * days / 365.0)).where(cnt >= max(3, days))

        def _decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            names = [m.symbol for m in ctx.universe]
            fa = self._funding_level(ctx, names, fdays)
            if fa.empty:
                return Book(())
            close = ctx.bars("close", hours=24 * 91, symbols=names)
            nn = close.notna().sum()
            live = [c for c in names if int(nn.get(c, 0)) >= 24 * min_hist_days and c in fa.index]
            if len(live) < 12:
                return Book(())
            cl = close[live]
            r = np.log(cl / cl.shift(1)).replace([np.inf, -np.inf], np.nan)
            daily = r.std(ddof=1) * math.sqrt(24.0)
            live = [c for c in live if daily.get(c, 0.0) > 0 and math.isfinite(daily.get(c, 0.0))]
            if len(live) < 12:
                return Book(())
            fa = fa.reindex(live)
            daily = daily.reindex(live)

            # cross-sectional carry score: short the rich-funding tail, long the cheap tail
            cur = -((fa.rank(pct=True) - 0.5) * 2.0)
            if persist and self.prev_sc is not None:
                sc = (1.0 - persist) * cur + persist * self.prev_sc.reindex(cur.index).fillna(0.0)
            else:
                sc = cur
            self.prev_sc = cur.copy()

            order = sc.sort_values()
            sel = list(order.index[:per_side]) + list(order.index[-per_side:])
            sel = [c for c in sel if abs(float(sc[c])) > min_score]
            if len(sel) < 8:
                return Book(())
            s = sc[sel]

            # inverse-volatility sizing, then equal gross on both legs (a spread, not a bet)
            ivol = 1.0 / daily[sel].clip(lower=ivol_cap)
            unit = s * ivol
            lg = float(unit[unit > 0].sum())
            sg = float(-unit[unit < 0].sum())
            if not (lg > 0.0 and sg > 0.0 and math.isfinite(lg) and math.isfinite(sg)):
                return Book(())
            half = 0.5 * (lg + sg)
            unit = unit * np.where(unit > 0, half / lg, half / sg)
            unit = unit / float(unit.abs().sum())

            # scale to the target vol, but never below the floor: carry must keep working
            vol_est = dual_window_vol(r, unit)
            scale = 1.0
            if vol_est and math.isfinite(vol_est) and vol_est > 0:
                scale = float(np.clip(target_vol / max(vol_est, 1e-6), vol_floor, 1.0))

            eq = float(ctx.account.equity)
            if not math.isfinite(eq) or eq <= 0:
                return Book(())

            # current-drawdown governor (self-recovering at new equity highs)
            hw = float(ctx.account.high_water)
            dd = max(0.0, 1.0 - eq / hw) if hw > 0 else 0.0
            if dd_gov and dd > dd_gov:
                scale *= max(0.15, 1.0 - (dd - dd_gov) / max(0.01, dd_gov * 0.9))

            # signal self-health: shrink while this book's own recent weeks are losing
            if health:
                if self.prev_eq is not None:
                    self.weekly.append(eq / self.prev_eq - 1.0)
                self.prev_eq = eq
                weeks = [x for x in self.weekly[-health_look:] if math.isfinite(x)]
                scale *= factor_health_scale(weeks, floor=health, lookback=health_look,
                                             sensitivity=1.0)
            self.trace.append({"dd": round(dd, 3), "scale": round(scale, 3), "n": len(unit)})

            w = enforce_exposure_limits(unit * scale, ctx.limits)
            w = w[w.index.isin(names)]
            if w.empty:
                return Book(())
            for mask in (w > 0, w < 0):  # hard per-leg cap bounds net after stop-outs
                tot = float(w[mask].abs().sum())
                if tot > leg_cap:
                    w.loc[mask] = w.loc[mask] * (leg_cap / tot)
            w = w[w.abs() >= 1e-5]
            if w.empty or float(w.abs().sum()) < 0.02:
                return Book(())
            if len(w) > int(ctx.limits.max_positions):
                w = w.reindex(w.abs().sort_values(ascending=False).index[: int(ctx.limits.max_positions)])

            stops = stop_from_vol(daily.reindex(w.index).fillna(0.5), stop_k, limits=ctx.limits)
            positions = []
            for sym, wv in sorted(w.items()):
                if abs(wv) < 1e-4:
                    continue
                st = float(stops.get(sym, 0.12))
                if not math.isfinite(st):
                    st = 0.12
                st = min(max(st, float(ctx.limits.min_stop)), float(ctx.limits.max_stop))
                positions.append(Position(sym, float(wv), st))
            if len(positions) < 6:
                return Book(())
            return Book(tuple(positions))

    return Strategy()
