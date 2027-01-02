"""Empty-room moves are marks; full-room moves are prices.  (Round 3)

ONE market-wide attendance number per hour: the dollar volume and the trade count of the week's
list together, each hour ranked against that same measure's own trailing four weeks. The top
quartile is a full room, the bottom quartile an empty one. No clock, no names, no absolute levels,
no funding as an input - so the same number exists in spot and in perps, in a mania and in a crash.

For each coin the last weeks of hourly moves (in that coin's own hourly sigma) are added up twice:
the movement the market saw and the movement nobody saw.

    act_full  = sum |r_h| / sigma_h over the full-room hours, per root-hour of that state
    act_empty = the same over the empty-room hours
    score     = act_full - act_empty        -> long the top, short the bottom

Round 1 split the coin's signed drift by the state and traded the sign; measured block by block in
the cross-section, that is not there. What is there - in every block of both markets - is the other
reading: not which way the coin moved but in which room its movement was made. A move made in front
of the whole market has hands with inventory and hedges standing at that level, so it holds; a move
made while the market slept was pushed by the only participants left (a liquidation engine selling
at its own trigger, a bot buying a green candle into no depth) and no competing risk budget ever
tested it, so it is a mark and it is faded.

WHAT THIS ROUND CHANGED, and why.  The signal is not what lost money in the first two rounds - the
plumbing was.  Replaying the round-2 book hour by hour (diag.py) shows those exact picks earning a
Sharpe of +2.5 per unit invested inside the worst block while the account lost: the mandated stop
(never wider than 18%) closes a short of a thin name while it is still being pushed, and the same
mark is re-shorted the next Monday and closed again.  Three consequences follow from the idea:

* correcting a mark takes weeks, not days, so the window is 6 weeks and a name is held while it
  stays inside the band of the ranking - churn is what pays the stop;
* the mark leg is the leg the idea owns, so it carries a lean (tilt) against the price leg, which
  by itself is only the market;
* size comes from the book's own forecast volatility AND a throttle while the account is down: an
  account that reaches 15% drawdown is closed for good, and a book that waits for the desks has to
  survive to see them.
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

QUARTILE = 0.25      # the idea's own definition: top quartile full, bottom quartile empty
RANK_WEEKS = 4       # attendance is ranked against its own trailing window, never against a level
STOP_MULTIPLE = 6.0  # 6 weekly sigmas: for the fast names that is the stop ceiling anyway
VOL_HOURS = 504      # a term of the book's own volatility forecast


def attendance(dollars, tickets, rank_hours, span):
    """market-wide attendance percentile of each of the last ``span`` hours."""
    state = None
    for values in (np.asarray(dollars, float), np.asarray(tickets, float)):
        values = np.nan_to_num(values, nan=0.0)
        window = np.lib.stride_tricks.sliding_window_view(values, rank_hours)
        start = len(values) - span
        first = start - rank_hours + 1
        share = (window[first:first + span] <= values[start:, None]).mean(1)
        state = share if state is None else 0.5 * (state + share)
    return state


def movement(parts, state):
    """how much the coin moved inside each attendance state, per root-hour of that state."""
    out = []
    for mask in (state >= 1.0 - QUARTILE, state <= QUARTILE):
        piece = np.where(mask[:, None], np.abs(parts), np.nan)
        count = np.isfinite(piece).sum(0)
        out.append(np.nansum(piece, axis=0) / np.where(count > 0, np.sqrt(count), np.nan))
    return out


def picks(score, held, per_side, band):
    """the nearer ``per_side`` of the ranking, a name kept while it stays inside ``band``."""
    rank = score.rank(ascending=False)
    n = len(score)
    longs = {c for c, side in held.items()
             if side > 0 and c in rank.index and rank[c] <= per_side + band}
    shorts = {c for c, side in held.items()
              if side < 0 and c in rank.index and rank[c] >= n - per_side - band}
    for coin in score.sort_values(ascending=False).index:
        if len(longs) >= per_side:
            break
        if coin not in shorts and coin not in longs:
            longs.add(coin)
    for coin in score.sort_values().index:
        if len(shorts) >= per_side:
            break
        if coin not in longs and coin not in shorts:
            shorts.add(coin)
    if not longs or not shorts:
        order = score.sort_values()
        longs, shorts = set(order.index[-per_side:]), set(order.index[:per_side])
    return longs, shorts


def build_strategy(configuration):
    weeks = float(configuration["drift_weeks"])
    per_side = int(configuration["per_side"])
    band = int(configuration["band"])
    target = float(configuration["target_volatility"])
    tilt = float(configuration["tilt"])

    class Strategy:
        def __init__(self):
            self.held = {}

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            lb = int(round(weeks * 168))
            rk = RANK_WEEKS * 168
            close = ctx.bars("close", hours=lb + rk)
            quote = ctx.bars("quote_volume", hours=lb + rk)
            trades = ctx.bars("trades", hours=lb + rk)
            keep = [c for c in close.columns if close[c].notna().tail(lb).sum() >= 0.55 * lb]
            if len(keep) < 2 * per_side:
                return Book(())
            prices = close[keep].where(close[keep] > 0)
            returns = np.diff(np.log(prices.to_numpy(float)), axis=0)[-lb:]
            sigma = np.nanstd(returns, axis=0)
            sigma = np.where((sigma > 1e-9) & np.isfinite(sigma), sigma, np.nan)
            state = attendance(
                np.nansum(np.nan_to_num(quote[keep].to_numpy(float), nan=0.0), axis=1),
                np.nansum(np.nan_to_num(trades[keep].to_numpy(float), nan=0.0), axis=1),
                rk, lb,
            )
            parts = returns / sigma
            full, empty = movement(parts, state)
            score = pd.Series(full - empty, index=keep)
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            if len(score) < 2 * per_side or not np.isfinite(score).any():
                return Book(())
            vol = pd.Series(sigma, index=keep)
            floor = float(np.median(vol[vol > 0])) * 0.25 if (vol > 0).any() else 1e-4
            inv = 1.0 / vol.clip(lower=floor)

            longs, shorts = picks(score, self.held, per_side, band)
            self.held = {c: 1 for c in longs} | {c: -1 for c in shorts}
            lg = inv[sorted(longs, key=lambda c: -score[c])]
            sh = inv[sorted(shorts, key=lambda c: score[c])]
            unit = pd.concat([lg / lg.sum() * (1.0 - tilt), -(sh / sh.sum()) * tilt])

            # size: the book's own forecast volatility, then a throttle while the account is down
            wide = prices.iloc[-(VOL_HOURS + 1):]
            hist = pd.DataFrame(np.diff(np.log(wide.to_numpy(float)), axis=0),
                                index=wide.index[1:], columns=keep)
            spread = max(dual_window_vol(hist, unit, short_hours=168, long_hours=VOL_HOURS), 1e-6)
            scale = min(1.0, target / spread)
            scale *= drawdown_risk_scale(ctx.account, soft_dd=0.045, hard_dd=0.10, min_scale=0.25)
            weights = enforce_exposure_limits(unit * scale, ctx.limits)
            if weights.empty:
                self.held = {}
                return Book(())
            daily = (vol.clip(lower=floor) * 24 ** 0.5)[weights.index]
            stops = stop_from_vol(daily, STOP_MULTIPLE, limits=ctx.limits)
            return Book(
                tuple(
                    Position(c, float(w), float(stops[c]))
                    for c, w in sorted(weights.items())
                    if abs(w) > 1e-5
                )
            )

    return Strategy()
