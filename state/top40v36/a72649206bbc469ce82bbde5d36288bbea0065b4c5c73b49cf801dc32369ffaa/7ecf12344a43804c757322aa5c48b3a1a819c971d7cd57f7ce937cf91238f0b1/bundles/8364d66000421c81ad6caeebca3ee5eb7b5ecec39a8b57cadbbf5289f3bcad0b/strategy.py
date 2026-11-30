"""Carry book: long the cheapest perpetual-funding names, timed by funding crowding.

Economic thesis: perpetual funding is the price of leveraged exposure. A name whose
trailing funding is low (or negative) is cheap to hold long: the crowd is not paying to
be long it, so the long side collects a carry/roll premium relative to crowded names.
The book holds an equal-weight basket of the N cheapest names in the live universe.

Risk control: when the cross-sectional average funding of the liquid universe is high
relative to its own prior-year norm, leveraged long demand is crowded and forward
returns of the basket are poor. The book scales gross exposure down then, and only
mildly up when aggregate funding is unusually low. This uses funding state only; it is
a carry-crowding control, not a trend forecast.

All selection comes from ctx.universe; all history comes from ctx.bars/ctx.funding.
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
    """Z-score of current basket-average trailing funding vs its own prior-year norm.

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
    # Sample every 7 days back from the last observation.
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
    n_names = int(configuration.get("n_names", 24))
    select_days = int(configuration.get("select_days", 14))
    vol_target = float(configuration.get("vol_target", 0.08))
    max_gross = float(configuration.get("max_gross", 0.45))
    z_days = int(configuration.get("z_days", 14))
    z_gain = float(configuration.get("z_gain", 1.5))
    # Structural constants, not tuned per round: full-history funding window,
    # all-universe crowding basket, symmetric multiplier bounds, 3x vol stops.
    funding_days = 420
    z_basket = 0
    z_lo = 0.30
    z_hi = 1.35
    stop_multiple = 3.0

    class CarryBook:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < n_names:
                return Book(())
            close = ctx.bars("close", hours=24 * 30, symbols=universe)
            close = close.dropna(axis=1, how="all")
            if len(close) < 24 * 10 or close.shape[1] < n_names:
                return Book(())

            funding = ctx.funding(days=funding_days, symbols=universe)
            daily = _daily_funding(funding, universe)
            if daily is None:
                return Book(())
            trailing = daily.rolling(select_days, min_periods=max(2, select_days // 2)).sum()
            if trailing.empty:
                return Book(())
            score = trailing.iloc[-1].reindex(universe).replace([np.inf, -np.inf], np.nan).dropna()
            if len(score) < n_names:
                return Book(())
            chosen = list(score.sort_values().index[:n_names])
            avail = [s for s in chosen if s in close.columns and np.isfinite(close[s].iloc[-1])]
            if len(avail) < max(8, n_names // 2):
                return Book(())
            n = len(avail)
            base = 1.0 / n

            returns = np.log(close[avail]).diff().tail(7 * 24)
            port = returns.mean(axis=1)  # equal weight pre-gross
            vol = float(port.std(ddof=1) * np.sqrt(24.0 * 365.0))
            gross = max_gross if (not np.isfinite(vol) or vol <= 0.0) else min(max_gross, vol_target / vol)

            basket = universe[:z_basket] if z_basket > 0 else universe
            z = _aggregate_funding_z(daily, basket, z_days)
            mult = float(np.clip(1.0 - z_gain * z, z_lo, z_hi))
            gross = float(min(max_gross, gross * mult))
            if gross <= 0.0:
                return Book(())

            w = gross * base
            daily_vol = returns.std() * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())
            positions = [Position(s, float(w), float(stops.get(s, 0.06))) for s in avail]
            return Book(tuple(positions))

    return CarryBook()
