"""Trend family, round 3: multi-horizon trend + orderflow + funding carry, stress-aware sizing.

Signal (all causal, cross-sectionally z-scored every week against that week's list):
  * demand pressure: trailing 30d/90d dollar-weighted taker-buy share minus 0.5;
  * price trend: distance from the trailing 30d/90d high;
  * trend t-statistics at a fast (30d) and a slow (180d) horizon;
  * quiet-name tilt (low trailing volatility ranks higher);
  * NEW: funding carry -- minus the annualised 28d funding rate, with a weight that GROWS on a
    thin list (see `self.thin`). Cross-sectional trend carries no edge where the book cannot be
    traded at size (weekly rank IC ~ +0.09 on the top-40 tape, ~0 on a rebuilt rank-41-80 tape),
    while funding is cash either way.

Sizing / exposure, new this round:
  * `self.thin` = where this week's median coin size vs BTC's own sits between a low and a high
    anchor: ~1 for the 40 most traded coins of any week in every visible year, ~0 for the next 40.
    Nothing date- or coin-specific: it is a scale-free statement about the tape being traded.
  * long taper: the long leg shrinks inside a market crash (the crash de-risk scale below 1) and
    on a thin list; the short leg holds. The losses in every variant of this family live in
    recent-high longs on illiquid names during a sell-off, and keeping the short leg is also
    where the funding is received. Bounded by arithmetic: |net| stays <= 0.5 x gross, gross <= cap.
  * liquidity-scaled gross: size is multiplied by `thin`-driven scale (floor 0.45). This cannot
    change a Sharpe ratio, but it contains the gap risk of a weekly decision on a tape where a
    coin can move 30-50% between two Mondays -- the failure mode that halts the account at the
    15% drawdown limit and ends the replay.

Unchanged from round 2: dual-window vol targeting, gross cap, recovering drawdown cushion,
crash de-risk, the factor's own trailing paper-week health, stop-out cool-down, Book(()) wrapper.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from t62sdk import (
    Book,
    funding_annualised,
    Position,
    crash_de_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)

DAYS = 200
HOURS = 24 * DAYS
FLOW_SHORT, FLOW_LONG = 30, 90
HIGH_SHORT, HIGH_LONG = 30, 90
T_FAST, T_SLOW = 30, 180
FAST_T_WEIGHT = 0.6          # split inside the t-statistic block
HIST_DAYS, HIST_MIN = 120, 60
MIN_RETURN_DAYS = 25
PAPER_MEMORY = 16
CRASH_DROP = -0.10
CRASH_SPIKE = 1.9
CRASH_FLOOR = 0.5
HEALTH_LOOK = 8
HEALTH_SENS = 2.5            # the trend book's own recent weeks cut size fast
HEALTH_FLOOR = 0.15
QUIET_WEIGHT = 0.15          # negative weight on the volatility z-score
SOFT_DD, MID_DD, HARD_DD = 0.03, 0.085, 0.11    # current drawdown, so the book can recover
MID_SCALE, DD_FLOOR, KILL_DD, KILL_SCALE = 0.5, 0.06, 0.115, 0.04
COOLDOWN_WEEKS = 2
STALE_WEEKS = 8

BLOCK_STOPPED = True         # skip a coin for COOLDOWN_WEEKS after it was stopped out
STOP_MULTIPLE = 1.6

# ---------------------------------------------------------------- round-3 additions
CARRY_WEIGHT = 0.15          # negative weight on annualised funding (fade crowded longs)
CARRY_THIN = 0.60            # extra carry weight when this week's list is thin vs BTC
FUND_DAYS = 28               # funding lookback
LIQ_R0, LIQ_R1 = 0.0015, 0.004   # thin-scale anchors (coin / BTC median hourly quote volume)
LIQ_FLOOR = 0.45             # smallest size multiplier a thin list still gets
CRASH_LONG_CUT = 0.80        # long taper at full crash de-risk (short leg holds)
THIN_LONG_CUT = 0.50         # long taper on a fully thin list


def _daily(frame: np.ndarray, how: str) -> np.ndarray:
    """Hourly (rows x cols) -> daily. `how`: last or sum. Rows must be a multiple of 24."""
    rows, cols = frame.shape
    days = rows // 24
    block = frame[: days * 24].reshape(days, 24, cols)
    if how == "last":
        with np.errstate(invalid="ignore"):
            return block[:, -1, :]
    return np.nansum(block, axis=1)


def build_strategy(configuration):
    target_vol = float(configuration["target_volatility"])
    flow_weight = float(configuration["flow_weight"])
    high_weight = float(configuration["trend_weight"])
    tstat_weight = float(configuration["tstat_weight"])
    gross_cap = float(configuration["gross_cap"])
    half = 10

    class Strategy:
        def __init__(self):
            self.paper_weeks: list[float] = []
            self.paper_book: pd.Series | None = None
            self.paper_mark: pd.Timestamp | None = None
            self.stop_age: dict[str, int] = {}
            self.thin = 1.0
            self.names: np.ndarray = np.array([], dtype=object)

        # ------------------------------------------------------------------ features
        def _features(self, close: np.ndarray, taker: np.ndarray,
                      quote: np.ndarray) -> pd.DataFrame:
            daily_close = _daily(close, "last")
            daily_quote = _daily(quote, "sum")
            daily_taker = _daily(taker, "sum")
            valid = np.isfinite(daily_close) & (daily_close > 0.0)
            path = np.where(valid, np.log(np.where(valid, daily_close, 1.0)), np.nan)
            # forward fill the log price so a dropped hour does not poison the whole path
            idx = np.where(np.isfinite(path), np.arange(path.shape[0])[:, None], 0)
            np.maximum.accumulate(idx, out=idx)
            filled = np.take_along_axis(path, idx, axis=0)
            returns = np.diff(filled, axis=0)
            returns = np.where(np.isfinite(returns) & valid[1:] & valid[:-1], returns, np.nan)
            usable = np.isfinite(returns).sum(axis=0) >= MIN_RETURN_DAYS
            hist = np.isfinite(returns[-HIST_DAYS:]).sum(axis=0) >= HIST_MIN
            keep = np.flatnonzero(usable & hist)
            if keep.size == 0:
                return pd.DataFrame()
            r = returns[:, keep]
            qv, tk = daily_quote[1:, keep], daily_taker[1:, keep]
            ok = np.isfinite(r) & np.isfinite(qv) & (qv > 0)
            volume = np.where(ok, qv, np.nan)
            bought = np.where(ok, tk, np.nan)
            columns = self.names[keep]

            def ratio(days: int) -> np.ndarray:
                tail_v = volume[-days:]
                tail_b = bought[-days:]
                total = np.nansum(tail_v, axis=0)
                share = np.nansum(tail_b, axis=0) / np.where(total > 0, total, np.nan)
                return share - 0.5

            def tstat(days: int) -> np.ndarray:
                part = r[-days:]
                count = np.isfinite(part).sum(axis=0)
                clean = np.where(np.isfinite(part), part, 0.0)
                mean = clean.sum(axis=0) / np.maximum(count, 1)
                var = ((clean - mean) ** 2).sum(axis=0) / np.maximum(count - 1, 1)
                std = np.sqrt(var)
                with np.errstate(divide="ignore", invalid="ignore"):
                    value = mean / std * np.sqrt(count)
                return np.where((count >= min(days, 20)) & (std > 1e-9), value, np.nan)

            path_kept = np.where(np.isfinite(filled), filled, -np.inf)[:, keep]

            def near_high(days: int) -> np.ndarray:
                window = path_kept[-days:]
                with np.errstate(invalid="ignore"):
                    return window[-1] - np.nanmax(window, axis=0)

            vol_daily = np.nanstd(r[-FLOW_SHORT:], axis=0, ddof=1)
            values = {"pressure30": ratio(FLOW_SHORT), "pressure90": ratio(FLOW_LONG),
                      "t_fast": tstat(T_FAST), "t_slow": tstat(T_SLOW),
                      "near_high": near_high(HIGH_SHORT), "near_high_long": near_high(HIGH_LONG),
                      "vol_daily": vol_daily}
            if any(np.shape(array) != (len(columns),) for array in values.values()):
                return pd.DataFrame()
            frame = pd.DataFrame(
                values,
                index=pd.Index(columns, name="symbol"),
            )
            return frame.replace([np.inf, -np.inf], np.nan)

        def _score(self, frame: pd.DataFrame) -> pd.Series:
            def standard(column: str) -> pd.Series:
                values = frame[column].astype(float)
                spread = values.std()
                if not np.isfinite(spread) or spread <= 0:
                    return pd.Series(0.0, index=frame.index)
                return ((values - values.mean()) / spread).clip(-3.0, 3.0).fillna(0.0)

            flow = 0.65 * standard("pressure30") + 0.35 * standard("pressure90")
            trend = 0.6 * standard("near_high") + 0.4 * standard("near_high_long")
            tstat = FAST_T_WEIGHT * standard("t_fast") + (1 - FAST_T_WEIGHT) * standard("t_slow")
            quiet = -standard("vol_daily") if frame["vol_daily"].notna().any() else None
            total = flow_weight * flow + high_weight * trend + tstat_weight * tstat
            if QUIET_WEIGHT:
                total = total + QUIET_WEIGHT * quiet
            cw = CARRY_WEIGHT + CARRY_THIN * (1.0 - self.thin)
            if cw and "carry_ann" in frame:
                total = total - cw * standard("carry_ann")
            return total.where(frame["vol_daily"] > 0).dropna().sort_values()

        # ------------------------------------------------------------------ own history
        def _record_paper(self, daily_close: np.ndarray, times: pd.DatetimeIndex) -> None:
            if self.paper_book is None or self.paper_mark is None or not len(daily_close):
                self.paper_mark = times[-1] if len(times) else None
                return
            marks = pd.Series(daily_close[-1], index=self.names)
            if self.paper_mark not in times:
                earlier = times[times <= self.paper_mark]
                if not len(earlier):
                    self.paper_mark = times[-1]
                    return
                self.paper_mark = earlier[-1]
            position = int(np.flatnonzero(times == self.paper_mark)[0])
            first = pd.Series(daily_close[position], index=self.names)
            names = self.paper_book.index.intersection(marks.index)
            with np.errstate(divide="ignore", invalid="ignore"):
                step = (marks[names] / first[names]) - 1.0
            step = step.replace([np.inf, -np.inf], np.nan)
            known = step.notna()
            gross = float(self.paper_book.abs().sum())
            if gross > 0 and bool(known.any()):
                value = float((self.paper_book[names][known] * step[known]).sum() / gross)
                self.paper_weeks.append(value)
                del self.paper_weeks[:-PAPER_MEMORY]
            self.paper_mark = times[-1]

        def _note_stops(self, ctx) -> None:
            """Coins we asked for last week that are no longer open were stopped or exited."""
            for symbol in list(self.stop_age):
                self.stop_age[symbol] += 1
            self.stop_age = {s: a for s, a in self.stop_age.items() if a <= STALE_WEEKS}
            previous = ctx.previous_book
            if previous is None or not getattr(previous, "positions", None):
                return
            open_now = {p.symbol for p in ctx.account.positions if abs(p.weight) > 1e-9}
            for position in previous.positions:
                if position.symbol not in open_now:
                    self.stop_age[position.symbol] = 0

        def _cushion(self, account) -> float:
            equity = float(getattr(account, "equity", 0.0) or 0.0)
            high = float(getattr(account, "high_water", 0.0) or 0.0)
            if equity <= 0 or high <= 0:
                return 1.0
            dd = max(0.0, 1.0 - equity / high)
            if dd <= SOFT_DD:
                return 1.0
            if dd >= KILL_DD:
                return KILL_SCALE
            if dd >= HARD_DD:
                return DD_FLOOR
            if dd >= MID_DD:
                span = max(1e-9, HARD_DD - MID_DD)
                return float(MID_SCALE - (MID_SCALE - DD_FLOOR) * (dd - MID_DD) / span)
            span = max(1e-9, MID_DD - SOFT_DD)
            return float(1.0 - (1.0 - MID_SCALE) * (dd - SOFT_DD) / span)

        # ------------------------------------------------------------------ decision
        def decide(self, ctx):
            """A broken week would close the account, so any failure returns cash instead."""
            try:
                return self._decide(ctx)
            except Exception:
                self.paper_book = None
                return Book(())

        def _decide(self, ctx):
            account = ctx.account
            if account is not None and getattr(account, "halted", False):
                return Book(())
            close = ctx.bars("close", hours=HOURS)
            quote = ctx.bars("quote_volume", hours=HOURS)
            taker = ctx.bars("taker_buy_quote_volume", hours=HOURS)
            alive = close.notna().tail(60).sum() >= 40
            columns = list(close.columns)
            keep = [columns[i] for i, flag in enumerate(alive.to_numpy(bool)) if flag]
            if len(keep) < 2 * half + 4:
                return Book(())
            close, quote, taker = (table[keep] for table in (close, quote, taker))
            self.names = np.array(keep, dtype=object)
            frame = self._features(close.to_numpy(float), taker.to_numpy(float),
                                   quote.to_numpy(float))
            daily = _daily(close.to_numpy(float), "last")
            self._record_paper(daily, pd.date_range(end=close.index[-1], periods=daily.shape[0],
                                                    freq="D"))
            if frame.empty:
                return Book(())
            self._note_stops(ctx)
            try:
                fund = ctx.funding(days=FUND_DAYS)
                ann = funding_annualised(fund, days=FUND_DAYS)
                frame["carry_ann"] = (
                    ann.reindex(frame.index).astype(float)
                    .replace([np.inf, -np.inf], np.nan)
                )
            except Exception:
                frame["carry_ann"] = np.nan
            score = self._score(frame)
            if score.shape[0] < 2 * half:
                self.paper_book = None
                return Book(())
            longs, shorts = list(score.tail(half).index), list(score.head(half).index)
            if BLOCK_STOPPED and COOLDOWN_WEEKS > 0:
                blocked = {s for s, age in self.stop_age.items() if age < COOLDOWN_WEEKS}
                if blocked:
                    longs = [s for s in longs if s not in blocked]
                    shorts = [s for s in shorts if s not in blocked]
                    if not (set(longs).isdisjoint(shorts)) or min(len(longs), len(shorts)) < 6:
                        longs, shorts = list(score.tail(half).index), list(score.head(half).index)
            try:
                btc_med = np.nanmedian(
                    ctx.benchmark("BTC", "quote_volume", hours=168).to_numpy(float))
                coin_med = np.nanmedian(quote.to_numpy(float)[-168:], axis=0)
                with np.errstate(divide="ignore", invalid="ignore"):
                    ratio = float(np.nanmedian(coin_med / btc_med))
            except Exception:
                ratio = 1.0
            self.thin = float(np.clip((ratio - LIQ_R0) / (LIQ_R1 - LIQ_R0), 0.0, 1.0))

            hs = factor_health_scale(self.paper_weeks, lookback=HEALTH_LOOK,
                                     sensitivity=HEALTH_SENS, floor=HEALTH_FLOOR)
            crash_scale = crash_de_risk_scale(close, drop_7d=CRASH_DROP,
                                              vol_spike_ratio=CRASH_SPIKE,
                                              min_scale=CRASH_FLOOR)
            # the long leg is where a trend book dies: a crash taper and a thin-list taper,
            # the short leg (which also receives the funding) holds its size
            long_mult = 1.0
            if crash_scale < 1.0:
                stress = min(1.0, (1.0 - crash_scale) / (1.0 - CRASH_FLOOR))
                long_mult *= 1.0 - CRASH_LONG_CUT * stress
            long_mult *= 1.0 - THIN_LONG_CUT * (1.0 - self.thin)
            risk = 1.0 / frame["vol_daily"].reindex(shorts + longs).clip(lower=0.005)
            unit = {}
            for names, side in ((longs, 0.5 * long_mult), (shorts, -0.5)):
                weights = risk.reindex(names)
                total = float(weights.sum())
                if total > 0:
                    for name in names:
                        unit[name] = side * float(weights[name]) / total
            unit = pd.Series(unit, dtype=float)
            if unit.empty:
                return Book(())
            forecast = dual_window_vol(np.log(close).diff(), unit)
            scale = target_vol / forecast if forecast > 1e-6 else 0.0
            scale = min(scale, gross_cap)
            # three guards, combined as a geometric mean: they agree, they do not stack
            guard = self._cushion(account)
            guard *= crash_scale
            guard *= hs
            scale *= guard ** (1.0 / 3.0)
            scale *= LIQ_FLOOR + (1.0 - LIQ_FLOOR) * self.thin
            weights = enforce_exposure_limits(unit * min(1.0, max(scale, 0.0)), ctx.limits)
            if weights.empty:
                self.paper_book = None
                return Book(())
            self.paper_book = weights / max(float(np.abs(weights).sum()), 1e-9)
            daily_vol = frame["vol_daily"].reindex(weights.index)
            stops = stop_from_vol(daily_vol, STOP_MULTIPLE, limits=ctx.limits)
            positions = []
            for name, weight in weights.items():
                stop = stops.get(name, np.nan)
                if not np.isfinite(stop):
                    stop = float(ctx.limits.max_stop)
                positions.append(Position(str(name), float(weight), float(stop)))
            return Book(tuple(positions))

    return Strategy()
