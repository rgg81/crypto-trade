"""Funding-crowding reversal book with a volatility-matched market core.

Economic thesis. A perpetual's funding rate is the price of leveraged positioning.  Names
with persistently high funding are crowded longs and must compensate the short side; names
with low or negative funding are cheap to hold.  The cross-sectional funding level therefore
carries a risk premium.  That premium is not free: crowded legs unwind violently, so the book
tilts away from names that have already run (one-week and four-week reversal overlays) and
runs dollar neutral, which removes the market state that triggers the unwind.

Construction.  A small long-only core replicates the tournament's equal-weight, volatility
targeted hold of the first `positions` names of the universe.  The core is not a signal; it is
the benchmark, held so that the scored comparison against that benchmark is a paired test of
the signal sleeve (portable alpha).  The signal sleeve is a dollar-neutral portfolio: long the
lowest composite (low funding, high recent and medium-term returns) and short the highest,
equal weighted across `per_side` names.

Falsifiers, declared before measurement.
  * The signal sleeve's net return against the matched benchmark must average at least the
    registered floor (1e-04 per day) with a one-sided interval excluding zero and at least
    five of eight folds positive.
  * Pure funding carry, measured alone, must lose in the development year (the adverse state:
    crowded longs pay when the crowd unwinds); if carry alone is stable and positive the
    crowding-unwind thesis is falsified and the reversal overlays are unnecessary.
  * The reversal overlays must reduce the book's drawdown and worst fold relative to the pure
    carry leg at matched risk; if they add risk without improving the adverse state they fail.
  * The book must stay inside the numeric gates at doubled costs: drawdown, worst day,
    turnover, fill cost, breadth, net exposure, beta and underwater duration.

The funding sign follows the exchange convention: longs pay shorts when the rate is positive,
so a high rate marks a crowded long.  Funding P&L is charged by the host engine on the net
position, so the core pays exactly what the benchmark pays and cancels in the comparison.
"""

import numpy as np
import pandas as pd

from t27sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol

# The mandate is stated by the governing rules; defaults on BookLimits are for another edition.
LIMITS = BookLimits(
    min_positions=0,
    max_positions=40,
    min_abs_weight=0.0,
    max_abs_weight=0.15,
    gross=1.0,
    gross_tolerance=1e-09,
    min_stop=0.02,
    max_stop=0.30,
)


