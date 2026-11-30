"""Funding-carry book with a crash filter (family: carry).

Thesis: perpetual funding is a risk premium paid by leveraged directional demand.  Names
with persistently high funding are expensive to hold long, so the book shorts them; names
with low or negative funding are cheap to hold long, so the book buys them.  The premium is
real but its adverse state is a crowded-move unwind: the high-funding short leg is exposed
to short squeezes and the low-funding long leg to capitulation.  The filter therefore
refuses to open a leg into an extreme weekly move against it (a name falling more than
``gate_abs`` is not bought; a name rising more than ``gate_abs`` is not shorted).  This keeps
the funding signal in charge while removing the states where the carry leg is overwhelmed by
crash momentum.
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


def build_strategy(configuration):
    funding_days = int(configuration.get("funding_days", 14))
    gate_abs = float(configuration.get("gate_abs", 0.10))
    per_side = int(configuration.get("per_side", 7))
    min_leg = int(configuration.get("min_leg", 6))
    momentum_hours = int(configuration.get("momentum_hours", 168))
    lookback_hours = int(configuration.get("lookback_hours", 840))
    target = float(configuration.get("vol_target", 0.10))
    maximum_gross = float(configuration.get("max_gross", 0.8))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class FundingCarry:
        def decide(self, ctx):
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
            # Cheap funding is bought only outside a crash; rich funding is shorted only
            # outside a melt-up.  The gate removes the adverse momentum state, not the carry
            # signal: ranking is still by funding level.
            longs = list(carry[momentum > -gate_abs].nsmallest(per_side).index)
            shorts = list(carry[momentum < gate_abs].nlargest(per_side).index)
            if len(longs) < min_leg or len(shorts) < min_leg:
                return Book(())
            vol = _spread_vol(close, longs, shorts)
            # Gross 1.0 is 0.5 long + 0.5 short; the book's return is 0.5 * spread, so the
            # factor 2 makes ``target`` the annualised volatility of the whole book.
            gross = maximum_gross if vol is None else min(maximum_gross, 2.0 * target / vol)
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
