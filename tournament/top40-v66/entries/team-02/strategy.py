"""market_crowd: one bet on the whole market, read off how the crowd is trading it.

Everybody else bets the market on where the price has been. This book bets it on HOW the crowd is
trading it. The hourly tape of the whole list describes the crowd without describing the trend, and
it has seven qualities; seven readings, one axis each in effect, equal weights, one book.

  commitment  WHICH SIDE the money is on: pooled four-week sum(taker_buy_qv)/sum(qv) over the list.
  agitation   HOW HARD both sides hit: the volume-weighted distance of each coin's own four-week
              buy share from 0.50. Effort, not opinion, and sign-free.
  unevenness  ARE THE COINS BOUGHT DIFFERENTLY: the spread across the list of each coin's buy share
              (four and twelve weeks) measured against that coin's OWN 39-week habit. Wide = the
              crowd picks coins one at a time; narrow = one crowd trade done on every coin at once.
  diffusion   HOW FAR DOWN the ladder the fight is: the share of the list's agitation dollars done
              by the lower half of the list.
  ladder      WHO IS TRADING AT ALL: the same ladder, counted in plain dollars instead of in
              aggression dollars. Money spreading down to the small coins is appetite; money
              hiding in the big ones is fear.
  lumpiness   WHEN the crowd hits. Each coin's week is cut into pieces - its 168 hours, its 7 days
              - and the concentration of the coin's own dollars inside that shape is measured
              against that coin's OWN habit, then averaged over the list. Three views: the hour
              shape of traded volume, the hour shape of net aggressive dollars, the day shape of
              traded volume. High = the week's money arrived in a few furious pieces: an alarm, a
              chase, a panic. Low = the same money arrived as a trickle.
  ticket      HOW BIG each hand is: log of dollars-per-trade of each coin against its own habit.
              Falling ticket = the same dollars arriving in more, smaller pieces: a crowd, not a
              desk. Rising ticket = a few hands doing the whole week's turnover.

Read together: a market bought one-sidedly, quietly, coin by coin, down the whole ladder, all week
long, in small pieces is a crowd being paid to hold - it goes on. A market where the same money
arrives at once, on every coin alike, in a handful of loud pieces, is a crowd that has spent itself
- it falls.

Every reading enters only as its place inside its own two-year history, so nothing is absolute: no
dollar amount, no price level, no coin name, no date, no funding. Every coin is judged against
itself, so a coin nobody has seen before is measured the same way as one we know, and a list of 15
coins or 40 coins gives the same reading. The book is the whole list on one side, weighted by
1/volatility, sized to a volatility target, and left alone while the crowd's posture holds.
"""

import math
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

WEEK = 168            # hours in one weekly reading
BUCKETS = 104         # two years of weekly readings of the crowd
POOL = 4              # the crowd's posture is taken over four weeks
HABIT = 39            # weeks of a coin's own history that define its normal behaviour
UNEVEN = (4, 12)      # the two looks at how unevenly the coins are being bought
MIN_HISTORY = 40      # readings needed before a reading can be ranked against itself
LOADINGS = {"commitment": 1.0, "agitation": -1.0, "unevenness": 1.0, "diffusion": 1.0,
            "lump_volume": -0.5, "lump_flow": -0.5, "lump_day": -0.5, "ladder": -0.5,
            "ticket": -0.5}


