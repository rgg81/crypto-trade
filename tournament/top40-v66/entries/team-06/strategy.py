"""Clock book, round 3: aggressive flow is only believed when somebody is at the desk.

score = taker-buy imbalance during BUSY hour-of-week slots
      - max(taker-buy imbalance during QUIET slots, 0)

Busy / quiet are never calendar constants and never a coin name: each week they are the 42
hour-of-week slots with the highest, and the 42 with the lowest, traded value summed across the
coin list over the lookback. On every coin list so far those quiet slots are the nights and the
weekend, and the busy ones the European/American daylight hours - but the book measures them, it
does not assume them.

Reading. Taker-buy imbalance = (taker buys - taker sells) / traded value, so it is flow, not
price. The same aggressive buying means the opposite thing depending on where it lands:
 - into a busy book there are market makers and counterparties to absorb it, so it is information
   and the position is still crowded next week -> follow it;
 - into a quiet book there is nobody to arbitrage it, so it is a temporary price pressure, a pump
   with no market behind it -> fade it.
The asymmetry on the quiet side is the round-3 finding: quiet *buying* is noise and reverses,
quiet *selling* is not noise, it is capitulation into an empty book, and on a market that is
falling it does not bounce inside a week. The old symmetric version bought it, and that is what
made the book lose in crash quarters (round 2: crash Sharpe -0.52).

Sizing note (not a second signal): only the calmer `vol_cap` share of the list is eligible. An
18% stop is ~1.3 weekly sigma on the wildest coins, so those legs die inside the move the
reversal needs.
"""

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

QUIET_HOURS = 42          # one quarter of the week, measured not typed
STOP_MULTIPLE = 2.5


def build_strategy(configuration):
    weeks = int(configuration["lookback_weeks"])
    per_side = int(configuration["per_side"])
    buffer = float(configuration["buffer"])
    target_vol = float(configuration["target_vol"])
    vol_cap = float(configuration["vol_cap"])

    class Strategy:
        def __init__(self):
            self.prev = {}

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())            # cash is always valid; never last week's book

        def _decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            hours = 168 * weeks
            close = ctx.bars("close", hours=hours)
            qv = ctx.bars("quote_volume", hours=hours)
            tb = ctx.bars("taker_buy_quote_volume", hours=hours)
            keep = close.notna().sum() >= 0.6 * hours
            close, qv, tb = close.loc[:, keep], qv.loc[:, keep], tb.loc[:, keep]
            if close.shape[1] < 2 * per_side + 2:
                return Book(())
            slot = np.arange(168)
            how = (close.index.dayofweek.to_numpy() * 24 + close.index.hour.to_numpy()) % 168
            ret = np.log(close.where(close > 0.0)).diff()
            live = np.isfinite(ret.to_numpy(float))
            qva = np.nan_to_num(qv.to_numpy(float))
            net = 2.0 * np.nan_to_num(tb.to_numpy(float)) - qva
            # the tape's own activity profile over the lookback decides which hours are busy
            prof = np.bincount(how, weights=qva.sum(axis=1), minlength=168)
            order = np.argsort(-prof)
            busy = np.isin(slot, order[:QUIET_HOURS])
            quiet = np.isin(slot, order[-QUIET_HOURS:])

            def imbalance(mask):
                m = mask[how][:, None]
                num = (net * m).sum(0)
                den = (qva * m).sum(0)
                seen = (live * m).sum(0)
                out = pd.Series(num / np.maximum(den, 1e-12), index=close.columns)
                return out.where(seen >= 0.5 * mask.sum())

            score = imbalance(busy) - np.maximum(imbalance(quiet), 0.0)
            score = score.dropna()
            daily = ret.std() * 24**0.5
            if vol_cap < 1.0:
                vr = daily.rank(pct=True)
                score = score[vr.reindex(score.index) <= vol_cap]
            if len(score) < 2 * per_side + 2:
                self.prev = {}
                return Book(())
            rank = score.rank(ascending=False, method="first")
            n, total = per_side, len(score)
            longs, shorts = set(), set()
            for sym in score.index:
                side, r = self.prev.get(sym, 0), rank[sym]
                if side > 0 and r <= n * buffer:
                    longs.add(sym)
                elif side < 0 and r >= total - n * buffer + 1:
                    shorts.add(sym)
                elif r <= n:
                    longs.add(sym)
                elif r >= total - n + 1:
                    shorts.add(sym)
            chosen = sorted(longs) + sorted(shorts)
            if not longs or not shorts or len(chosen) < 4:
                self.prev = {}
                return Book(())
            size = 1.0 / daily[chosen].clip(lower=1e-3)
            unit = pd.Series(0.0, index=chosen)
            for group, sign in ((sorted(longs), 1.0), (sorted(shorts), -1.0)):
                s = size[group]
                unit[group] = sign * s / s.sum() / 2.0
            scale = target_vol / max(dual_window_vol(ret, unit), 1e-6)
            weights = enforce_exposure_limits(
                unit * min(1.0, max(0.05, scale)) * drawdown_risk_scale(ctx.account), ctx.limits
            )
            if weights.empty:
                self.prev = {}
                return Book(())
            stops = stop_from_vol(daily, STOP_MULTIPLE, limits=ctx.limits)
            self.prev = {s: (1 if s in longs else -1) for s in chosen}
            return Book(
                tuple(
                    Position(c, float(w), float(np.clip(stops[c], 0.03, 0.18)))
                    for c, w in sorted(weights.items())
                )
            )

    return Strategy()
