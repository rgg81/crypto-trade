"""Swept stops: no fuel left, the excursion comes home. Round 3 book.

Measure: each hour's high/low is compared against the extremes the coin's own hourly highs/lows
held over a trailing band; every pierce of a visible level is split, in multiples of the coin's
own typical hourly range, into travel the close handed back (SPENT: the stop pool beyond that
level emptied, the excursion has no fuel and comes home) and travel the close kept outside
(HELD: new ground), each hour weighted by how far its dollars were above the coin's own normal
size, netted up-minus-down over a few weeks and divided by the coin's total excursion travel.

What the round-2 leg study (lab/g2_legs_fut.txt, lab/run12.py) settled: ONLY the spent legs pay.
Fading returned sweeps (short coins whose up-sweeps came home, long coins whose down-sweeps came
home) is positive in 5/5 futures eras (short leg) and 4/5 (long leg) and 12/14, 11/14 quarterly
blocks; the kept legs are noise at best. So the score is the negative net spent travel; the
"scored with it" half of the round-1 sentence is dead and was removed by measurement, not taste.

The book: a vintage ladder. Each Monday a new cohort of the most spent-heavy coins per side is
funded with 1/hold of each side; an entry is released the week its own score flips sign (the
sweep got refuted: the level was re-taken and held, so the pool story died) and ages out at
`hold` weeks, so the average position lives on the 4-week clock the effect runs on. Stops sit at
the band level the mechanism points at, never at a fixed price or a coin name. The whole book is
rescaled to its target volatility only outside a deadband: weekly churn was the largest cost.

What round 3 added, measured in lab/g25-g30: the score is a RATIO, so a coin that swept almost
nothing is ranked by a couple of noisy hours — which is what made the dead-range season (winter and
the range after FTX) negative in round 2 (-0.27) while the rank study looked fine. The ratio is now
multiplied by the coin's own excursion travel relative to the pool's median travel (capped at 2x):
no swept fuel, no trade, stated in the code instead of only in the sentence. Futures eras at the
graded costs went +0.39/+0.80/+2.49/-0.27/+1.19 (score -0.11) to +0.86/+0.92/+2.48/+0.53/+1.81
(score +0.52); at 4x base costs the mean block is +0.95 with worst -0.01. Rejected by measurement
this round: recency-decaying the accumulator (better study, worse book), a return-depth gate,
stop-pool touch density, the taker-aggression channel, and splitting or down-weighting the two legs.
"""

import math

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
)

HIST = 8760
ATR_HALF = 1008.0
VOL_HALF = 1008.0
CAP = 4.0


