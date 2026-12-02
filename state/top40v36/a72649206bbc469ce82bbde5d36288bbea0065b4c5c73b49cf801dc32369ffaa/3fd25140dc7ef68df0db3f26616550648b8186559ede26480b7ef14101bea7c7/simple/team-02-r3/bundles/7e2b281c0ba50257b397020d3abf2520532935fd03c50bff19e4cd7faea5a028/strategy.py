"""Cross-sectional funding-carry relative value, momentum-matched.

Economic thesis.  Perpetual funding is the observable price of leveraged
crowding: a name whose funding is high relative to other names with the same
recent price trend is expensive to hold long, so the short side of that name
is compensated by the funding stream and by the eventual convergence of the
crowded positioning.  Comparing names only inside their own momentum
quartile removes the trend/beta component, so the trade is relative value
(cheap versus expensive leverage), not a bet on or against momentum.  The
book is dollar neutral, equal weighted, volatility-floor scaled and protected
by volatility-scaled stops.  No symbol, calendar date or epoch literal
appears in this source; selection comes only from ctx.universe.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from t36sdk import Book, Position, funding_annualised, stop_from_vol


def _zscore(x: pd.Series) -> pd.Series:
    """Cross-sectional z-score, index preserved, non-finite values dropped."""
    x = pd.Series(x, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    if len(x) < 3:
        return pd.Series(dtype=float)
    sd = float(x.std(ddof=1))
    if not np.isfinite(sd) or sd <= 1e-12:
        return pd.Series(dtype=float)
    return (x - float(x.mean())) / sd


def build_strategy(configuration):
    per_side = int(configuration.get("per_side", 8))
    mom_hours = int(configuration.get("momentum_hours", 336))
    vol_hours = int(configuration.get("vol_hours", 168))
    fund_days = int(configuration.get("fund_days", 7))
    n_buckets = int(configuration.get("momentum_buckets", 4))
    min_fund_obs = int(configuration.get("min_fund_obs", 6))
    min_names = int(configuration.get("min_names", 2 * per_side))
    stop_multiple = float(configuration.get("stop_multiple", 8.0))
    vol_target = float(configuration.get("vol_target", 0.05))
    max_gross = float(configuration.get("max_gross", 0.30))
    lookback = int(configuration.get("lookback_hours", mom_hours + vol_hours + 48))

    class FundingCarryRelativeValue:

        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            need = max(min_names, 2 * per_side)
            if len(universe) < need:
                return Book(())

            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close is None or close.empty:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if len(close) <= mom_hours or close.shape[1] < need:
                return Book(())

            # Data-quality screen: enough recent hourly coverage and a live price.
            recent = close.tail(vol_hours)
            coverage = recent.notna().sum()
            last = close.iloc[-1]
            ok = (coverage >= int(0.9 * vol_hours)) & last.notna() & (last > 0.0)
            if int(ok.sum()) < need:
                return Book(())
            cols = [c for c in close.columns if bool(ok.get(c, False))]
            close = close[cols]
            logc = np.log(close.where(close > 0.0))

            # Matched control: recent price trend, used only for stratification.
            mom = (logc.iloc[-1] - logc.iloc[-1 - mom_hours]).replace(
                [np.inf, -np.inf], np.nan
            )
            vol = logc.diff().tail(vol_hours).std() * math.sqrt(24.0 * 365.0)
            vol = vol.replace([np.inf, -np.inf], np.nan)

            # Observable compensation: annualised funding paid by longs.
            fund = None
            try:
                fund = ctx.funding(days=fund_days, symbols=universe)
            except Exception:
                fund = None
            if fund is None or len(fund) == 0 or "rate" not in fund.columns:
                return Book(())
            counts = fund.groupby("symbol")["rate"].count()
            rate = funding_annualised(fund, days=fund_days)
            rate = rate.replace([np.inf, -np.inf], np.nan).dropna()
            rate = rate[counts.reindex(rate.index).fillna(0) >= min_fund_obs]
            if len(rate) < need:
                return Book(())

            frame = pd.DataFrame({"m": mom, "f": rate, "v": vol}).dropna()
            frame = frame[frame["v"] > 0.0]
            if len(frame) < need:
                return Book(())

            # Demean funding inside each momentum bucket, then z-score inside
            # the bucket.  A high-funding name is shorted against its own
            # trend-matched peers, so the trend premium cancels.
            buckets = pd.qcut(
                frame["m"], n_buckets, labels=False, duplicates="drop"
            )
            score = pd.Series(np.nan, index=frame.index, dtype=float)
            for b in pd.unique(buckets.dropna()):
                members = buckets == b
                zf = _zscore(frame.loc[members, "f"])
                if not zf.empty:
                    score.loc[zf.index] = -zf
            score = score.dropna()
            if len(score) < need:
                return Book(())

            ranked = score.sort_values()
            prev_longs, prev_shorts = [], []
            pb = getattr(ctx, "previous_book", None)
            if pb is not None:
                for p in getattr(pb, "positions", ()):
                    w = float(p.weight)
                    if w > 0.0:
                        prev_longs.append(p.symbol)
                    elif w < 0.0:
                        prev_shorts.append(p.symbol)
            median_score = float(ranked.median())
            longs = [s for s in prev_longs if s in ranked.index and float(ranked[s]) >= median_score]
            shorts = [s for s in prev_shorts if s in ranked.index and float(ranked[s]) < median_score]
            for s in reversed(list(ranked.index)):
                if len(longs) >= per_side:
                    break
                if s not in longs and s not in shorts:
                    longs.append(s)
            for s in list(ranked.index):
                if len(shorts) >= per_side:
                    break
                if s not in longs and s not in shorts:
                    shorts.append(s)
            longs = longs[:per_side]
            shorts = shorts[:per_side]
            if set(longs).intersection(shorts):
                return Book(())

            # Scale down only when the realised long-short spread is unusually
            # volatile; never lever above max_gross.
            spread = (
                logc[longs].diff().tail(vol_hours).fillna(0.0).mean(axis=1)
                - logc[shorts].diff().tail(vol_hours).fillna(0.0).mean(axis=1)
            )
            spread_vol = float(spread.std(ddof=1) * math.sqrt(24.0 * 365.0))
            gross = max_gross
            if np.isfinite(spread_vol) and spread_vol > 1e-6:
                gross = min(max_gross, 2.0 * vol_target / spread_vol)
            if not np.isfinite(gross) or gross <= 1e-6:
                return Book(())

            weight = gross / (2.0 * per_side)
            if weight <= 0.0:
                return Book(())

            target = {s: float(weight) for s in longs}
            target.update({s: -float(weight) for s in shorts})

            held = list(target)
            daily_vol = vol.reindex(held) / math.sqrt(365.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits)
            fallback = min(max(0.02, 2.0 * float(daily_vol.median())), 0.30)
            positions = [
                Position(symbol, float(target[symbol]), float(stops.get(symbol, fallback)))
                for symbol in held
                if abs(target[symbol]) > 1e-12
            ]
            return Book(tuple(positions))

    return FundingCarryRelativeValue()
