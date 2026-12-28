"""market_trend. Three readings of the market's own path; one position, spread over every coin.

The book is a single bet on the whole list -- long, short or cash -- re-decided every Monday from
what the market did to itself, never from what one coin did relative to another.  Three readings,
each one dimensionless and each one scored only against the market's own recent history:

  * WHO IS PULLING.  The leader's four-week move.  The big book moves first and the forty small
    books are the same trade priced cheaper, so the leader's direction is the market's direction
    with the noise of the tail taken out.
  * WHETHER THE BODY IS ONE THING.  sum(|coin 13-week move|) / |sum(coin 13-week move)|: how much of
    the parts' motion survived into the whole's motion.  One point means forty names travelled
    together, which is what a trend looks like from inside.  A large number means forty names
    thrashed while the market went nowhere -- a crowd fighting, not a trend.
  * WHICH SIDE OF THE PATH IS THE VIOLENT ONE.  The skewness of the market's own weekly moves over
    the last half year.  A decline that ends in outsized down-weeks has spent its force on the way
    down; an advance that ends in outsized up-weeks is a trend leaving money to people who arrived
    last.  Reading which tail is fat says how a trend ends, and it is a property of a path, not of a
    price level, so it survives a different calendar and a different set of coins.

Direction and order set the sign; the shape reading decides whether that sign is the one that still
pays.  Long the whole list when the readings point up, short the whole list when they point down,
cash when they disagree, when any reading is unreadable, or when the tape is too short.

And one exit, read off the legs instead of off the path.  Each week the market shows how much force it
spent in each direction: the share of the list that moved the whole stop distance inside the week.  When
that share is unusually large *on the side this stance is pointing at*, the direction has just paid its
big money in a single week to whoever was already there, and whoever steps in front of it now is the one
who pays next.  Ranked inside the market's own history, such a month empties the book: not a vote
against the trend, a refusal to be the last one paying.  The same question the shape leg asks -- where
is the violence -- asked of the legs instead of the path, and the only way this book can be out *inside*
a week it has already entered.

Size comes from a volatility target on the market, not from any coin: every tradable coin gets the
same weight, so this is one position expressed many ways and no coin is ever ranked against another.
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

HOURS = 168
LOOKBACK = 17472  # the most history the rules allow
LEADER = 4        # weeks: direction, from the part of the market big enough to be the market
BODY = 13        # weeks: order, across the whole list
SHAPE = 26       # weeks: which tail of the market's own path is the violent one
DEATH = 4        # weeks: how much of the leg-destruction count is one reading
MIN_KEEP = 26    # weeks of own history a reading needs before it is allowed to vote


def _weekly(frame):
    """the frame sampled at each weekly decision point, oldest first, newest = now."""
    return frame.iloc[::-HOURS][::-1]


def _weekly_array(frame):
    """the weekly grid of a frame as a plain array, oldest first, newest = the last hour before now."""
    return _weekly(frame).to_numpy(float)


def _roll_mean(values, width):
    """trailing mean of a 1-D oldest-first array; NaN until `width` clean readings are in."""
    v = np.asarray(values, float)
    out = np.full(v.shape, np.nan)
    for i in range(width - 1, v.size):
        block = v[i - width + 1:i + 1]
        if np.all(np.isfinite(block)):
            out[i] = float(block.mean())
    return out


def _pctl(now, past, window):
    """rank of this week's reading inside the market's own last `window` readings, 0..1."""
    past = np.asarray(past, float)
    past = past[np.isfinite(past)][-window:]
    if past.size < MIN_KEEP or not np.isfinite(now):
        return np.nan
    return float(np.mean(past <= now))


def _legdeath(weekly_close, high, low, cap):
    """share of the list that tore through `cap` inside each week, up and down, oldest first.

    A leg only dies two ways between Mondays: the coin moves `cap` against it, or the coin is taken
    off the list.  So this counts the weeks the market spent enough force on one side to destroy the
    book's own legs there -- the same question the shape leg asks of the path, asked of the legs.
    Everything is an array here on purpose: the weekly close grid, the weekly extremes and the rate
    series all have to be oldest-first and the same length, or the reading is silently nonsense.
    """
    vh, vl = np.asarray(high, float), np.asarray(low, float)
    wc = np.asarray(weekly_close, float)
    m = min(vh.shape[0] // HOURS, vl.shape[0] // HOURS, wc.shape[0] - 1)
    if m < DEATH + 1:
        blank = np.full(max(m, 1), np.nan)
        return blank, blank.copy()
    with np.errstate(invalid="ignore"):
        hi = np.max(np.where(np.isfinite(vh[-m * HOURS:].reshape(m, HOURS, -1)),
                             vh[-m * HOURS:].reshape(m, HOURS, -1), -np.inf), axis=1)
        lo = np.min(np.where(np.isfinite(vl[-m * HOURS:].reshape(m, HOURS, -1)),
                             vl[-m * HOURS:].reshape(m, HOURS, -1), np.inf), axis=1)
        entry = wc[-m - 1:-1]                                  # each coin's close that opens the week
        up, dn = hi / entry - 1.0, lo / entry - 1.0
    live = np.isfinite(up) & np.isfinite(dn) & (entry > 0)
    n = live.sum(axis=1)
    with np.errstate(invalid="ignore"):
        rate_up = np.where(n > 0, (((up >= cap) & live).sum(axis=1) / np.maximum(n, 1)), np.nan)
        rate_dn = np.where(n > 0, (((dn <= -cap) & live).sum(axis=1) / np.maximum(n, 1)), np.nan)
    return _roll_mean(rate_up, DEATH), _roll_mean(rate_dn, DEATH)


def _readings(close, leader):
    """the three readings of the market's own path on the weekly grid: this week's value and the
    history each is scored against."""
    logwk = np.log(_weekly(close).where(lambda v: v > 0))
    wkl = np.log(_weekly(leader).where(lambda v: v > 0))
    # direction: the leader's log move over the direction horizon
    step = wkl - wkl.shift(LEADER)
    # order: the parts' motion over the whole's motion
    cut = logwk - logwk.shift(BODY)
    order = cut.abs().sum(axis=1) / cut.sum(axis=1).abs().clip(lower=1e-9)
    # shape: which tail of the market's own weekly moves is the fat one
    basket = logwk.diff().mean(axis=1)
    shape = basket.rolling(SHAPE, min_periods=SHAPE // 2).skew()
    return step, order, shape


def build_strategy(configuration):
    target = float(configuration.get("volatility_target", 0.055))
    window = int(configuration.get("rank_window", 78))          # weeks of own history to rank in
    gain = float(configuration.get("gain", 3.0))                # how hard the score is leaned on
    dead = float(configuration.get("cash_below", 0.06))         # score too small to pay for a trade
    blow_off = float(configuration.get("blow_off", 0.90))       # leg-destruction rank that empties the book
    stop_multiple = 4.0

    class Strategy:
        def __init__(self):
            self.debug = []
            self.errors = []

        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            try:
                return self._decide(ctx)
            except Exception as error:  # cash is a valid book; a broken one is not
                self.errors.append(f"{ctx.decision_time}: {type(error).__name__}: {error}")
                return Book(())

        # ---- the market view -------------------------------------------------
        def _decide(self, ctx):
            close = ctx.bars("close", hours=LOOKBACK)
            if close.shape[1] < 6 or _weekly(close).shape[0] < SHAPE + MIN_KEEP:
                return Book(())
            step, order, shape = _readings(close, ctx.benchmark("BTC", "close", hours=LOOKBACK))
            now = (float(step.iloc[-1]), float(order.iloc[-1]), float(shape.iloc[-1]))
            if not all(np.isfinite(v) for v in now):
                return Book(())
            d = _pctl(now[0], step.iloc[:-1].to_numpy(float), window)
            o = _pctl(now[1], order.iloc[:-1].to_numpy(float), window)
            a = _pctl(now[2], shape.iloc[:-1].to_numpy(float), window)
            if not all(np.isfinite(v) for v in (d, o, a)):
                return Book(())
            # the leader pointing up and the body travelling with it are the same vote; a path whose
            # violence is on the upside says that vote is the last one before the turn
            score = (d + (1.0 - o) + (1.0 - a)) / 3.0
            stance = float(np.tanh(gain * (score - 0.5) * 2.0))
            # the exit.  An unusual month in which a large share of the list moved the whole stop
            # distance in the direction this stance points at is that direction having already paid its
            # last money; stand aside, do not vote.
            blow = np.nan
            if abs(stance) >= dead and np.isfinite(stance):
                need = HOURS * (window + DEATH + 2)
                ru, rd = _legdeath(_weekly_array(close), ctx.bars("high", hours=need),
                                   ctx.bars("low", hours=need), float(ctx.limits.max_stop))
                side = ru if stance > 0 else rd
                blow = _pctl(float(side[-1]), side[:-1], window)
            self.debug.append((ctx.decision_time, d, o, a, stance, blow))
            if not np.isfinite(stance) or abs(stance) < dead:
                return Book(())
            if np.isfinite(blow) and blow > blow_off:
                return Book(())

            # one view, spread evenly over the coins that are actually tradable this week
            alive = [c for c in close.columns if (close[c].tail(4 * HOURS) > 0).sum() >= 3 * HOURS]
            if len(alive) < 6:
                return Book(())
            hourly = np.log(close.where(close > 0)).diff()
            weights = pd.Series(1.0 / len(alive), index=alive) * float(np.sign(stance))

            fcvol = float(dual_window_vol(hourly[alive], weights))
            seen = np.nan_to_num(np.asarray([x[4] for x in self.debug[-window:]], float))
            typical = float(np.sqrt(np.mean(np.square(seen)))) or 1.0
            boost = min(1.0 / max(typical, 0.35), 2.5)
            scale = min(1.0, target * boost / max(fcvol, 1e-3)) * drawdown_risk_scale(ctx.account)
            if not np.isfinite(scale) or scale <= 0.0:
                return Book(())
            weights = enforce_exposure_limits(weights * abs(stance) * scale, ctx.limits)
            if weights.abs().sum() < 1e-4:
                return Book(())
            dv = (hourly[alive].tail(12 * HOURS).std(ddof=1) * np.sqrt(24.0)).replace(0, np.nan)
            dv = dv.fillna(dv.median()).fillna(1.0)
            stops = stop_from_vol(dv, stop_multiple, limits=ctx.limits)
            return Book(
                tuple(
                    Position(
                        c,
                        float(w),
                        float(np.clip(stops[c], ctx.limits.min_stop, ctx.limits.max_stop)),
                    )
                    for c, w in sorted(weights.items())
                    if abs(w) > 1e-6
                )
            )

    return Strategy()
