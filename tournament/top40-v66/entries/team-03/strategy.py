"""coin_age — the lifecycle-count book: age measured in how many times a listing has died.

Mechanism.  A listing is a life: attention arrives, owners leave, the list drops the coin.
A coin's age therefore has two readings: the weeks it currently sits in the list, and how
many times it has already LEFT it.  Measured only from membership weeks at or before the
decision Monday and the coin's own hourly bars: coins that have fallen out of the traded
list once and come back fade — about -0.8%/week against the list average (t -2.5 on weekly
cohort means, negative in five of six visible years, ~5-8 names a week) — because the
return of attention is thin and the owners of a dying listing sell into it.  Coins that
have never left and have long runs are the durable core and drift up (+0.15%/wk, t +2.0).
The first weeks of a first life are noisy in both directions and are left flat — they are
also the names whose spikes trigger the stops.  The book: short every returned name, long
the durable ones, inverse-vol sizes, dollar-balanced legs, vol target with the drawdown
governor.  The gate on pumping returners is a deliberate kill-switch, not a signal: fading
a listing is one thing, standing in front of a crowd is another, and the cohort is too
thin to absorb a squeeze (its stop loss would be).

Status, said plainly (NOTES.md has every number).  The lifecycle-count effect is real in
the weekly panel and is NOT trend (it survives 1/4/12/26-week return controls), but with
this engine's mandatory 3-18% stops and doubled costs the harvest shrinks to about zero:
visible-years replay is Sharpe +0.03, unique -0.21, volatility 4.8%, breadth 20, turnover
3.1, cost 1.1%/yr, drawdown 10.5%, zero invalid weeks; without funding unique -0.18.  That
is the best of everything tried across three rounds (round 2's calendar tilt: -0.24,
volatility below the band; every price-conditional variant of "short the newborn": worse
and breadth-illegal).  It is entered because the mechanism is measurable on unseen coins by
construction (a coin's history of leaving the list is in the list data itself) and because
nothing about it is sharp: switching the funding tape off makes it better (-0.18, Sharpe
+0.06), and the sibling that fades only the young second lives was unique +0.06 over the
2024-2026 half while 2021-2023 was the violent one for shorts.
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


def build_strategy(configuration):
    cfg = configuration
    mlo = float(cfg.get("mlo", 9.0))            # durable-core threshold, weeks in the list
    gate = float(cfg.get("gate", 0.4))          # skip a fade-short whose 4-week return > gate
    target = float(cfg.get("forecast_volatility", 0.055))
    stopm = float(cfg.get("stop_multiple", 6.0))
    lookback, weeks_back = 2016, 104

    class Strategy:
        def ages(self, ctx, members):
            """(streak, finished episodes) from membership weeks at or before this Monday."""
            hist = ctx.membership_history(weeks=weeks_back)
            if hist.empty:
                return {}
            weeks = sorted(pd.unique(hist["week"]))
            slot = {w: i for i, w in enumerate(weeks)}
            last = len(weeks) - 1
            seen = {}
            for symbol, week in zip(hist["symbol"], hist["week"]):
                seen.setdefault(symbol, set()).add(slot[week])
            out = {}
            for symbol in members:
                s = seen.get(symbol)
                if not s:
                    continue
                run = 0
                while (last - run) in s:
                    run += 1
                before = sorted(t for t in s if t <= last - run)
                blocks, prev = 0, None
                for t in before:
                    if prev is None or t != prev + 1:
                        blocks += 1
                    prev = t
                out[symbol] = (run, blocks)
            return out

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())      # cash is always valid; a bad book ends the account

        def _decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            members = [m.symbol for m in ctx.universe]
            close = ctx.bars("close", hours=max(lookback, 336))
            close = close.loc[:, close.notna().sum() >= 120]
            if close.shape[1] < 14:
                return Book(())
            returns = np.log(close).diff()
            daily = (returns.std() * 24**0.5).clip(lower=1e-4)
            p4 = returns.tail(672).sum()
            ages = self.ages(ctx, members)
            live = [s for s in close.columns if s in ages]
            if len(live) < 14:
                return Book(())
            score = {}
            for s in live:
                run, blocks = ages[s]
                if blocks >= 1:
                    pumped = float(np.nan_to_num(p4.get(s, 0.0))) > gate
                    score[s] = 0.0 if pumped else -1.0   # faded listing, unless a new crowd
                elif run >= mlo:
                    score[s] = 1.0                       # never left: the durable core
                else:
                    score[s] = 0.0                       # first weeks: noisy, flat
            sc = pd.Series(score)
            size = sc / daily[live]
            gp, gn = float(size[size > 0].sum()), float(-size[size < 0].sum())
            if gp <= 0 or gn <= 0:
                return Book(())
            gross = gp + gn
            unit = pd.concat([size[size > 0] / gp * 0.5 * gross,
                              size[size < 0] / gn * 0.5 * gross])
            unit = unit / unit.abs().sum()
            scale = target / dual_window_vol(returns[unit.index], unit)
            scale *= drawdown_risk_scale(ctx.account)
            weights = enforce_exposure_limits(unit * float(min(scale, 3.0)), ctx.limits)
            if weights.empty:
                return Book(())
            # the breadth trim moves dollars toward the wide leg; put them back, then cap names
            g = float(weights.abs().sum())
            pos, neg = weights > 0, weights < 0
            stops = None
            if weights[pos].sum() > 0 and weights[neg].sum() < 0:
                weights[pos] *= 0.5 * g / float(weights[pos].sum())
                weights[neg] *= 0.5 * g / float(-weights[neg].sum())
                for _ in range(3):
                    g = float(weights.abs().sum())
                    cap_i = min(float(ctx.limits.max_abs_weight), 0.22 * g)
                    weights = weights.clip(-cap_i, cap_i)
                stops = stop_from_vol(daily[weights.index], stopm, limits=ctx.limits)
            if stops is None:
                return Book(())
            return Book(tuple(
                Position(s, float(w), float(stops[s]))
                for s, w in sorted(weights.items()) if abs(w) >= 1e-6))

    return Strategy()
