"""Funding-carry book with crash gate and account brake (family: carry).

Thesis: perpetual funding is a risk premium paid by leveraged directional demand.  Names
with persistently high funding are expensive to hold long, so the book shorts them; names
with low or negative funding are cheap to hold long, so the book buys them.  The premium is
real but its adverse state is a crowded unwind: the high-funding short leg is exposed to
squeezes and the low-funding long leg to capitulation.  Three defences keep the carry signal
in charge without letting one adverse state end the account:

* a per-name weekly crash gate refuses to buy a name falling hard and refuses to short a
  name rising hard;
* the two legs are built from one ordered pool so a symbol can never appear twice, which
  keeps every submitted book valid even when the eligible universe is narrow;
* gross is volatility targeted and then scaled down as the account's own drawdown grows,
  so the book de-risks before the host's retained-account governor can halt it.
"""

import numpy as np

from t36sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol


def _spread_vol(close, longs, shorts):
    """Annualised volatility of the equal-weight long-minus-short spread."""
    returns = np.log(close).diff().tail(7 * 24)
    if returns.empty:
        return None
    if not set(longs).issubset(returns.columns) or not set(shorts).issubset(returns.columns):
        return None
    spread = returns[list(longs)].mean(axis=1) - returns[list(shorts)].mean(axis=1)
    vol = float(spread.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(vol) or vol <= 0.0:
        return None
    return vol


def _disjoint_legs(carry, momentum, gate_abs, per_side):
    """Best cheap names for longs and best rich names for shorts, never overlapping.

    The pools are ranked independently by funding, then filled alternately from the best
    remaining name on each side.  A symbol already used by one leg is skipped by the other.
    """
    cheap = carry[momentum > -gate_abs].sort_values(kind="mergesort")
    rich = carry[momentum < gate_abs].sort_values(ascending=False, kind="mergesort")
    long_pool = list(cheap.index)
    short_pool = list(rich.index)
    longs, shorts, used = [], [], set()
    i = j = 0
    while (len(longs) < per_side or len(shorts) < per_side) and (
        i < len(long_pool) or j < len(short_pool)
    ):
        progressed = False
        if len(longs) < per_side:
            while i < len(long_pool) and long_pool[i] in used:
                i += 1
            if i < len(long_pool):
                symbol = long_pool[i]
                longs.append(symbol)
                used.add(symbol)
                i += 1
                progressed = True
        if len(shorts) < per_side:
            while j < len(short_pool) and short_pool[j] in used:
                j += 1
            if j < len(short_pool):
                symbol = short_pool[j]
                shorts.append(symbol)
                used.add(symbol)
                j += 1
                progressed = True
        if not progressed:
            break
    return longs, shorts


def _drawdown_brake(ctx):
    """Scale factor in [0.25, 1] that falls as the retained account draws down."""
    account = getattr(ctx, "account", None)
    if account is None or bool(getattr(account, "halted", False)):
        return 0.0
    try:
        equity = float(account.equity)
        high_water = float(account.high_water)
    except (AttributeError, TypeError, ValueError):
        return 1.0
    if not np.isfinite(equity) or not np.isfinite(high_water) or high_water <= 0.0:
        return 1.0
    drawdown = max(0.0, 1.0 - equity / high_water)
    return float(min(1.0, max(0.25, 1.0 - drawdown / 0.20)))


def build_strategy(configuration):
    funding_days = int(configuration.get("funding_days", 14))
    gate_abs = float(configuration.get("gate_abs", 0.10))
    per_side = int(configuration.get("per_side", 7))
    min_leg = int(configuration.get("min_leg", 6))
    momentum_hours = int(configuration.get("momentum_hours", 168))
    lookback_hours = int(configuration.get("lookback_hours", 840))
    target = float(configuration.get("vol_target", 0.06))
    maximum_gross = float(configuration.get("max_gross", 0.6))
    stop_multiple = float(configuration.get("stop_multiple", 2.5))

    class FundingCarry:
        def decide(self, ctx):
            brake = _drawdown_brake(ctx)
            if brake <= 0.0:
                return Book(())
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * min_leg:
                return Book(())
            close = ctx.bars("close", hours=lookback_hours, symbols=universe).dropna(
                axis=1, how="all"
            )
            if len(close) <= momentum_hours or close.shape[1] < 2 * min_leg:
                return Book(())
            funding = ctx.funding(days=funding_days, symbols=universe)
            if funding is None or funding.empty:
                return Book(())
            carry = funding_annualised(funding, days=funding_days).dropna()
            momentum = (close.iloc[-1] / close.iloc[-1 - momentum_hours] - 1.0).dropna()
            common = carry.index.intersection(momentum.index)
            if len(common) < 2 * min_leg:
                return Book(())
            carry = carry.loc[common]
            momentum = momentum.loc[common]
            longs, shorts = _disjoint_legs(carry, momentum, gate_abs, per_side)
            if len(longs) < min_leg or len(shorts) < min_leg:
                return Book(())
            vol = _spread_vol(close, longs, shorts)
            # Gross 1.0 is 0.5 long + 0.5 short, so factor 2 makes target the annualised
            # volatility of the whole book; the account brake scales this mandate down.
            gross = maximum_gross if vol is None else min(maximum_gross, 2.0 * target / vol)
            gross *= brake
            if not np.isfinite(gross) or gross <= 0.0:
                return Book(())
            returns = np.log(close).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits()).fillna(0.06)
            long_weight = gross / 2.0 / len(longs)
            short_weight = gross / 2.0 / len(shorts)
            positions = [
                Position(symbol, long_weight, float(stops.get(symbol, 0.06)))
                for symbol in longs
            ] + [
                Position(symbol, -short_weight, float(stops.get(symbol, 0.06)))
                for symbol in shorts
            ]
            return Book(tuple(positions))

    return FundingCarry()
