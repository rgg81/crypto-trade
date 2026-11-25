"""Fixture strategy (Task 16, R-FIXED-LOOKBACK): reads every window at its lookback cap.

Each Monday it asks for two years of bars and open interest, two years of funding and membership
history, and the notices; checks that the hourly frames have exactly the requested length; and
sizes its book from NaN-robust statistics of all of it, so the book stream is a bit-level witness
of what was served -- padding included at the early weeks, whose windows reach back before the
data starts.
"""

from __future__ import annotations

import numpy as np
import t9sdk

HOURS = 17_520
DAYS = 730
WEEKS = 104
NAMES = 12


class Lookback:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        oi = ctx.open_interest("oi_value", hours=HOURS)
        btc = ctx.benchmark("BTC", "close", hours=HOURS)
        funding = ctx.funding(days=DAYS)
        history = ctx.membership_history(weeks=WEEKS)
        notices = ctx.notices()
        if not (len(close) == len(oi) == len(btc) == HOURS):
            raise AssertionError("an hourly window without the requested length")
        level = np.log(close.mean())
        score = level - level.median()
        score = score + 1e-6 * (oi.notna().sum() + close.notna().sum()) / HOURS
        rate = funding.groupby("symbol")["rate"].mean().reindex(score.index).fillna(0.0)
        weeks_in = history.groupby("symbol")["week"].count().reindex(score.index).fillna(0.0)
        score = score + 1e-3 * rate + 1e-9 * weeks_in + 1e-12 * (len(notices) + btc.count())
        return t9sdk.make_valid(score.to_dict(), ctx.universe, n=NAMES, stops=0.1)


def build_strategy() -> Lookback:
    return Lookback()
