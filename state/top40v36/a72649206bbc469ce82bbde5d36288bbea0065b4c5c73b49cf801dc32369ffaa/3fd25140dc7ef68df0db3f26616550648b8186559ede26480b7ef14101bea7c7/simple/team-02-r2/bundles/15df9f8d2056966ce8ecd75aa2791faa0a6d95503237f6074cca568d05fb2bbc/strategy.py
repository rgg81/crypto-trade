"""Cross-sectional funding-surprise mean reversion in perpetuals.

Economic thesis.  Perpetual funding is the observable price of leveraged
crowding: when the trailing week's funding on a name runs far above its own
trailing-month pace, longs are paying up to stay long, and the position is
compensated for taking the other side.  Funding surprises mean-revert, so the
book shorts the largest positive surprises and buys the largest negative ones.
The reversal leg is a confirmation, not the primary signal: a funding spike
matters more when price has also run up (overbought) and a funding collapse
matters more when price has sold off, which is the classic crowded-position
unwind.  The book is dollar-neutral, equal-weighted across many names, sized
to a spread-volatility target, and protected by volatility-scaled stops.
No symbol, calendar date or epoch literal appears in this source.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from t36sdk import Book, Position, stop_from_vol


def _zscore(x: pd.Series) -> pd.Series:
    """Cross-sectional z-score that keeps the index and drops non-finite values."""
    x = pd.Series(x, dtype=float).replace([np.inf, -np.inf], np.nan)
    mu = float(x.mean())
    sd = float(x.std(ddof=1))
    if not np.isfinite(mu) or not np.isfinite(sd) or sd <= 1e-12:
        return pd.Series(np.nan, index=x.index, dtype=float)
    return (x - mu) / sd


def _funding_window(fund: pd.DataFrame, tcol: str, end, days: float, symbols):
    """Sum of funding rates paid inside the causal window ending at `end`."""
    start = end - pd.Timedelta(days=float(days))
    mask = (fund[tcol] < end) & (fund[tcol] >= start)
    sub = fund.loc[mask, ["symbol", "rate"]]
    if sub.empty:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    grouped = sub.groupby("symbol")["rate"]
    return grouped.sum().reindex(symbols), grouped.count().reindex(symbols)


def build_strategy(configuration):
    per_side = int(configuration.get("per_side", 8))
    reversal_hours = int(configuration.get("reversal_hours", 168))
    vol_hours = int(configuration.get("vol_hours", 168))
    short_days = float(configuration.get("fund_short_days", 7.0))
    long_days = float(configuration.get("fund_long_days", 30.0))
    fund_boost = float(configuration.get("fund_boost", 0.5))
    fund_weight = float(configuration.get("fund_weight", 1.0))
    price_mix = float(configuration.get("price_mix", 0.0))
    persistence = float(configuration.get("persistence", 0.0))
    hold_buffer = int(configuration.get("hold_buffer", 0))
    hold_weeks = int(configuration.get("hold_weeks", 1))
    min_fund_obs_short = int(configuration.get("min_fund_obs_short", 6))
    min_fund_obs_long = int(configuration.get("min_fund_obs_long", 24))
    stop_multiple = float(configuration.get("stop_multiple", 8.0))
    vol_target = float(configuration.get("vol_target", 0.10))
    max_gross = float(configuration.get("max_gross", 0.85))
    min_names = int(configuration.get("min_names", 2 * per_side))
    lookback = int(configuration.get("lookback_hours", reversal_hours + vol_hours + 48))

    class FundingSurpriseReversal:
        _last_trade_week = None

        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            if len(universe) < max(min_names, 2 * per_side):
                return Book(())

            close = ctx.bars("close", hours=lookback, symbols=universe)
            if close is None or close.empty:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if len(close) <= reversal_hours or close.shape[1] < max(min_names, 2 * per_side):
                return Book(())

            recent = close.tail(vol_hours)
            coverage = recent.notna().sum()
            last = close.iloc[-1]
            ok = (coverage >= int(0.9 * vol_hours)) & last.notna() & (last > 0.0)
            if int(ok.sum()) < max(min_names, 2 * per_side):
                return Book(())
            cols = [c for c in close.columns if bool(ok.get(c, False))]
            close = close[cols]
            logc = np.log(close.where(close > 0.0))

            ret_h = logc.iloc[-1] - logc.iloc[-1 - reversal_hours]
            vol = logc.diff().tail(vol_hours).std() * math.sqrt(24.0 * 365.0)
            vol = vol.replace([np.inf, -np.inf], np.nan)
            ret_h = ret_h.replace([np.inf, -np.inf], np.nan)
            common = ret_h.dropna().index.intersection(vol.dropna().index)
            common = common[vol.reindex(common) > 0.0]
            if len(common) < max(min_names, 2 * per_side):
                return Book(())
            ret_h = ret_h.reindex(common)
            vol = vol.reindex(common)

            # Reversal score: negative residual return scaled by own horizon vol.
            resid = ret_h - float(ret_h.mean())
            raw_rev = -resid / (vol * math.sqrt(reversal_hours / (24.0 * 365.0)))
            z_rev = _zscore(raw_rev).dropna()

            # Observable compensation: this week's funding pace vs its month pace.
            fund = None
            try:
                fund = ctx.funding(days=int(math.ceil(long_days)) + 2, symbols=universe)
            except Exception:
                fund = None
            if fund is None or len(fund) == 0 or "rate" not in fund.columns:
                return Book(())
            tcol = None
            for cand in ("funding_time", "hour", "time"):
                if cand in fund.columns:
                    tcol = cand
                    break
            if tcol is None:
                return Book(())
            ft = pd.to_datetime(fund[tcol], utc=True)
            fund = fund.assign(**{tcol: ft})
            end = getattr(ctx, "decision_time", None)
            if end is None:
                end = close.index[-1] + pd.Timedelta(hours=1)
            end = pd.Timestamp(end)
            if end.tzinfo is None:
                end = end.tz_localize("UTC")

            f_short, n_short = _funding_window(fund, tcol, end, short_days, common)
            f_long, n_long = _funding_window(fund, tcol, end, long_days, common)
            covered = (
                (n_short.fillna(0) >= min_fund_obs_short)
                & (n_long.fillna(0) >= min_fund_obs_long)
                & f_short.notna()
                & f_long.notna()
            )
            names = [s for s in common if bool(covered.get(s, False))]
            if len(names) < max(min_names, 2 * per_side):
                return Book(())
            surprise = f_short.reindex(names) - f_long.reindex(names) / 4.0
            z_fs = _zscore(surprise).dropna()
            if len(z_fs) < max(min_names, 2 * per_side):
                return Book(())

            base = -z_fs * fund_weight
            zr = z_rev.reindex(base.index)
            agree = (np.sign(base) * np.sign(zr) > 0).astype(float)
            score = base * (1.0 + fund_boost * agree) + price_mix * zr.fillna(0.0)
            score = score.replace([np.inf, -np.inf], np.nan).dropna()
            score = score[score != 0.0]
            if len(score) < max(min_names, 2 * per_side):
                return Book(())

            ranked = score.sort_values()
            ordered_long = list(ranked.index)
            ordered_short = list(reversed(ordered_long))
            longs = ordered_long[:per_side]
            shorts = ordered_short[:per_side]

            # Rank hysteresis: incumbents keep their slot while they remain
            # inside a wider rank band on the same side.  This trims turnover
            # without fading or blending the signal, and is a pure cost control.
            if hold_buffer > 0:
                prev = getattr(ctx, "previous_book", None)
                if prev is not None:
                    prev_long = [p.symbol for p in prev.positions if p.weight > 0.0]
                    prev_short = [p.symbol for p in prev.positions if p.weight < 0.0]

                    def pick(ordered, incumbents):
                        chosen = [
                            s for i, s in enumerate(ordered)
                            if i < per_side + hold_buffer and s in incumbents
                        ][:per_side]
                        for s in ordered:
                            if len(chosen) >= per_side:
                                break
                            if s not in chosen:
                                chosen.append(s)
                        return chosen

                    longs = pick(ordered_long, set(prev_long))
                    shorts = pick(ordered_short, set(prev_short))
            if set(longs).intersection(shorts):
                return Book(())

            # Equal weights keep effective breadth at the full name count and
            # every symbol's share of gross far below the concentration limit.
            unit = 1.0 / (2.0 * per_side)
            spread = (
                logc[longs].diff().tail(vol_hours).fillna(0.0).mean(axis=1)
                - logc[shorts].diff().tail(vol_hours).fillna(0.0).mean(axis=1)
            )
            spread_vol = float(spread.std(ddof=1) * math.sqrt(24.0 * 365.0))
            gross = max_gross
            if np.isfinite(spread_vol) and spread_vol > 1e-6:
                gross = min(max_gross, vol_target / spread_vol)
            if not np.isfinite(gross) or gross <= 1e-6:
                return Book(())
            weight = gross * unit
            if weight <= 0.0:
                return Book(())

            if hold_weeks > 1:
                prev = getattr(ctx, "previous_book", None)
                now = pd.Timestamp(ctx.decision_time)
                last = self._last_trade_week
                if prev is not None and last is not None and len(prev.positions) > 0:
                    gap = (now - pd.Timestamp(last)).total_seconds() / (7.0 * 24.0 * 3600.0)
                    if gap < hold_weeks - 0.5:
                        return prev
                self._last_trade_week = now

            target = {symbol: float(weight) for symbol in longs}
            target.update({symbol: -float(weight) for symbol in shorts})

            # Optional turnover control: blend the fresh target with the
            # previously held book, then rescale to the same gross.  This is a
            # cost/robustness control, not a second signal: the ranking and
            # signs still come only from the funding-surprise reversal.
            if persistence > 0.0:
                prev = getattr(ctx, "previous_book", None)
                if prev is not None:
                    raw = {s: (1.0 - persistence) * w for s, w in target.items()}
                    for pos in prev.positions:
                        s = pos.symbol
                        if s in common and np.isfinite(pos.weight):
                            raw[s] = raw.get(s, 0.0) + persistence * float(pos.weight)
                    total = sum(abs(v) for v in raw.values())
                    if total > 1e-9:
                        scale = gross / total
                        floor = 0.15 * unit * scale
                        target = {
                            s: v * scale
                            for s, v in raw.items()
                            if abs(v) * scale >= floor
                        }
                        if len(target) > int(ctx.limits.max_positions):
                            keep = sorted(target, key=lambda s: -abs(target[s]))[: int(ctx.limits.max_positions)]
                            target = {s: target[s] for s in keep}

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

    return FundingSurpriseReversal()