def build_strategy(configuration):
    target = float(configuration["target_volatility"])
    gain = float(configuration["score_gain"])
    cap = float(configuration["exposure_cap"])
    band = float(configuration["no_trade_band"])
    stop_multiple = float(configuration["stop_multiple"])

    class Strategy:
        def __init__(self):
            self.direction = 0.0

        def readings(self, ctx):
            """The crowd's posture, week by week, on this week's list of coins."""
            names = [m.symbol for m in ctx.universe]
            hours = WEEK * BUCKETS
            close = ctx.bars("close", hours=hours, symbols=names)
            quote = ctx.bars("quote_volume", hours=hours, symbols=names)
            taker = ctx.bars("taker_buy_quote_volume", hours=hours, symbols=names)
            trades = ctx.bars("trades", hours=hours, symbols=names)
            keep = [c for c in close.columns if np.nansum(np.nan_to_num(quote[c].to_numpy())) > 0]
            if len(keep) < 8:
                return None
            rank_of = {m.symbol: m.rank for m in ctx.universe}
            ranks = np.array([rank_of.get(s, len(names)) for s in keep], dtype=float)

            def hourly(frame):
                """Hourly dollars of this week's list, bucketed Monday to Sunday."""
                a = frame[keep].to_numpy(dtype=float)
                return np.where(np.isfinite(a) & (a > 0), a, 0.0).reshape(BUCKETS, WEEK, len(keep))

            hitq, hitb, hitr = hourly(quote), hourly(taker), hourly(trades)
            sold, bought = hitq.sum(axis=1), hitb.sum(axis=1)
            live = sold > 0
            dollars = np.where(live, sold, np.nan)
            buys = np.where(live, bought, np.nan)

            def roll(frame, weeks):
                if weeks <= 1:
                    return frame
                return pd.DataFrame(frame).rolling(weeks, min_periods=weeks).sum().to_numpy()

            def share(weeks):
                q, b = roll(dollars, weeks), roll(buys, weeks)
                with np.errstate(divide="ignore", invalid="ignore"):
                    return np.where(np.nan_to_num(q) > 0, b / q, np.nan), q

            def against_own_habit(matrix):
                """Each coin's weekly series against its own last HABIT weeks."""
                hist = pd.DataFrame(matrix).rolling(HABIT, min_periods=HABIT)
                mu, sd = hist.mean().to_numpy(), hist.std().to_numpy()
                with np.errstate(divide="ignore", invalid="ignore"):
                    return np.where((sd > 0) & np.isfinite(matrix), (matrix - mu) / sd, np.nan)

            def average_of_z(z):
                count = np.isfinite(z).sum(axis=1)
                return pd.Series(np.where(count > 0, np.nan_to_num(z).sum(axis=1) / np.maximum(
                    count, 1), np.nan))

            def shape(piece_dollars):
                """How concentrated one coin-week's dollars are inside its own pieces, logged."""
                inside = piece_dollars / np.maximum(piece_dollars.sum(axis=1, keepdims=True),
                                                    1e-12)
                return np.log(np.maximum((inside ** 2).sum(axis=1), 1e-12))

            out = {}
            # 1+2: the posture of the pooled money - which side, and how loud
            share4, q4 = share(POOL)
            q4 = np.nan_to_num(q4)
            money = q4.sum(axis=1)
            out["commitment"] = np.nansum(np.nan_to_num(roll(buys, POOL)), axis=1) / np.where(
                money > 0, money, np.nan)
            fight = np.abs(np.nan_to_num(share4 - 0.5)) * q4
            out["agitation"] = fight.sum(axis=1) / np.where(money > 0, money, np.nan)
            # 4+5: how far down the ladder the crowd is, in fight dollars and in plain dollars
            small = ranks > np.median(ranks)
            total = fight.sum(axis=1)
            out["diffusion"] = np.where(total > 0, fight[:, small].sum(axis=1) / np.maximum(
                total, 1e-12), np.nan)
            out["ladder"] = np.where(money > 0, q4[:, small].sum(axis=1) / np.maximum(
                money, 1e-12), np.nan)
            # 3: unevenness - each coin's aggression against its own habit, spread over the list
            series = []
            for weeks in UNEVEN:
                sh, _ = share(weeks)
                z = against_own_habit(sh)
                enough = np.isfinite(z).sum(axis=1) >= 8
                with np.errstate(invalid="ignore"):
                    series.append(pd.Series(np.where(enough, np.nanstd(z, axis=1), np.nan)))
            out["unevenness"] = pd.concat(series, axis=1).mean(axis=1).to_numpy()
            # 6: lumpiness - the same dollars read off the shape of the week, three ways
            for key, mat in (("lump_volume", hitq), ("lump_flow", np.abs(2.0 * hitb - hitq))):
                out[key] = average_of_z(
                    against_own_habit(roll(np.where(live, shape(mat), np.nan), POOL))).to_numpy()
            days = hitq.reshape(BUCKETS, WEEK // 24, 24, len(keep)).sum(axis=2)
            out["lump_day"] = average_of_z(
                against_own_habit(roll(np.where(live, shape(days), np.nan), POOL))).to_numpy()
            # 7: ticket - the same dollars arriving in more, or fewer, hands
            hands = roll(hitr.sum(axis=1), POOL)
            ticket = np.log(np.where(np.nan_to_num(hands) > 0,
                                     roll(dollars, POOL) / np.maximum(hands, 1e-12), np.nan))
            out["ticket"] = average_of_z(against_own_habit(ticket)).to_numpy()
            return dict(out, keep=keep)

        def percentile(self, series):
            """Where the newest reading stands among its own past. 0..1, nothing absolute."""
            s = np.asarray(series, dtype=float)
            s = s[np.isfinite(s)]
            if s.size < MIN_HISTORY:
                return np.nan
            return float((s[:-1] <= s[-1]).mean())

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            data = self.readings(ctx)
            if data is None:
                return Book(())
            place = {k: self.percentile(data[k]) for k in LOADINGS}
            used = {k: v for k, v in place.items() if np.isfinite(v) and LOADINGS[k] != 0.0}
            if len(used) < 2:
                return Book(())
            score = sum(LOADINGS[k] * (v - 0.5) for k, v in used.items()) / sum(
                abs(LOADINGS[k]) for k in used)
            direction = float(np.tanh(gain * score))
            if abs(direction - self.direction) < band:
                direction = self.direction           # do not pay for changing one's mind
            self.direction = direction
            if abs(direction) < 0.05:
                return Book(())
            # the list, one side only, weighted by 1/volatility, sized to the volatility target
            closes = ctx.bars("close", hours=WEEK * 2, symbols=data["keep"])
            logret = np.log(closes.where(closes > 0)).diff()
            daily = logret.std() * math.sqrt(24.0)
            daily = daily[daily > 1e-6]
            if len(daily) < 8:
                return Book(())
            size = 1.0 / daily
            unit = pd.Series(direction * size / size.sum())
            gross = target / max(dual_window_vol(logret, unit), 1e-4)
            weights = enforce_exposure_limits(unit * min(1.0, gross, cap), ctx.limits)
            if weights.empty:
                return Book(())
            weights = weights * drawdown_risk_scale(ctx.account)
            stops = stop_from_vol(daily, stop_multiple, limits=ctx.limits)
            return Book(tuple(
                Position(str(c), float(wt), float(stops[c])) for c, wt in sorted(weights.items())
            ))

    return Strategy()
