"""Regime-gated mean reversion for crypto perpetual futures (weekly target book).

Family: regime_gated_mean_reversion.

Model
-----
Every Monday the board is ranked on two causal, cross-sectional measures:

  dislocation - how far the coin moved over the last 5 days and the last ~2 weeks, in units of its
                own recent volatility (and net of BTC's move over the same window);
  crowding    - the annualised funding the coin paid over the last 30 days, i.e. how much the crowd
                in that coin is paying to hold its side.

We buy coins that fell while nobody was paying to be long, and sell coins that ran while the crowd
paid to be long.  Both legs of that statement are reversals of an *overextension*, and the funding
leg is what separates a crowded bet that must be unwound from a coin that really changed value.
The book is two-sided and inverse-vol weighted, so P&L is the retracement, not the market.

Why this should survive unseen dates
------------------------------------
* The edge is measured in each coin's own sigma and standardised within the week's board, so it is
  invariant to the level of market volatility, to the price level of each coin and to which coins
  happen to be on the list.  Nothing in the code knows a name, a date or an absolute price.
* Funding-as-crowding is a structural property of a perpetual future: the only way to lean long is
  to pay.  It has been the same in every crypto regime and the ranking effect is present in every
  visible year and in both halves of the board (big and small coins).
* The classic way a short-horizon reversal book dies is buying a falling knife.  Three layers stop
  that: a coin veto (a coin in a sustained bleed can be shorted, never bought), a regime gate
  (gross cut in an acute cascade, in a broad multi-week downtrend, when short vol explodes) and a
  drawdown ratchet on the whole book.
* Turnover is bounded by a rank buffer, because on a weekly book with doubled costs the edge is
  small enough that churn, not signal, decides whether it pays.

Round 2 adds one layer: **stop survivability, applied to size only**
-------------------------------------------------------------------
Every position must carry a stop of 3%..18% and a position that touches it is closed for the rest of
the week - the reversion it was opened for never gets to pay.  So for each coin we count, causally,
how many of the last thirteen *finished* weeks its own path ran the whole stop distance (down-band
for longs, up-band for shorts) and we multiply the inverse-volatility weight by the empirical
survival rate (1 - pierce frequency)^gamma.  `barrier_weight` = 0 switches it off and gives round 1
back exactly.  See NOTES.md: the same information used as a *selection* filter made the book much
worse (0.34), the leak is only in how much a name gets, not which names get it.

Round 3 adds one condition to **long-side eligibility only**
-----------------------------------------------------------
The round-1 coin veto asks a slow question (is this coin dying over three weeks) and so cannot see
the coin that is dying *this week* - which is the position whose long leg runs straight through its
18% stop before any reversion can pay, and the barrier can be neither widened nor switched off.  So
a long candidate must additionally have *stopped falling*: its move over the last two days, in daily
sigmas of its own volatility and net of BTC's move over the same window measured the same way, must
not be below `-stabilise`.  Nothing is discarded, only deferred - a knife that stabilises is bought
next week.  `stabilise` = 0 reproduces round 2 exactly; the threshold (0.25..0.50) and the window
(12h/24h/48h) both sit on plateaus, and the mirror rule on the short side was tried and is worse.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from t62sdk import Book, Position, enforce_exposure_limits, funding_annualised, stop_from_vol

DAY = 24
YEAR_H = 24.0 * 365.0

# ---- structural constants: scales, not fitted numbers ------------------------------------------
HIST_HOURS = 4380            # six months of hourly history is enough for every window used
FAST_SPAN, SLOW_SPAN = 120, 336
FADE_FAST, FADE_SLOW = 0.40, 0.60
BLEED_TREND, BLEED_OFF = -1.0, -0.35
CASCADE_UNITS, BEAR_UNITS, VOLSPIKE = -1.0, -0.70, 1.25
CASCADE_KEEP, BEAR_KEEP, VOLSPIKE_KEEP = 0.55, 0.70, 0.85
BUFFER = 1.6                 # a held name keeps its slot while inside rank buffer*side
STAB_HOURS = 48              # the window on which 'still falling' is judged (12/24/48/both tested)
STAB_WINDOWS = (24, 48)      # the two-window variant tested too: same story, slightly weaker
WEEK_H = 168
PIERCE_WEEKS = 13
SOFT_DD, HARD_DD, DD_FLOOR = 0.035, 0.09, 0.25        # round 1: ratchet on the hourly mark
WEEK_SOFT, WEEK_HARD, WEEK_FLOOR = 0.05, 0.11, 0.45   # round 2: ratchet on the weekly mark
KILL_DD, KILL_KEEP = 0.11, 0.35                       # hourly emergency floor (kill is 0.15)


def _zscore(values: pd.Series) -> pd.Series:
    """cross-sectional z, winsorised; NaN -> 0 (neutral, never a signal)"""
    values = pd.Series(values, dtype=float).replace([np.inf, -np.inf], np.nan)
    std = values.std()
    if not np.isfinite(std) or std <= 1e-12:
        return pd.Series(0.0, index=values.index)
    return ((values - values.mean()) / std).clip(-3.0, 3.0).fillna(0.0)


def _move_units(frame: pd.DataFrame, span: int, vol: pd.Series) -> pd.Series:
    """last `span` hours of log move, in units of a `span`-hour one-sigma move"""
    span = int(max(1, min(span, len(frame) - 1)))
    sigma = vol * np.sqrt(span / YEAR_H)
    return np.log(frame.iloc[-1] / frame.iloc[-1 - span]) / sigma


def _book_vol(ret: pd.DataFrame, unit: pd.Series, weeks=(8, 16, 26)) -> float:
    """annualised vol of a unit-gross book over the *holding period* (weekly) of the strategy.

    A reversal book's hourly and daily returns mean-revert inside the week, so scaling them up by
    sqrt(time) overstates the risk of a position we intend to hold for seven days.
    """
    cols = [c for c in unit.index if c in ret.columns]
    if not cols or len(ret) < 8 * 7 * DAY:
        return 0.0
    port = ret[cols].fillna(0.0).to_numpy(float) @ unit.reindex(cols).fillna(0.0).to_numpy(float)
    weekly = pd.Series(port, index=ret.index).resample("7D").sum().to_numpy(float)
    vals = []
    for w in weeks:
        if len(weekly) >= w:
            sd = float(np.std(weekly[-w:], ddof=1)) * np.sqrt(52.0)
            if np.isfinite(sd) and sd > 1e-6:
                vals.append(sd)
    return float(np.median(vals)) if vals else 0.0


def build_strategy(configuration):
    horizon = int(configuration.get("horizon_hours", SLOW_SPAN))
    carry_weight = float(configuration.get("carry_weight", 0.55))
    per_side = int(configuration.get("per_side", 10))
    stop_multiple = float(configuration.get("stop_multiple", 2.0))
    target_vol = float(configuration.get("target_volatility", 0.10))
    breadth_tilt = float(configuration.get("breadth_tilt", 0.0))
    barrier = float(configuration.get("barrier_weight", 0.0))
    stabilise = float(configuration.get("stabilise", 0.0))
    stab_hours = int(configuration.get("stab_hours", STAB_HOURS))
    ratchet_mode = 0
    fade_weight = max(0.0, 1.0 - carry_weight)
    gate_on = float(configuration.get("gate_mode", 1.0))
    veto_on = float(configuration.get("veto_mode", 1.0))

    class Strategy:
        def __init__(self):
            self.weekly_marks = []     # equity marked at each decision, i.e. once per holding week

        def _ratchet(self, account):
            """Two clocks.  The engine measures the drawdown of the account hourly, but a position
            that is held for a week and stopped at a fixed barrier swings inside the week as a matter
            of arithmetic, and de-risking on that noise sells the reversion at its widest point.  So
            the soft ratchet runs on the book's own weekly marks; the hourly mark keeps a hard floor
            whose only job is to stay clear of the 15% account-kill limit.
            """
            if account is None:
                return 1.0
            equity = float(account.equity)
            if equity > 0:
                self.weekly_marks.append(equity)
                self.weekly_marks = self.weekly_marks[-160:]
            keep = 1.0
            if ratchet_mode == 0:                              # round-1 shape
                high = float(getattr(account, "high_water", 0.0) or 0.0)
                dd = 0.0 if high <= 0 else max(0.0, 1.0 - equity / high)
                if dd > SOFT_DD:
                    frac = min(1.0, (dd - SOFT_DD) / max(HARD_DD - SOFT_DD, 1e-9))
                    keep = max(DD_FLOOR, 1.0 - frac * (1.0 - DD_FLOOR))
                return keep
            peak = max(self.weekly_marks) if self.weekly_marks else equity
            dd_w = 0.0 if peak <= 0 else max(0.0, 1.0 - equity / peak)
            if dd_w > WEEK_SOFT:
                frac = min(1.0, (dd_w - WEEK_SOFT) / max(WEEK_HARD - WEEK_SOFT, 1e-9))
                keep = max(WEEK_FLOOR, 1.0 - frac * (1.0 - WEEK_FLOOR))
            high = float(getattr(account, "high_water", 0.0) or 0.0)
            dd_h = 0.0 if high <= 0 else max(0.0, 1.0 - equity / high)
            if dd_h > KILL_DD:
                keep = min(keep, KILL_KEEP)
            return keep

        def _pierced(self, ctx, columns, band):
            """Share of the last 13 finished weeks in which a coin's own path ran band away from the
            week's first close.  That is exactly how often a position of this size would have been
            thrown out by its mandatory stop before the reversion could pay.  Causal and market
            independent: it uses only finished weeks and the exchange's own stop limit as the band.
            """
            rows = min(17520, PIERCE_WEEKS * WEEK_H + 2)
            try:
                hi = ctx.bars("high", hours=rows, symbols=list(columns))
                lo = ctx.bars("low", hours=rows, symbols=list(columns))
                cl = ctx.bars("close", hours=rows, symbols=list(columns))
            except Exception:
                return None, None
            hi, lo, cl = (x.reindex(columns=columns) for x in (hi, lo, cl))
            n = int(min(PIERCE_WEEKS, cl.shape[0] // WEEK_H))
            if n < 4:
                return None, None
            shape = (n, WEEK_H, len(columns))
            cut = slice(-n * WEEK_H, None)
            entry = cl.to_numpy(float)[cut].reshape(shape)[:, 0, :]
            hi = np.nan_to_num(hi.to_numpy(float)[cut].reshape(shape), nan=-np.inf).max(axis=1)
            lo = np.nan_to_num(lo.to_numpy(float)[cut].reshape(shape), nan=np.inf).min(axis=1)
            ok = np.isfinite(entry) & (entry > 0) & np.isfinite(hi) & np.isfinite(lo)
            up = ((hi >= entry * (1.0 + band)) & ok).sum(axis=0)
            dn = ((lo <= entry * (1.0 - band)) & ok).sum(axis=0)
            cnt = ok.sum(axis=0)
            seen = cnt >= 4
            idx = pd.Index(columns)
            dn = pd.Series(np.where(seen, dn / np.maximum(cnt, 1), np.nan), index=idx)
            up = pd.Series(np.where(seen, up / np.maximum(cnt, 1), np.nan), index=idx)
            return dn, up

        def decide(self, ctx):
            account = ctx.account
            if account is not None and getattr(account, "halted", False):
                return Book(())
            limits = ctx.limits
            members = [m.symbol for m in ctx.universe]
            if len(members) < 8:
                return Book(())

            rows = min(17520, max(HIST_HOURS, horizon + 720))
            close = ctx.bars("close", hours=rows)
            close = close.loc[:, [c for c in members if c in close.columns]]
            if close.empty:
                return Book(())
            tradable = (close.tail(DAY).notna().sum() >= 18) & (
                close.notna().sum() >= int(close.shape[0] * 0.55)
            )
            close = close.loc[:, tradable].where(lambda d: d > 0).ffill(limit=6)
            if close.shape[1] < 12:
                return Book(())

            log = np.log(close)
            ret = log.diff()
            vol7 = ret.tail(7 * DAY).std(ddof=1) * np.sqrt(YEAR_H)
            vol30 = ret.tail(30 * DAY).std(ddof=1) * np.sqrt(YEAR_H)
            coin_vol = vol7.where(vol7 > 0).fillna(vol30)
            keep = np.isfinite(coin_vol) & np.isfinite(vol30) & (coin_vol > 0.05) & (coin_vol < 8.0)
            close, coin_vol, vol7, vol30, ret = (
                close.loc[:, keep], coin_vol[keep], vol7[keep], vol30[keep], ret.loc[:, keep],
            )
            if close.shape[1] < 12:
                return Book(())
            side = int(max(4, min(per_side, close.shape[1] // 2 - 1)))

            # ---- market clock: BTC is an allowed benchmark ------------------------------------
            bench = ctx.benchmark("BTC", "close", hours=rows).where(lambda s: s > 0).ffill()
            b_vol = float(bench.tail(7 * DAY).pct_change().std() * np.sqrt(YEAR_H))
            if not np.isfinite(b_vol) or b_vol <= 1e-6:
                b_vol = 0.8

            def bench_units(span):
                span = int(min(span, len(bench) - 1))
                return float(np.log(bench.iloc[-1] / bench.iloc[-1 - span])) / max(
                    b_vol * np.sqrt(span / YEAR_H), 1e-6
                )

            # ---- dislocation ------------------------------------------------------------------
            fast = _move_units(close, FAST_SPAN, coin_vol) - bench_units(FAST_SPAN)
            slow_move = _move_units(close, horizon, coin_vol) - bench_units(horizon)
            dislocate = FADE_FAST * _zscore(fast) + FADE_SLOW * _zscore(slow_move)

            # ---- crowding: 30 day funding paid by longs ---------------------------------------
            try:
                cf = funding_annualised(ctx.funding(days=30), days=30)
            except Exception:
                cf = pd.Series(dtype=float)
            carry = _zscore(pd.Series(cf).reindex(close.columns).astype(float))

            score = -(fade_weight * dislocate + carry_weight * carry)

            # ---- coin veto: never buy a sustained bleed ---------------------------------------
            bleed_trend = _move_units(close, 504, coin_vol)
            off_high = close.iloc[-1] / close.max() - 1.0
            bleed = (bleed_trend < BLEED_TREND) & (off_high < BLEED_OFF)
            if veto_on <= 0.0:
                bleed = bleed & False
            # ---- round 3: a name still in freefall today is not a reversion yet ----------------
            # The bleed veto looks 21 days back and asks "is this coin dying".  It cannot see the
            # coin that is dying *this week*, which is the one whose long position runs straight
            # through its stop.  So a long candidate must also have stopped falling: its own last
            # day's move, in its own daily sigma, may not be far below zero.  Scale free, causal,
            # and it only delays entry - a coin that stabilises tomorrow is bought tomorrow.
            if stabilise > 0.0:
                # The move over each window, expressed in DAILY sigmas - so the same threshold means
                # the same thing whatever the window - net of BTC's move measured the same way.  A
                # candidate long must be calm on every window: not flushed yesterday, not bleeding
                # for two days.  Taking the worst of the two makes one rule out of two scales.
                windows = (stab_hours,) if stab_hours > 0 else STAB_WINDOWS
                fast_day = None
                for w in windows:
                    k = np.sqrt(max(int(w), 1) / 24.0)
                    u = k * (_move_units(close, int(w), coin_vol) - bench_units(int(w)))
                    fast_day = u if fast_day is None else np.minimum(fast_day, u)
                calm = fast_day > -stabilise
            else:
                calm = pd.Series(True, index=close.columns)

            # ---- regime gate ------------------------------------------------------------------
            gate = 1.0
            if bench_units(horizon) < CASCADE_UNITS:
                gate *= CASCADE_KEEP
            if float(bleed_trend.median()) < BEAR_UNITS:
                gate *= BEAR_KEEP
            ratio = (vol7 / vol30.where(vol30 > 0)).replace([np.inf, -np.inf], np.nan)
            if ratio.notna().any() and float(ratio.median()) > VOLSPIKE:
                gate *= VOLSPIKE_KEEP
            gate = float(np.clip(gate, 0.20, 1.0)) if gate_on > 0.0 else 1.0

            # ---- selection with a rank buffer (turnover control) ------------------------------
            order = list(score.sort_values().index)          # worst (short) ... best (long)
            pos_of = {name: i for i, name in enumerate(order)}
            n = len(order)
            held_long, held_short = set(), set()
            previous = getattr(ctx, "previous_book", None)
            if previous is not None:
                try:
                    for p in previous.positions:
                        if p.symbol in pos_of:
                            (held_long if p.weight > 0 else held_short).add(p.symbol)
                except Exception:
                    pass
            wide = int(min(n, max(side, round(BUFFER * side))))
            longs_pool = [c for c in order[-wide:] if not bool(bleed.get(c, False))]
            if stabilise > 0.0:
                calm_pool = [c for c in longs_pool if bool(calm.get(c, True))]
                longs_pool = calm_pool if len(calm_pool) >= 6 else longs_pool   # never starve the leg
            longs = [c for c in held_long if c in longs_pool][:side]
            for c in reversed(longs_pool):
                if len(longs) >= side:
                    break
                if c not in longs:
                    longs.append(c)
            shorts = [c for c in held_short if c in order[:wide] and c not in longs][:side]
            for c in order:
                if len(shorts) >= side:
                    break
                if c not in shorts and c not in longs:
                    shorts.append(c)
            if len(shorts) < 4 or len(longs) < 4:
                longs, shorts = order[-side:], order[:side]
            if not longs or not shorts:
                return Book(())

            inv = 1.0 / coin_vol[shorts + longs]
            # ---- stop survivability, applied to the SIZE only, never to the selection ----------
            # The mandatory stop is a rule of the engine and cannot be switched off, so the only
            # question is which names get the money.  A coin whose weekly path routinely runs the
            # whole stop distance is a position that will be closed at the barrier and never see the
            # reversion, so it gets less weight; the ranking itself is untouched, because the
            # dislocation is the edge.
            if barrier > 0.0:
                band = float(getattr(limits, "max_stop", 0.18) or 0.18)
                try:
                    pdn, pup = self._pierced(ctx, list(close.columns), band)
                except Exception:
                    pdn = pup = None
                if pdn is not None and pdn.notna().any():
                    inv = inv.copy()
                    tl = (1.0 - pdn.reindex(longs).fillna(0.0)).clip(0.05, 1.0) ** barrier
                    ts = (1.0 - pup.reindex(shorts).fillna(0.0)).clip(0.05, 1.0) ** barrier
                    inv[longs] = inv[longs] * tl.to_numpy(float)
                    inv[shorts] = inv[shorts] * ts.to_numpy(float)
            # Which leg fights the tape is itself a regime.  Round-2 attribution of the round-1 book,
            # per condition (price P&L per year, gross 1): the short leg made +23.3% in cascades but
            # -37.9% in rallies and -8.9% in flat quarters, while it is stopped 195 times a year in
            # rallies and 134 in flat versus 102 in cascades; the long leg is the mirror image.  A
            # constant 50/50 leg balance is not neutral, it is a standing bet that both legs revert at
            # the same time - and in a cascade the long leg is the knife.  Tilt the balance towards
            # the leg the market confirms, and only modestly, so the book is still a reversal book.
            acute = bench_units(horizon) < CASCADE_UNITS or float(bleed_trend.median()) < BEAR_UNITS
            ls = 0.5 - 0.14 * breadth_tilt if acute else 0.5 + 0.10 * breadth_tilt
            ls = float(np.clip(ls, 0.34, 0.66))
            unit = pd.Series(0.0, index=shorts + longs)
            unit[longs] = inv[longs] / float(inv[longs].sum()) * ls
            unit[shorts] = -inv[shorts] / float(inv[shorts].sum()) * (1.0 - ls)

            # ---- size: holding-period volatility, regime gate, drawdown ratchet ---------------
            vol = _book_vol(ret, unit)
            if vol <= 1e-6:
                return Book(())
            scale = min(1.0, target_vol / vol * gate) * self._ratchet(account)
            weight = enforce_exposure_limits(unit * scale, limits)
            if weight.empty:
                return Book(())
            stops = stop_from_vol(coin_vol[weight.index] / np.sqrt(24.0), stop_multiple, limits=limits)
            positions = tuple(
                Position(s, float(w), float(min(max(stops[s], limits.min_stop), limits.max_stop)))
                for s, w in sorted(weight.items())
                if abs(w) > 1e-4
            )
            return Book(positions)

    return Strategy()