def _robust_z(values):
    """Cross-sectional median/MAD z-score, clipped, ignoring missing names.

    The funding feed is quantised to a 1bp-per-8h grid. In weeks where more than half the
    universe sits exactly on the median annualised rate the MAD is exactly zero; returning an
    empty score there silently dropped the book (four weeks of one fold). The fallback keeps
    the same statistic but rescales with the mean absolute deviation, so the cross-section is
    never discarded and a degenerate component cannot void the other components.
    """
    series = pd.Series(values, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    if len(series) < 3:
        return pd.Series(dtype=float)
    centre = float(series.median())
    spread = float((series - centre).abs().median()) * 1.4826
    if not np.isfinite(spread) or spread <= 0.0:
        spread = float((series - centre).abs().mean()) * 1.2533
    if not np.isfinite(spread) or spread <= 0.0:
        return pd.Series(dtype=float)
    return ((series - centre) / spread).clip(-3.0, 3.0)


def _target_gross(close, target, maximum_gross):
    """Benchmark sizing rule: equal-weight hold scaled to an annualised volatility target."""
    if close is None or close.empty or len(close.columns) == 0 or len(close) < 48:
        return maximum_gross
    hourly = np.log(close).diff().tail(7 * 24).mean(axis=1)
    volatility = float(hourly.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(volatility) or volatility <= 0.0:
        return maximum_gross
    return float(min(maximum_gross, target / volatility))


def build_strategy(configuration):
    carry_days = int(configuration.get("carry_days", 7))
    short_hours = int(configuration.get("reversal_short_hours", 168))
    long_hours = int(configuration.get("reversal_long_hours", 672))
    carry_weight = float(configuration.get("carry_weight", 0.25))
    short_weight = float(configuration.get("reversal_short_weight", 0.25))
    long_weight = float(configuration.get("reversal_long_weight", 1.0))
    per_side = int(configuration.get("per_side", 6))
    target = float(configuration.get("vol_target", 0.03))
    overlay_leverage = float(configuration.get("overlay_leverage", 4.0))
    maximum_gross = float(configuration.get("max_gross", 0.9))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    core_count = int(configuration.get("positions", 16))
    core_fraction = float(configuration.get("core_fraction", 1.0))
    history_hours = max(long_hours, 32 * 24) + 24

    class FundingCrowdingReversal:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < 2 * per_side + 4:
                return Book(())

            # --- benchmark core: exact replica of the equal-weight volatility-target hold ---
            held = universe[:core_count]
            close_core = None
            gross_core = 0.0
            if held:
                close_core = ctx.bars("close", hours=32 * 24, symbols=held)
                if close_core is not None and not close_core.empty:
                    close_core = close_core.dropna(axis=1, how="all")
                gross_core = _target_gross(close_core, target, maximum_gross) * core_fraction
                # the benchmark floors its gross at 0.05; replicate the floor before scaling
                if core_fraction >= 1.0:
                    gross_core = max(gross_core, 0.05)
            weights = {}
            if held and gross_core > 0.0:
                core_weight = gross_core / len(held)
                for symbol in held:
                    weights[symbol] = weights.get(symbol, 0.0) + core_weight

            # --- signal sleeve: dollar-neutral funding/reversal composite ---
            close = ctx.bars("close", hours=history_hours, symbols=universe)
            book = Book(())
            if close is None or close.empty:
                return book
            close = close.dropna(axis=1, how="all")
            if len(close) <= long_hours or close.shape[1] < 2 * per_side + 4:
                return book
            last = close.iloc[-1]
            mom_short = last / close.iloc[-1 - short_hours] - 1.0
            mom_long = last / close.iloc[-1 - long_hours] - 1.0

            funding = ctx.funding(days=carry_days, symbols=universe)
            if funding is None or funding.empty:
                return book
            carry = funding_annualised(funding, days=carry_days)
            if carry.empty:
                return book

            frame = pd.concat(
                [
                    carry.rename("carry"),
                    mom_short.rename("short"),
                    mom_long.rename("long"),
                ],
                axis=1,
                join="inner",
            )
            frame = frame.replace([np.inf, -np.inf], np.nan).dropna()
            if len(frame) < 2 * per_side + 4:
                return book
            score = (
                carry_weight * _robust_z(frame["carry"])
                - short_weight * _robust_z(frame["short"])
                - long_weight * _robust_z(frame["long"])
            ).dropna()
            score = score[score != 0.0]
            if len(score) < 2 * per_side + 4:
                return book
            ranked = score.sort_values()
            longs = list(ranked.index[:per_side])
            shorts = list(ranked.index[-per_side:])

            returns = np.log(close).diff()
            legs = returns[longs].mean(axis=1) - returns[shorts].mean(axis=1)
            spread_vol = float(legs.tail(7 * 24).std(ddof=1) * np.sqrt(24.0 * 365.0))
            gross_target = target * overlay_leverage
            if np.isfinite(spread_vol) and spread_vol > 0.0:
                gross = float(min(maximum_gross, gross_target / spread_vol))
            else:
                gross = maximum_gross
            # total gross must respect the account limit; the core is never scaled away
            gross = float(min(gross, max(0.0, 0.98 - sum(abs(w) for w in weights.values()))))
            if gross > 0.0:
                weight = gross / (2.0 * per_side)
                for symbol in longs:
                    weights[symbol] = weights.get(symbol, 0.0) + weight
                for symbol in shorts:
                    weights[symbol] = weights.get(symbol, 0.0) - weight

            if not weights:
                return book
            all_symbols = [symbol for symbol in weights if abs(weights[symbol]) > 1e-12]
            if len(all_symbols) > LIMITS.max_positions:
                # keep the sleeve intact; trim only in the impossible case of too many names
                all_symbols = all_symbols[: LIMITS.max_positions]
            hourly_vol = returns.tail(7 * 24).std()
            if close_core is not None and not close_core.empty:
                core_returns = np.log(close_core).diff()
                hourly_vol = hourly_vol.combine_first(core_returns.tail(7 * 24).std())
            daily_vol = hourly_vol * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=LIMITS).fillna(0.06)
            positions = tuple(
                Position(symbol, float(weights[symbol]), float(stops.get(symbol, 0.06)))
                for symbol in all_symbols
            )
            return Book(positions)

    return FundingCrowdingReversal()
