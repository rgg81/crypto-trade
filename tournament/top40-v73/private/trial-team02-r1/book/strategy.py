"""How many people it took to move a coin.

For every coin, only against its own history: dollars per trade (quote_volume / trades)
and trades per 1% of hourly move, over a recent window measured against the coin's own
much longer baseline. Long coins whose recent path was drawn by fewer, larger trades;
short coins whose path took a growing crowd of small ones — after stripping the coin's
own past 1-4 week return, its hourly volatility and its dollar volume.
"""

import numpy as np
import pandas as pd
from booksdk import (
    Book,
    Position,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)

HOUR = 168


def build_strategy(configuration):
    per_side = int(configuration.get("per_side", 8))
    recent_weeks = int(configuration.get("recent_weeks", 4))
    crowd_weight = float(configuration.get("crowd_weight", 1.0))
    target = float(configuration.get("forecast_volatility", 0.055))
    stop_multiple = float(configuration.get("stop_multiple", 4.0))
    # construction details, fixed (not tuned numbers of the book)
    base_weeks = int(configuration.get("base_weeks", 26))
    buffer = float(configuration.get("buffer", 1.0))
    health = bool(configuration.get("health", 0))
    smooth = float(configuration.get("smooth", 0.0))
    dispgate = bool(configuration.get("dispgate", 0))
    wspread = int(configuration.get("window_spread", 0))

    class Strategy:
        def __init__(self):
            self.score = {}          # coin -> last week's residual score
            self.weights = {}        # coin -> weight actually held last week
            self.pnls = []           # weekly book returns realised so far
            self.disps = []          # weekly cross-sectional spread of the score

        def decide(self, ctx):
            try:
                return self._decide(ctx)
            except Exception:
                return Book(())

        def _decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            hours = base_weeks * HOUR
            close = ctx.bars("close", hours=hours)
            qv = ctx.bars("quote_volume", hours=hours)
            tr = ctx.bars("trades", hours=hours)
            names = [m.symbol for m in ctx.universe if m.symbol in close.columns]
            if len(names) < 2 * per_side + 8:
                self.remember(ctx, close, {})
                return Book(())
            close, qv, tr = close[names], qv[names], tr[names]
            self.remember(ctx, close, names)

            logret = np.log(close.where(close > 0)).diff()
            base_d, base_t = qv.sum(min_count=1), tr.sum(min_count=1)
            base_m = logret.abs().sum(min_count=1)
            base_crowd = np.log(base_t / base_m.clip(lower=1e-9))
            # the same reading of the tape over three neighbouring windows, so the book
            # does not depend on one exact number of weeks
            scores = []
            for weeks in range(max(2, recent_weeks - wspread), recent_weeks + wspread + 1):
                recent = slice(-weeks * HOUR, None)
                dollars = qv.iloc[recent].sum(min_count=1)
                trades = tr.iloc[recent].sum(min_count=1)
                moved = logret.iloc[recent].abs().sum(min_count=1)
                scores.append(
                    np.log(dollars / trades)
                    - np.log(base_d / base_t)
                    - crowd_weight * (np.log(trades / moved.clip(lower=1e-9)) - base_crowd)
                )
            recent = slice(-recent_weeks * HOUR, None)
            enough = close.iloc[recent].notna().mean() > 0.7
            vol = logret.std() * np.sqrt(HOUR)
            r1 = logret.iloc[-HOUR:].sum()
            r2 = logret.iloc[-2 * HOUR:].sum()
            r4 = logret.iloc[-4 * HOUR:].sum()
            lv = pd.Series(
                {m.symbol: float(np.log(max(m.median_quote_volume, 1.0))) for m in ctx.universe}
            ).reindex(names)
            score = pd.concat(scores, axis=1).mean(axis=1)
            table = pd.DataFrame(
                {"s": score, "v": vol, "r1": r1, "r2": r2, "r4": r4, "lv": lv}
            )
            table = table[enough.values & np.isfinite(score) & (vol > 0)].dropna()
            if len(table) < 2 * per_side + 8:
                return Book(())
            y = table["s"].clip(-3, 3).to_numpy()
            x = np.column_stack(
                [
                    np.ones(len(table)),
                    table[["r1", "r2", "r4"]].clip(-2, 2),
                    (table["v"] / table["v"].median()).clip(0, 5),
                    table["lv"],
                ]
            )
            beta, *_ = np.linalg.lstsq(x, y, rcond=None)
            resid = pd.Series(y - x @ beta, index=table.index)
            if smooth > 0 and self.score:
                prev = pd.Series(self.score).reindex(resid.index)
                mix = (1.0 - smooth) * resid + smooth * prev.fillna(resid)
                resid = mix
            self.score = resid.to_dict()

            longs, shorts = self.select(resid, ctx)
            longs = list(dict.fromkeys(longs))
            shorts = [s for s in dict.fromkeys(shorts) if s not in longs]
            if len(longs) + len(shorts) < 2 * per_side:
                return Book(())
            chosen = list(longs) + list(shorts)
            daily = table["v"].loc[chosen] / np.sqrt(7)
            size = 1.0 / daily
            a, b = size[list(longs)], size[list(shorts)]
            unit = pd.concat([a / a.sum(), -b / b.sum()]) / 2
            scale = target / dual_window_vol(logret[chosen], unit) * drawdown_risk_scale(
                ctx.account
            )
            if health and len(self.pnls) >= 4:
                scale *= factor_health_scale(np.asarray(self.pnls[-12:], dtype=float))
            if dispgate:
                gap = float(resid.std())
                self.disps.append(gap)
                if len(self.disps) >= 10:
                    ref = float(np.median(self.disps[-40:]))
                    if ref > 0:
                        scale *= float(np.clip(gap / ref, 0.5, 1.2))
            weights = enforce_exposure_limits(unit * min(1.0, scale), ctx.limits)
            stops = stop_from_vol(daily, stop_multiple, limits=ctx.limits)
            self.weights = {c: float(w) for c, w in weights.items()}
            return Book(
                tuple(
                    Position(c, float(w), float(stops[c]))
                    for c, w in sorted(weights.items())
                )
            )

        def select(self, resid, ctx):
            """Split into two sides; `buffer` keeps a name on its side while it stays
            inside a wider band, which cuts the churn without changing the idea."""
            order = resid.sort_values()
            longs = list(order.index[-per_side:])
            shorts = list(order.index[:per_side])
            if buffer <= 1.0:
                return longs, shorts
            wide = max(per_side, int(round(buffer * per_side)))
            n = len(order)
            previous = ctx.previous_book
            if previous is None:
                return longs, shorts
            for symbol, weight, _stop in previous.as_rows():
                if weight == 0 or symbol not in order.index:
                    continue
                rank = order.index.get_loc(symbol)
                if weight > 0 and rank >= n - wide and symbol not in longs:
                    longs.append(symbol)
                elif weight < 0 and rank < wide and symbol not in shorts:
                    shorts.append(symbol)
            return longs, shorts

        def remember(self, ctx, close, names):
            """Mark last week's book to market once, into self.pnls."""
            if not self.weights:
                return
            try:
                last = close.iloc[-1]
                week = close.iloc[-1 - HOUR] if len(close) > HOUR else close.iloc[0]
                ret = (last / week - 1.0).astype(float)
                total = 0.0
                for symbol, weight in self.weights.items():
                    value = ret.get(symbol, np.nan)
                    if np.isfinite(value):
                        total += weight * value
                self.pnls.append(float(np.clip(total, -1.0, 1.0)))
            except Exception:
                pass

    return Strategy()
