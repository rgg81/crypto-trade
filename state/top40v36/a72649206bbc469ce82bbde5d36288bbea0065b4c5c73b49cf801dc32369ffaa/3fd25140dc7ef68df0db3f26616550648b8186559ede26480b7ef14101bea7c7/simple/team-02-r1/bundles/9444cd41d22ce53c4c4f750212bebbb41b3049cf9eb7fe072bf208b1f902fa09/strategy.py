"""Cross-sectional mean reversion confirmed by perpetual funding.

Economic thesis: a symbol's recent residual return -- its move net of the
cross-section's common move, standardised by its own realised volatility -- is
a proxy for short-horizon liquidity pressure and crowded positioning.  The
perpetual funding rate is the observable compensation mechanism: when a name
is stretched (oversold) while funding is negative, shorts are crowded and pay
longs to hold the other side, so the reversal trade is compensated; when a
name is overbought while funding is positive, longs are crowded and pay
shorts.  The book therefore ranks residual reversal but boosts names whose
funding confirms the crowded side, holds a dollar-neutral long/short relative
value book from ctx.universe with inverse-volatility sizing, and uses
volatility-scaled stops.  Funding alone is not a signal; it conditions the
reversal.  No symbol, date or epoch literal appears in this source.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from t36sdk import Book, Position, stop_from_vol


def _capped_leg_weights(inverse_vol: pd.Series, chosen, leg_gross, cap):
    """Proportional inverse-vol weights on one leg, capped per name."""
    raw = inverse_vol.reindex(list(chosen)).astype(float)
    raw = raw.replace([np.inf, -np.inf], np.nan).dropna()
    raw = raw[raw > 0.0]
    if raw.empty or leg_gross <= 0.0:
        return None
    w = raw / raw.sum() * leg_gross
    for _ in range(12):
        over = w[w > cap]
        if over.empty:
            break
        w.loc[over.index] = cap
        free = w[w < cap - 1e-15]
        target = leg_gross - cap * len(over)
        if free.empty or target <= 1e-12:
            break
        w.loc[free.index] = free / free.sum() * target
    if float(w.sum()) > leg_gross * 1.000001 + 1e-9:
        return None
    return w


def _zscore(x: pd.Series) -> pd.Series:
    x = x.replace([np.inf, -np.inf], np.nan).astype(float)
    sd = float(x.std(ddof=1))
    if not np.isfinite(sd) or sd <= 1e-12:
        return x * 0.0
    return (x - float(x.mean())) / sd


def build_strategy(configuration):
    reversal_hours = int(configuration.get("reversal_hours", 168))
    vol_hours = int(configuration.get("vol_hours", 168))
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 5.0))
    vol_target = float(configuration.get("vol_target", 0.12))
    max_gross = float(configuration.get("max_gross", 0.85))
    symbol_cap_share = float(configuration.get("symbol_cap_share", 0.20))
    min_names = int(configuration.get("min_names", 12))
    fund_days = int(configuration.get("fund_days", 14))
    fund_window_days = float(configuration.get("fund_window_days", 7.0))
    fund_boost = float(configuration.get("fund_boost", 0.5))
    lookback = int(configuration.get("lookback_hours", reversal_hours + vol_hours + 48))

    class FundingConfirmedReversal:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < max(min_names, 2 * per_side):
                return Book(())
            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close is None or close.empty:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if len(close) <= reversal_hours or close.shape[1] < 2 * per_side:
                return Book(())

            recent = close.tail(vol_hours)
            coverage = recent.notna().sum()
            last = close.iloc[-1]
            ok = (coverage >= int(0.9 * vol_hours)) & last.notna() & (last > 0.0)
            if int(ok.sum()) < max(min_names, 2 * per_side):
                return Book(())
            cols = [c for c in close.columns if bool(ok.get(c, False))]
            close = close[cols]
            last = close.iloc[-1]

            logc = np.log(close.where(close > 0.0))
            ret_h = logc.iloc[-1] - logc.iloc[-1 - reversal_hours]
            vol = logc.diff().tail(vol_hours).std() * math.sqrt(24.0 * 365.0)
            vol = vol.replace([np.inf, -np.inf], np.nan)
            ret_h = ret_h.replace([np.inf, -np.inf], np.nan)
            common = ret_h.dropna().index.intersection(vol.dropna().index)
            if len(common) < max(min_names, 2 * per_side):
                return Book(())
            ret_h = ret_h[common]
            vol = vol[common]
            vol = vol[vol > 0.0]
            ret_h = ret_h.reindex(vol.index)

            # Residual (market-demeaned) reversal, standardised by own vol.
            resid = ret_h - float(ret_h.mean())
            raw_rev = -resid / (vol * math.sqrt(reversal_hours / (24.0 * 365.0)))
            z_rev = _zscore(raw_rev).dropna()
            if len(z_rev) < max(min_names, 2 * per_side):
                return Book(())

            # Observable funding compensation over the causal window.
            z_fund = pd.Series(0.0, index=z_rev.index)
            try:
                fund = ctx.funding(days=fund_days, symbols=universe)
            except Exception:
                fund = None
            if fund is not None and len(fund) > 0 and "rate" in fund.columns:
                tcol = None
                for cand in ("funding_time", "hour", "time"):
                    if cand in fund.columns:
                        tcol = cand
                        break
                if tcol is not None:
                    ft = pd.to_datetime(fund[tcol], utc=True)
                    dt = getattr(ctx, "decision_time", None)
                    if dt is None:
                        dt = close.index[-1] + pd.Timedelta(hours=1)
                    dt = pd.Timestamp(dt)
                    if dt.tzinfo is None:
                        dt = dt.tz_localize("UTC")
                    mask = (ft < dt) & (ft >= dt - pd.Timedelta(days=fund_window_days))
                    sub = fund.loc[mask]
                    if len(sub) > 0:
                        fsum = sub.groupby("symbol")["rate"].sum()
                        zf = _zscore(fsum.reindex(z_rev.index))
                        z_fund = zf.fillna(0.0)

            confirmed = (np.sign(z_rev) * np.sign(z_fund) < 0).astype(float)
            score = z_rev * (1.0 + fund_boost * confirmed)
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            score = score[score != 0.0]
            if len(score) < max(min_names, 2 * per_side):
                return Book(())

            ranked = score.sort_values()
            longs = list(ranked.index[:per_side])
            shorts = list(ranked.index[-per_side:])
            if set(longs).intersection(shorts):
                return Book(())

            inverse_vol = 1.0 / vol.reindex(score.index)
            cap = symbol_cap_share * max_gross
            max_abs = float(getattr(ctx.limits, "max_abs_weight", 0.15))
            cap = min(cap, 0.95 * max_abs)
            leg_cap = 0.5 * max_gross
            if cap * per_side < leg_cap * 0.999:
                cap = leg_cap / per_side

            unit_long = _capped_leg_weights(inverse_vol, longs, 0.5, 1.0)
            unit_short = _capped_leg_weights(inverse_vol, shorts, 0.5, 1.0)
            if unit_long is None or unit_short is None:
                return Book(())
            gross = max_gross
            spread_vol = None
            tail = logc.diff().tail(7 * 24)
            if len(tail) >= 5 * 24:
                spread = (
                    tail[list(unit_long.index)].fillna(0.0).mul(unit_long, axis=1).sum(axis=1)
                    - tail[list(unit_short.index)].fillna(0.0).mul(unit_short, axis=1).sum(axis=1)
                )
                spread_vol = float(spread.std(ddof=1) * math.sqrt(24.0 * 365.0))
            if spread_vol is not None and np.isfinite(spread_vol) and spread_vol > 1e-6:
                gross = min(max_gross, vol_target / spread_vol)
            if not np.isfinite(gross) or gross <= 1e-6:
                return Book(())

            long_w = _capped_leg_weights(inverse_vol, longs, 0.5 * gross, cap)
            short_w = _capped_leg_weights(inverse_vol, shorts, 0.5 * gross, cap)
            if long_w is None or short_w is None:
                return Book(())
            leg = min(float(long_w.sum()), float(short_w.sum()))
            if leg <= 1e-9:
                return Book(())
            long_w = long_w * (leg / float(long_w.sum()))
            short_w = short_w * (leg / float(short_w.sum()))

            daily_vol = vol / math.sqrt(365.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits)
            fallback = min(max(0.02, 2.0 * float(daily_vol.median())), 0.30)
            positions = []
            for symbol, weight in long_w.items():
                if weight > 0.0:
                    positions.append(Position(symbol, float(weight), float(stops.get(symbol, fallback))))
            for symbol, weight in short_w.items():
                if weight > 0.0:
                    positions.append(Position(symbol, -float(weight), float(stops.get(symbol, fallback))))
            if not positions:
                return Book(())
            return Book(tuple(positions))

    return FundingConfirmedReversal()
