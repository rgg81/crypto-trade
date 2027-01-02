"""A coin's own clock, traded on the orderly half of the pool.

Scheduled sellers (vesting, unlocks, payroll, wind-downs) are paid in the coin on dates and
convert over weeks, not hours. That prints on the tape as a *clock*: for each coin, over the
last W weeks of hourly closes, the hours since it last set a window-new low and the hours since
it last set a window-new high, each divided by its window. A young high over an old low means
the delivery calendar is still landing into strength -> short. A young low under an old high
means the last scheduled clip has been sold and what moves the price now is thin crowd flow,
which mean-reverts -> long. Extremes that stopped 1-6 weeks ago are reinforced: that pause is
the schedule ending.

Two things decide which names the book may hold, both from the mechanism:
 * a delivery spends the coin OVER WEEKS, so a violent tape carries no calendar - coins whose
   recent weekly range sits above the pool median are not named (this is what used to bleed the
   book dry through its stop-losses: 3x more stops fired on the wild tail than on the quiet one);
 * a clock that never ticks says nothing - a name must have printed its faded extreme inside the
   window, otherwise the ranking is noise on a dead tape.
Nothing here uses a price level, a trend size or a dollar bin.
"""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

HOURS_WEEK = 24 * 7


def _clock(close, weeks):
    """hours-since-window-low minus hours-since-window-high, per coin (high = short)"""
    w = HOURS_WEEK * weeks
    out = {}
    for sym in close.columns:
        raw = close[sym].to_numpy(float)[-w:]
        if np.isfinite(raw).mean() < 0.7 or np.nanmax(raw) <= 0:
            continue
        c = pd.Series(raw).ffill().bfill().to_numpy()
        n = float(len(c))
        a_hi = int(np.argmax(c[::-1])) / n     # hours since the window high
        a_lo = int(np.argmin(c[::-1])) / n     # hours since the window low
        # extremes that STOPPED one to six weeks ago: the schedule just ended
        band_hi = (0.40 - a_hi) if 0.06 <= a_hi <= 0.40 else 0.0
        band_lo = (0.40 - a_lo) if 0.06 <= a_lo <= 0.40 else 0.0
        asym = a_lo - a_hi
        out[sym] = (band_hi - band_lo + 0.25 * asym, max(a_hi, a_lo), abs(asym))
    return out


def build_strategy(configuration):
    weeks = int(configuration["lookback_weeks"])
    per_side = int(configuration["per_side"])
    target = float(configuration["target_vol"])
    stop_mult = float(configuration["stop_multiple"])
    vol_gate = float(configuration["vol_gate"])

    class Strategy:
        def __init__(self):
            self.weights = {}

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            try:
                hours = HOURS_WEEK * (weeks + 2)
                close = ctx.bars("close", hours=hours)
                universe = [m.symbol for m in ctx.universe if m.symbol in close.columns]
                if len(universe) < 2 * per_side:
                    return Book(())
                frame = close[universe]
                tail = frame.tail(HOURS_WEEK * 4)
                daily = np.log(tail).diff()
                vol = daily.std() * np.sqrt(24.0 * 7.0)
                alive = tail.notna().sum() >= HOURS_WEEK * 2
                ok = vol.index[(vol > 1e-6) & np.isfinite(vol) & alive]
                clock = _clock(frame[ok], weeks)
                if len(clock) < 2 * per_side:
                    return Book(())
                # the calendar spends a coin over weeks: only orderly tapes are named
                med = float(vol[ok].median())
                score = {s: v[0] for s, v in clock.items() if vol[s] <= vol_gate * med}
                spend = float(np.median([clock[s][2] for s in score])) if score else 0.0
                if len(score) < 2 * per_side:
                    score = {s: v[0] for s, v in clock.items()}
                # a clock that never ticks inside the window says nothing
                keep = [s for s in score if clock[s][1] <= 0.90]
                if len(keep) >= 2 * per_side:
                    score = {s: score[s] for s in keep}
                order = pd.Series(score).sort_values().index
                # hold last week's names while they stay in the double-wide pool: less churn
                pool_lo = set(order[: 2 * per_side])
                pool_hi = set(order[-2 * per_side :])
                held_l = [s for s in self.weights if self.weights[s] > 0 and s in pool_lo]
                held_s = [s for s in self.weights if self.weights[s] < 0 and s in pool_hi]
                longs = list(dict.fromkeys(list(order[:per_side]) + held_l))[: per_side + 2]
                shorts = list(dict.fromkeys(list(order[-per_side:]) + held_s))[: per_side + 2]
                inv = 1.0 / vol[longs + shorts]
                unit = {}
                for side, names in ((1.0, longs), (-1.0, shorts)):
                    if not names:
                        continue
                    v = (inv[names] / inv[names].sum()).to_numpy()
                    for sym, share in zip(names, v):
                        unit[sym] = side * float(share) / 2.0
                u = pd.Series(unit)
                # a quiet clock is a weak clock: shrink the book where the tape has stopped
                scale = target / max(dual_window_vol(np.log(frame).diff().tail(HOURS_WEEK * 3), u), 1e-6)
                # how much clock does this pool hold this week? a spent calendar is a small trade
                scale *= min(1.0, max(0.15, spend / 0.25)) * drawdown_risk_scale(ctx.account)
                if not np.isfinite(scale):
                    return Book(())
                weights = enforce_exposure_limits(u * min(1.0, scale), ctx.limits).clip(-0.18, 0.18)
                stops = stop_from_vol(vol, stop_mult, limits=ctx.limits)
                positions = []
                self.weights = {}
                for sym in sorted(weights.index):
                    w = float(weights[sym])
                    if abs(w) < 1e-4:
                        continue
                    self.weights[sym] = w
                    positions.append(Position(sym, w, float(min(max(stops[sym], 0.03), 0.18))))
                return Book(tuple(positions))
            except Exception:
                self.weights = {}
                return Book(())

    return Strategy()
