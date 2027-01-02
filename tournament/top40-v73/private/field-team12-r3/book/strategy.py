"""One budget, forty names: fade the coin whose claim on the pool's dollars is stretched.

Only the allocation of dollars between the names of the week's list enters the number. Each hour's
quote volume is summed into whole weeks, every coin's dollars are divided by that week's pool of the
same names, and the current claim (4 whole weeks, never the week in progress) is faded in two units
of the name's own history: its seat inside its trailing 10/90 share range (level) AND the share of
its past weeks that got fewer dollars (percentile). Each unit is saturated at its maximum claim
(2 = twice as far from the middle as the range; 1 = the very top seat), so a name stuck at its
ceiling still reads at full strength. The weekly drift in the name's own share units is faded with
a small gate. Both measurements of the same idea are averaged, so neither one's blind season
dominates. The size of a position follows the size of the stretch, tilted to names whose own price
vol makes the stop less likely to tax the book. A pool that is not pulling anywhere trades small.
No price, no coin name and no funding in the number; prices appear only in the sizing and the stop.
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

WEEK = 168
SMOOTH = 4  # weeks in the current claim and in the drift window


def build_strategy(configuration):
    hist = min(104, max(26, int(configuration["lookback_weeks"])))
    gate = float(configuration["drift_gate"])
    kappa = float(configuration["stretch"])
    target = float(configuration["forecast_volatility"])
    stop_multiple = float(configuration["stop_multiple"])
    vol_power = 0.5  # inverse-vol sizing tilt (a property of the book, not a knob)

    class Strategy:
        def decide(self, ctx):
            if ctx.account.halted:
                return Book(())
            names = [member.symbol for member in ctx.universe]
            score = self._score(ctx, names, hist, gate)
            if len(score) < 14:
                return Book(())
            # Size: a fixed number of dollars per unit of stretch, inverse-vol tilted, then capped.
            close = ctx.bars("close", hours=8 * WEEK, symbols=list(score.index))
            returns = np.log(close.where(close.to_numpy(dtype=float) > 0)).diff()
            daily = returns.std() * 24**0.5
            weekly = daily * 24**0.5
            keep = np.isfinite(weekly.to_numpy()) & (weekly.to_numpy() > 0)
            s = score[keep]
            if len(s) < 12:
                return Book(())
            tilt = (weekly.reindex(s.index).to_numpy() ** (-vol_power)) if vol_power else 1.0
            weights = (kappa * s * tilt).clip(-0.14, 0.14)
            gross = float(weights.abs().sum())
            if gross <= 0.02:
                return Book(())
            vol = dual_window_vol(returns, weights)
            if vol > target:
                weights = weights * (target / vol)
            weights = enforce_exposure_limits(weights, ctx.limits)
            stops = stop_from_vol(daily, stop_multiple, limits=ctx.limits)
            rows = []
            for coin, weight in weights.items():
                stop = stops.get(coin, np.nan)
                if weight != 0.0 and np.isfinite(stop):
                    rows.append(Position(coin, float(weight), float(np.clip(stop, 0.03, 0.18))))
            return Book(tuple(rows)) if rows else Book(())

        @staticmethod
        def _score(ctx, names, hist, gate):
            """Where each name's claim sits in its own range and in its own queue, plus the dollars still moving."""

            frame = ctx.bars("quote_volume", hours=hist * WEEK, symbols=names)
            block = frame.to_numpy(dtype=float)
            n_weeks = block.shape[0] // WEEK
            if n_weeks < max(14, hist // 4):
                return pd.Series(dtype=float)
            block = block[-n_weeks * WEEK :].reshape(n_weeks, WEEK, block.shape[1])
            live = np.isfinite(block).sum(axis=1)
            dollars = np.where(live >= WEEK // 2, np.nansum(np.nan_to_num(block), axis=1), np.nan)
            with np.errstate(invalid="ignore", divide="ignore"):
                share = dollars / np.nansum(dollars, axis=1, keepdims=True)
            enough = np.isfinite(share).sum(axis=0) >= max(12, hist // 4)
            cur = np.nanmean(share[-SMOOTH:], axis=0)
            prev = np.nanmean(share[-2 * SMOOTH : -SMOOTH], axis=0)
            low = np.nanquantile(share, 0.10, axis=0)
            high = np.nanquantile(share, 0.90, axis=0)
            sd = np.nanstd(share, axis=0)
            # percentile of the claim inside the weeks strictly before it (no leakage of the claim weeks)
            past = share[:-SMOOTH]
            seen = np.isfinite(past).sum(axis=0)
            with np.errstate(invalid="ignore", divide="ignore"):
                stretch = (cur - 0.5 * (high + low)) / (high - low)
                pct = np.nansum(past < cur[np.newaxis, :], axis=0) / seen
                drift = (cur - prev) / sd
            stretch = np.clip(stretch, -2.0, 2.0)
            pct = np.clip(2.0 * (pct - 0.5), -1.0, 1.0)
            drift = np.clip(drift, -3.0, 3.0)
            good = (enough & np.isfinite(cur) & np.isfinite(stretch) & np.isfinite(pct)
                    & np.isfinite(drift) & (high > low) & (sd > 0) & (seen >= 24))
            value = np.where(good, -0.5 * stretch - 0.5 * pct - gate * drift, np.nan)
            out = pd.Series(value, index=names).dropna()
            return out[np.isfinite(out)]

    return Strategy()
