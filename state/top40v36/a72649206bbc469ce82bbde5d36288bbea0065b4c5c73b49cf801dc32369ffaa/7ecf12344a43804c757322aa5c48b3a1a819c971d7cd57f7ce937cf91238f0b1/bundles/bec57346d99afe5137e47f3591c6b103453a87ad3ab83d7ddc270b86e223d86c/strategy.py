"""Carry book: long cheap perpetual funding, short rich perpetual funding.

Economic thesis: perpetual funding is the price of leveraged exposure. A name with
low or negative trailing funding is cheap to hold long: the crowd is not paying to
be long it, so the long side earns a carry/roll premium relative to crowded names.
A name with high trailing funding is expensive to hold long, so the short side
collects that funding. The book is long the cheapest names and short the richest
names, equal weight within each leg, with the short leg smaller than the long leg
so the net/gross ratio stays well inside the exposure limit.

Risk control: when the liquid universe's average funding is high relative to its
own prior-year norm, leveraged long demand is crowded and forward returns of the
long carry basket are poor. The book scales gross exposure down then, and only
mildly up when aggregate funding is unusually low. This uses funding state only;
it is a carry-crowding control, not a price-trend forecast.

All selection comes from ctx.universe; all history comes from ctx.bars/ctx.funding.
No symbol, calendar date or epoch is hard-coded.
"""
import numpy as np
import pandas as pd

from t36sdk import Book, BookLimits, Position, stop_from_vol


def _daily_funding(funding, symbols):
    """Daily sum of funding rates per symbol from the causal funding frame."""
    f = funding[funding["symbol"].isin(symbols)].copy()
    if f.empty:
        return None
    f["day"] = f["funding_time"].dt.normalize()
    out = f.groupby(["day", "symbol"], sort=False)["rate"].sum().unstack()
    return out.sort_index()


def _aggregate_funding_z(daily, basket, days, window_weeks=52):
    """Z-score of current basket-average trailing funding vs its prior-year norm.

    Weekly samples ending at the latest observation; the mean/std use only strictly
    earlier weekly samples, so the statistic is causal at the decision time.
    """
    if daily is None or daily.empty:
        return 0.0
    cols = [s for s in basket if s in daily.columns]
    if len(cols) < 8:
        return 0.0
    agg = daily[cols].mean(axis=1).rolling(days, min_periods=max(2, days // 2)).sum().dropna()
    if len(agg) < 7 * 21:
        return 0.0
    idx = agg.index
    last = idx[-1]
    vals = []
    t = last
    while t >= idx[0] and len(vals) <= window_weeks + 1:
        pos = idx.get_indexer([t], method="ffill")[0]
        if pos < 0:
            break
        vals.append(float(agg.iloc[pos]))
        t = t - pd.Timedelta(days=7)
    if len(vals) < 8:
        return 0.0
    cur = vals[0]
    hist = np.asarray(vals[1 : window_weeks + 1], dtype=float)
    if len(hist) < 8:
        return 0.0
    mu = float(hist.mean())
    sd = float(hist.std(ddof=1))
    if not np.isfinite(sd) or sd <= 0.0:
        return 0.0
    return float(np.clip((cur - mu) / sd, -3.0, 3.0))


def build_strategy(configuration):
    per_side = int(configuration.get("per_side", 16))
    select_days = int(configuration.get("select_days", 7))
    vol_target = float(configuration.get("vol_target", 0.08))
    max_gross = float(configuration.get("max_gross", 0.9))
    short_fraction = float(configuration.get("short_fraction", 0.33))
    z_days = int(configuration.get("z_days", 14))
    z_gain = float(configuration.get("z_gain", 1.5))
    # Structural constants, not tuned per round.
    funding_days = 420
    z_lo = 0.30
    z_hi = 1.35
    stop_multiple = 3.0

    class CarryBook:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * 8:
                return Book(())
            close = ctx.bars("close", hours=24 * 30, symbols=universe)
            close = close.dropna(axis=1, how="all")
            if len(close) < 24 * 10:
                return Book(())

            funding = ctx.funding(days=funding_days, symbols=universe)
            daily = _daily_funding(funding, universe)
            if daily is None or daily.empty:
                return Book(())
            trailing = daily.rolling(select_days, min_periods=max(2, select_days // 2)).sum()
            if trailing.empty:
                return Book(())
            score = trailing.iloc[-1].reindex(universe).replace([np.inf, -np.inf], np.nan).dropna()
            score = score[score.index.isin(close.columns)]
            n_side = min(per_side, len(score) // 2)
            if n_side < 8:
                return Book(())
            ranked = score.sort_values()
            longs = list(ranked.index[:n_side])
            shorts = list(ranked.index[-n_side:])
            shorts = [s for s in shorts if s not in set(longs)]
            if len(shorts) < n_side or len(longs) < n_side:
                return Book(())

            # Trailing spread volatility of the actual long-minus-short book.
            returns = np.log(close[longs + shorts]).diff().tail(7 * 24)
            if returns.empty:
                return Book(())
            spread = returns[longs].mean(axis=1) - returns[shorts].mean(axis=1)
            vol = float(spread.std(ddof=1) * np.sqrt(24.0 * 365.0))
            gross = max_gross if (not np.isfinite(vol) or vol <= 0.0) else min(
                max_gross, vol_target / vol
            )

            z = _aggregate_funding_z(daily, universe, z_days)
            mult = float(np.clip(1.0 - z_gain * z, z_lo, z_hi))
            gross = float(min(max_gross, gross * mult))
            if gross <= 0.0:
                return Book(())

            w_long = gross * (1.0 - short_fraction) / n_side
            w_short = gross * short_fraction / n_side
            daily_vol = returns.std() * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())
            positions = [
                Position(s, float(w_long), float(stops.get(s, 0.06))) for s in longs
            ] + [
                Position(s, float(-w_short), float(stops.get(s, 0.06))) for s in shorts
            ]
            return Book(tuple(positions))

    return CarryBook()
