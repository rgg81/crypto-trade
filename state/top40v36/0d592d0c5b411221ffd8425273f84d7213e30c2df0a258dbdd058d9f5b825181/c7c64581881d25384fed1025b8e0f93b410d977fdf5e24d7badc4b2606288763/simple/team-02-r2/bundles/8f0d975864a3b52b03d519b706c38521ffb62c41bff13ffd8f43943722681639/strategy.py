"""Cross-sectional mean reversion with observable funding compensation."""

import numpy as np
import pandas as pd

from t36sdk import Book, BookLimits, Position, funding_annualised, stop_from_vol


def _robust_z(values: pd.Series) -> pd.Series:
    values = pd.to_numeric(values, errors="coerce").replace([np.inf, -np.inf], np.nan)
    median = float(values.median())
    mad = float((values - median).abs().median())
    if not np.isfinite(mad) or mad <= 0.0:
        return values - median
    return (values - median) / (1.4826 * mad)


def _selected_gross(close: pd.DataFrame, longs, shorts, *, target: float, maximum: float) -> float:
    returns = np.log(close).diff()
    if not set(longs).issubset(returns.columns) or not set(shorts).issubset(returns.columns):
        return maximum
    spread = returns[list(longs)].mean(axis=1) - returns[list(shorts)].mean(axis=1)
    vol = float(spread.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(vol) or vol <= 0.0:
        return maximum
    return float(min(maximum, target / vol))


def build_strategy(configuration):
    reversal_hours = int(configuration["reversal_hours"])
    vol_hours = int(configuration["vol_hours"])
    funding_days = int(configuration["funding_days"])
    fund_weight = float(configuration["fund_weight"])
    per_side = int(configuration["per_side"])
    vol_target = float(configuration["vol_target"])
    max_gross = float(configuration["max_gross"])
    rebalance_every = int(configuration["rebalance_every"])
    partial = float(configuration["partial_rebalance"])
    stop_multiple = float(configuration["stop_multiple"])
    min_funding = int(configuration.get("min_funding", funding_days))

    limits = BookLimits(
        max_positions=40,
        max_abs_weight=0.15,
        gross=1.0,
        min_stop=0.02,
        max_stop=0.30,
    )

    class MeanReversionFunding:
        def __init__(self):
            self.positions: tuple = ()
            self.book = Book(())

        def _sized_book(self, close, universe, score, hour):
            ranked = score.sort_values(ascending=True)
            eligible = list(ranked.index)
            needed = 2 * per_side
            if len(eligible) < needed:
                return Book(())
            if hour % rebalance_every != 0 and len(self.positions):
                return self.book
            current = {position.symbol: float(position.weight) for position in self.positions}
            longs = eligible[:per_side]
            shorts = eligible[-per_side:]
            gross = _selected_gross(
                close, longs, shorts, target=vol_target, maximum=max_gross
            )
            weight = gross / float(needed)
            desired = {symbol: weight for symbol in longs}
            desired.update({symbol: -weight for symbol in shorts})
            # Make an explicit exit for old names still allowed by the venue.
            for symbol in current:
                if symbol not in desired and symbol in universe:
                    desired[symbol] = 0.0
            mixed = {}
            for symbol in sorted(set(current) | set(desired)):
                old = current.get(symbol, 0.0)
                new = desired.get(symbol, 0.0)
                value = new if old == 0.0 else old + partial * (new - old)
                if abs(value) > 1e-12:
                    mixed[symbol] = float(value)
            positions = []
            universe_set = set(universe)
            for symbol, value in sorted(mixed.items(), key=lambda item: (-abs(item[1]), item[0])):
                if symbol in universe_set:
                    positions.append(
                        Position(
                            symbol,
                            float(np.clip(value, -limits.max_abs_weight, limits.max_abs_weight)),
                            float(stop_from_vol(
                                np.log(close).diff().tail(7 * 24).std(ddof=1) * np.sqrt(24.0),
                                stop_multiple,
                                limits=limits,
                            ).get(symbol, 0.06)),
                        )
                    )
            return Book(tuple(positions))

        def decide(self, ctx):
            members = tuple(ctx.universe)
            universe = [member.symbol for member in members]
            if len(universe) < 2 * per_side:
                return Book(())
            hour = int(ctx.decision_time.value // 3_600_000_000_000)
            lookback = max(reversal_hours, vol_hours) + 24
            close = ctx.bars("close", hours=lookback, symbols=universe)
            close = close.dropna(axis=1, how="all")
            if len(close) < lookback or close.shape[1] < 2 * per_side:
                return Book(())
            returns = np.log(close).diff()
            short_return = close.iloc[-1] / close.iloc[-1 - reversal_hours] - 1.0
            spread_vol = returns.tail(vol_hours).std(ddof=1)
            valid = short_return.notna() & (close.iloc[-1] > 0) & spread_vol.notna() & (spread_vol > 0)
            reversal = (-short_return / spread_vol)[valid]
            if len(reversal) < 2 * per_side:
                return Book(())
            funding = ctx.funding(days=funding_days, symbols=list(reversal.index))
            if funding.empty or funding["symbol"].nunique() < min_funding:
                carry = pd.Series(0.0, index=reversal.index, dtype=float)
            else:
                carry = funding_annualised(funding, days=funding_days).reindex(reversal.index).fillna(0.0)
            score = (_robust_z(reversal) + fund_weight * _robust_z(carry))
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            if len(score) < 2 * per_side:
                return Book(())
            new_book = self._sized_book(close, set(universe), score, hour)
            self.book = new_book
            self.positions = new_book.positions
            return new_book

    return MeanReversionFunding()