def sweep_parts(high, low, close, money, band, look):
    """Per-coin kept/spent travel over `look` hours plus the coin's visible band levels."""
    atr = ((high - low) / close).ewm(halflife=ATR_HALF, min_periods=200).mean()
    normal = np.exp(
        np.log(money.astype("float64") + 1e-8).ewm(halflife=VOL_HALF, min_periods=200).mean()
    )
    weight = (money / normal).clip(lower=0.0, upper=CAP)
    tail = slice(-look, None)
    counts = max(8, look // 6)
    hi = high.rolling(band, min_periods=band // 3).max().shift(1)
    lo = low.rolling(band, min_periods=band // 3).min().shift(1)

    def travel(level, edge, pierces_above):
        if pierces_above:
            pierce = ((edge / level - 1.0) / atr).clip(lower=0.0)
            held = ((close / level - 1.0) / atr).clip(lower=0.0)
        else:
            pierce = ((level / edge - 1.0) / atr).clip(lower=0.0)
            held = ((level / close - 1.0) / atr).clip(lower=0.0)
        spent = (pierce - held).clip(lower=0.0)
        return (
            (weight * held).iloc[tail].sum(min_count=counts),
            (weight * spent).iloc[tail].sum(min_count=counts),
        )

    kept_up, spent_up = travel(hi, high, True)
    kept_dn, spent_dn = travel(lo, low, False)
    share = kept_up + spent_up + kept_dn + spent_dn
    return pd.DataFrame(
        {
            "ku": kept_up,
            "su": spent_up,
            "kd": kept_dn,
            "sd": spent_dn,
            "share": share,
            "hi": hi.ffill().iloc[-1],
            "lo": lo.ffill().iloc[-1],
        }
    )


def build_strategy(configuration):
    band = int(configuration["band"])
    look = int(configuration["look"])
    per_side = int(configuration["per_side"])
    hold = int(configuration["hold"])
    target = float(configuration["volatility"])

    class Strategy:
        def __init__(self):
            self.cohorts = []
            self.scale = None

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            try:
                return self._decide(ctx)
            except Exception:
                self.cohorts = []
                return Book(())

        def _decide(self, ctx):
            high, low = ctx.bars("high", hours=HIST), ctx.bars("low", hours=HIST)
            close, money = ctx.bars("close", hours=HIST), ctx.bars("quote_volume", hours=HIST)
            live = close.notna().tail(168).sum() >= 120
            high, low, close, money = (x.loc[:, live.to_numpy()] for x in (high, low, close, money))
            if close.shape[1] < 2 * per_side:
                return Book(())
            parts = sweep_parts(high, low, close, money, band, look)
            last = close.ffill().iloc[-1]
            floor = parts["share"].median()
            base = float(floor) if floor and np.isfinite(floor) else 1e-9
            # FUEL: the score is a RATIO of spent to total excursion travel, so a coin that swept
            # almost nothing is ranked by a couple of noisy hours. Multiply by the coin's sweep
            # travel relative to the pool's own median travel: no swept fuel, no trade. This is
            # the idea's own statement, and it is what turns the dead-range season positive
            # (lab/g25: eras -0.27 -> +0.53 without losing the rest).
            fuel = (parts["share"] / base).clip(upper=2.0) / 2.0
            # the leg studies (lab/g2_legs_fut.txt, lab/g18): only the SPENT legs pay; the held
            # legs are noise. Score = fade the net spent travel (short up-sweeps that came home,
            # long down-sweeps that came home).
            score = (-(parts["su"] - parts["sd"]) / (parts["share"] + floor)) * fuel
            daily_vol = (np.log(close).diff().std() * math.sqrt(24.0)).fillna(0.0)
            ok = score.notna() & (parts["share"] > 0) & (daily_vol > 0) & last.notna()
            score = score[ok.to_numpy()]
            if len(score) < 2 * per_side:
                return Book(())

            order = score.sort_values()
            longs, shorts = list(order.index[-per_side:]), list(order.index[:per_side])
            self.cohorts.append({c: 1.0 for c in longs} | {c: -1.0 for c in shorts})
            while len(self.cohorts) > hold:
                self.cohorts.pop(0)

            uni = {m.symbol for m in ctx.universe}
            keep = set(score.index) & uni
            unit = pd.Series(0.0)
            side = 0.5 / max(1, hold * per_side)
            for cohort in self.cohorts:
                for coin, sign in cohort.items():
                    if coin not in keep:
                        continue
                    if score.get(coin, 0.0) * sign <= 0:
                        continue  # the story flipped: release the entry, do not wait for age
                    unit[coin] = unit.get(coin, 0.0) + sign * side
            unit = unit[unit.abs() > 1e-9]
            if len(unit) < 6 or unit.abs().sum() < 1e-6:
                return Book(())
            unit = unit / unit.abs().sum()
            returns = np.log(close[unit.index]).diff()
            raw = target / max(dual_window_vol(returns, unit), 1e-6)
            want = min(1.0, raw) * drawdown_risk_scale(
                ctx.account, soft_dd=0.05, hard_dd=0.11, min_scale=0.35
            )
            # deadband: shrink promptly, grow only when clearly safe (weekly churn is the tax)
            if self.scale is None or want < self.scale - 0.04 or want > self.scale + 0.12:
                self.scale = want
            weights = enforce_exposure_limits(unit * self.scale, ctx.limits)

            stops = {}
            for c in weights.index:
                if c not in parts.index or not np.isfinite(last.get(c, np.nan)):
                    stops[c] = 0.10
                    continue
                row, w = parts.loc[c], weights[c]
                if w > 0:
                    level = row["hi"] if row["ku"] >= row["sd"] else row["lo"]
                    d = 1.0 - level / last[c] if np.isfinite(level) else np.nan
                else:
                    level = row["hi"] if row["su"] >= row["kd"] else row["lo"]
                    d = level / last[c] - 1.0 if np.isfinite(level) else np.nan
                stops[c] = (
                    float(np.clip(d, ctx.limits.min_stop, ctx.limits.max_stop))
                    if np.isfinite(d)
                    else 0.10
                )
            return Book(
                tuple(
                    Position(c, float(w), float(stops[c]))
                    for c, w in sorted(weights.items())
                    if abs(w) > 1e-4
                )
            )

    return Strategy()
