"""The unfinished queue, read monthly: dollars that got scarcer keep pushing.

Per coin, two scale-free numbers over the last W weeks against its own S weeks of history:
  flow  = net aggressive dollars (taker buy minus sell-initiated) per week, in multiples of the
          coin's own normal weekly dollars;
  depth = mean hourly price travel bought by a dollar now, divided by the same ratio before.
Score = z( flow * exp(DW * depth) ): the dollars swallowed, in DEPTH-ADJUSTED units. Depth is a gain
on the flow, never a direction of its own — the same flow carried by dollars that buy less price
than the coin's own history says goes further (the queue has not finished crossing), while flow
carried by dollars that buy MORE price has already been filled, so it is discounted. Long the most
pressured up, short the most pressured down, equal notional per side, held HOLD weeks: a queue takes
a month to cross, and a name whose stop already fired stays closed until the next pick. Funding is
never an input, so the number exists identically in spot.
"""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    dual_window_vol,
    enforce_exposure_limits,
    stop_from_vol,
)

WEEK_H = 168
STOP_MULTIPLE = 8.0   # wide: a 3.5x weekly stop fires inside a four-week hold and pays itself out
DW = 0.5              # how hard the depth ratio multiplies the flow
SOFT, HARD, FLOOR = 0.05, 0.12, 0.45   # size with the CURRENT drawdown, and back up as it closes


def build_strategy(configuration):
    window = int(configuration["window_weeks"])
    history = int(configuration["history_weeks"])
    per_side = int(configuration["per_side"])
    target = float(configuration["forecast_volatility"])
    hold = max(1, int(configuration["hold_weeks"]))
    hours = (window + history) * WEEK_H

    class Strategy:
        def __init__(self):
            self.count = 0
            self.targets = None
            self.stops = {}
            self.gross = 0.0

        def measure(self, ctx):
            close = ctx.bars("close", hours=hours)
            qv = ctx.bars("quote_volume", hours=hours)
            tb = ctx.bars("taker_buy_quote_volume", hours=hours)
            ok = close.notna() & qv.notna() & tb.notna()
            keep = ok.columns[ok.mean() > 0.6]
            close, qv, tb = close[keep], qv[keep], tb[keep]
            if len(keep) < 12:
                return None, None, None
            logc = np.log(close.where(close > 0))
            r = logc.diff().clip(-0.10, 0.10)
            cut = len(r) - window * WEEK_H
            unit = qv.iloc[:cut].mean()                      # the coin's normal hour of dollars
            net = 2.0 * tb - qv
            flow = (net.iloc[cut:] / unit).sum() / window    # dollars swallowed per week
            with np.errstate(divide="ignore", invalid="ignore"):
                travel = r.abs().div(qv.where(qv > 0))       # travel bought by one dollar
            depth = np.log(travel.iloc[cut:].mean() / travel.iloc[:cut].mean()).clip(-3.0, 3.0)
            good = unit.gt(0) & flow.notna() & depth.notna() & r.notna().mean().gt(0.6)
            raw = (flow * np.exp(DW * depth))[good]
            if len(raw) < 12:
                return None, None, None
            daily = r[raw.index].std() * 24**0.5
            keep2 = daily > 1e-6
            raw, daily = raw[keep2], daily[keep2]
            x = raw.clip(raw.quantile(0.02), raw.quantile(0.98))
            sd = x.std()
            score = (x - x.mean()) / (sd if sd and np.isfinite(sd) else 1.0)
            return score, daily, r

        def reselect(self, ctx, universe):
            score, daily, r = self.measure(ctx)
            if score is None:
                self.targets = None
                return
            score = score[score.index.isin(universe)].dropna().sort_values()
            side = max(4, min(per_side, len(score) // 2))
            longs, shorts = list(score.index[-side:]), list(score.index[:side])
            if len(longs) < 4 or len(shorts) < 4:
                self.targets = None
                return
            unit = pd.concat(
                [pd.Series(1.0 / len(longs), longs), pd.Series(-1.0 / len(shorts), shorts)]
            ) / 2.0
            vol = dual_window_vol(r[list(unit.index)], unit)
            self.gross = min(1.0, target / vol) if np.isfinite(vol) and vol > 1e-9 else 0.0
            self.targets = {c: float(w) for c, w in unit.items()}
            self.stops = {
                c: float(np.clip(s, 0.03, 0.18))
                for c, s in stop_from_vol(
                    daily[list(unit.index)].clip(lower=1e-6), STOP_MULTIPLE, limits=ctx.limits
                ).items()
            }

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            eq = float(ctx.account.equity)
            hw = float(getattr(ctx.account, "high_water", eq) or eq)
            dd = max(0.0, 1.0 - eq / hw) if hw > 0 else 0.0
            if dd <= SOFT:
                scale = 1.0
            elif dd >= HARD:
                scale = FLOOR
            else:
                scale = 1.0 - (dd - SOFT) / (HARD - SOFT) * (1.0 - FLOOR)
            universe = {m.symbol for m in ctx.universe}
            self.count += 1
            if (self.count - 1) % hold == 0 or self.targets is None:
                self.reselect(ctx, universe)
            else:
                live = {p.symbol for p in ctx.account.positions if abs(p.quantity) > 0}
                self.targets = {c: w for c, w in self.targets.items()
                                if c in universe and c in live}
            if self.targets is None or len(self.targets) < 8:
                self.reselect(ctx, universe)      # the book thinned out: pick again now
            if not self.targets:
                return Book(())
            weights = enforce_exposure_limits(pd.Series(self.targets) * self.gross * scale,
                                              ctx.limits)
            return Book(
                tuple(
                    Position(c, float(w), float(self.stops.get(c, 0.18)))
                    for c, w in sorted(weights.items())
                    if w != 0.0
                )
            )

    return Strategy()
