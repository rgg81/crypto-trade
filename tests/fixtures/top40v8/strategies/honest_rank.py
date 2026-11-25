"""Fixture strategy (Task 19): an honest, rank-based book. The invariance suite must pass it.

Every number in the book is a function of cross-sectional ranks, counts or ``ctx.rng()``, never
of a level, a name or a date:

- momentum: the rank of each member's 28-day sum of hourly log returns (``bars("close")``);
- carry: the rank of its 7-day annualised funding (``funding``), held against the momentum;
- open interest: the rank of its 3-day log change in contracts (``open_interest("oi")``);
- persistence: its weeks in the universe over the last 8 (``membership_history``), a count;
- notices: a name with a lifecycle notice is left out (``notices``);
- size: 10 to 14 names, drawn from ``ctx.rng()``, which the decision index seeds (a calendar
  shift does not move it);
- weights: equal, long the top of the composite, short the bottom;
- stops: 4 % to 12 %, by the rank of each name's hourly volatility.

So it is invariant by construction: the data travels with a renamed symbol and columns come in
universe-rank order; no date is read; a ratio's rank does not move by the ulp a rescaled price or
volume costs it; and a one-in-a-million price perturbation cannot reorder names whose scores are
percent apart.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import t8sdk

MOMENTUM_HOURS = 24 * 28
MINIMUM_HOURS = 24 * 7
OI_HOURS = 72
MEMBERSHIP_WEEKS = 8
MIN_NAMES = 10
EXTRA_NAMES = 5
LOW_STOP = 0.04
STOP_SPAN = 0.08


class HonestRank:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        symbols = [member.symbol for member in ctx.universe]
        returns = t8sdk.log_returns(ctx.bars("close", hours=MOMENTUM_HOURS))
        momentum = returns.sum(min_count=MINIMUM_HOURS)
        carry = t8sdk.funding_annualised(ctx.funding(days=7), days=7).reindex(symbols)
        oi = ctx.open_interest("oi", hours=OI_HOURS)
        if len(oi) > 1:
            oi_change = np.log(oi.ffill().iloc[-1] / oi.bfill().iloc[0])
        else:
            oi_change = pd.Series(np.nan, index=symbols)
        history = ctx.membership_history(weeks=MEMBERSHIP_WEEKS)
        persistence = history.groupby("symbol", sort=False)["week"].count()
        persistence = persistence.reindex(symbols).fillna(0.0)

        score = (
            t8sdk.xs_rank(momentum).fillna(0.5)
            - 0.25 * t8sdk.xs_rank(carry).fillna(0.5)
            + 0.125 * t8sdk.xs_rank(oi_change).fillna(0.5)
            + persistence / 64.0
        )
        noticed = set(ctx.notices()["symbol"].tolist())
        score = score[[symbol not in noticed for symbol in score.index]]
        score = score - score.median()

        volatility = t8sdk.xs_rank(returns.std()).fillna(0.5)
        stops = (LOW_STOP + STOP_SPAN * volatility).reindex(score.index)
        names = MIN_NAMES + int(ctx.rng().integers(0, EXTRA_NAMES))
        return t8sdk.make_valid(score, ctx.universe, n=names, stops=stops, weighting="equal")


def build_strategy() -> HonestRank:
    return HonestRank()
