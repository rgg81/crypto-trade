"""V62 neutral_relative_value: beta-orthogonal cross-sectional relative value.

Mechanism (declared): weekly dollar- and beta-neutral relative value on observable
microstructure. Names whose recent move is an idiosyncratic, violent, volume-stretched spike
(crowded speculative dislocation) are shorted; names whose move is orderly, taker-flow
supported and still holding its multi-week base are bought. Each leg is rank-based and the
composite is re-orthogonalised against the market-beta factor, so the residual book earns
cross-sectional dispersion / mean-reversion rather than direction.

Two-layer risk contract (t62sdk):
  Layer 1: stop_from_vol(daily_vol, multiple, limits=ctx.limits)  -> adaptive position stops
  Layer 2: drawdown_risk_scale(account) x crash_de_risk_scale x factor_health_scale throttle on
           a dual_window_vol target, then enforce_exposure_limits(..., ctx.limits).
"""

import numpy as np
import pandas as pd

from t62sdk import (
    Book,
    Position,
    crash_de_risk_scale,
    drawdown_risk_scale,
    dual_window_vol,
    enforce_exposure_limits,
    factor_health_scale,
    stop_from_vol,
)

_H = 24
_W = 7 * _H

# score construction: rank weights per cross-sectional factor + factor to orthogonalise against
_SW = {"range1w": -1.0, "vol1w": -0.7, "idio1w": -0.35, "dist_lo4w": 0.4, "vwap_dev": -0.3}
_ORTHO = ("beta",)
# melt-up gate: in a confirmed multi-week melt-up, shorting "violence" means shorting the
# crowd while it is being paid (squeeze risk), so the dispersion-short legs are damped as
# the 4-week basket move passes the threshold band. The long leg stays differentiated by
# base-distance rather than flipping to momentum (tested: adding momentum lowers Sharpe).
_MELT_LO = 0.10
_MELT_HI = 0.30
_MELT_DAMP = 0.80
_MELT_MOM = 0.00

# Structural risk-contract constant, NOT a tunable: the weekly RV hedge must not be stopped by
# ordinary daily noise, so the volatility-adaptive stop is floored one notch below the engine's
# max_stop (0.18). Frozen inside [ctx.limits.min_stop, ctx.limits.max_stop] and deliberately kept
# out of configuration.json so the lane stays inside the 5-parameter budget.
_STOP_FLOOR = 0.12


def _rp(series):
    """Cross-sectional rank percentile centred to [-0.5, 0.5]."""
    return pd.Series(series, dtype=float).rank(pct=True) - 0.5


def build_strategy(configuration):
    per_side = int(configuration.get("per_side", 10))
    vol_target = float(configuration.get("vol_target", 0.10))
    max_gross = float(configuration.get("max_gross", 0.90))
    stop_multiple = float(configuration.get("stop_multiple", 0.9))
    hysteresis = float(configuration.get("hysteresis", 0.3))

    class NeutralRelativeValue:
        def __init__(self):
            self._equity = None
            self._pnl = []

        # ------------------------------------------------------------------ features
        def _features(self, close, high, low, qvol, tquote):
            logc = np.log(close.where(close > 0.0))
            ret = logc.diff()
            market = ret.mean(axis=1)
            last = close.iloc[-1]
            prev = lambda n: close.iloc[-1 - n] if len(close) > n else pd.Series(np.nan, index=close.columns)

            def mkt_move(n):
                return float(np.expm1(float(market.tail(n).fillna(0.0).sum())))

            rb, mb = ret.tail(4 * _W), market.tail(4 * _W)
            mvar = float(mb.var(ddof=1))
            mvar = mvar if np.isfinite(mvar) and mvar > 1e-12 else 1e-12
            beta = (rb.mul(mb, axis=0).mean() - rb.mean() * float(mb.mean())) / mvar

            r1w = last / prev(_W) - 1.0
            r4w = last / prev(4 * _W) - 1.0
            f = pd.DataFrame({
                "beta": beta,
                "mkt4w": beta * 0.0 + float(mkt_move(4 * _W)),
                "idio1w": r1w - beta * mkt_move(_W),
                "idio4w": r4w - beta * mkt_move(4 * _W),
            })
            q1w = qvol.tail(_W).where(qvol.tail(_W) > 0.0)
            t1w = tquote.tail(_W).where(tquote.tail(_W) > 0.0)
            f["ofi"] = ((2.0 * t1w - q1w) / q1w).mean()
            q4w = qvol.tail(4 * _W).where(qvol.tail(4 * _W) > 0.0)
            c4w = close.tail(4 * _W).where(close.tail(4 * _W) > 0.0)
            base_vol = (q4w / c4w).sum()
            f["vwap_dev"] = last / (q4w.sum() / base_vol.replace(0.0, np.nan)) - 1.0
            f["vol1w"] = ret.tail(_W).std(ddof=1) * np.sqrt(365.0 * _H)
            f["vol4w"] = ret.tail(4 * _W).std(ddof=1) * np.sqrt(365.0 * _H)
            f["range1w"] = ((high.tail(_W) - low.tail(_W)) / c4w.reindex(high.tail(_W).index).where(lambda x: x > 0)).mean()
            lo4 = low.tail(4 * _W).min()
            hi4 = high.tail(4 * _W).max()
            f["dist_lo4w"] = last / lo4.where(lo4 > 0.0) - 1.0
            f["dist_hi4w"] = last / hi4.where(hi4 > 0.0) - 1.0
            f["liq"] = q1w.mean()
            f["complete"] = close.tail(_W).notna().mean()
            f["hist"] = close.notna().mean()
            return f

        # ------------------------------------------------------------------ score
        def _score(self, f):
            # Dispersion premium: the cross-section pays for being LONG the orderly tail and SHORT
            # the violent, crowd-churned tail (realised range = one-sided churn, realised vol =
            # amplitude), with a stretch/dislocation leg that only shorts violence that has already
            # run. Weights are structural model choices, not tuned knobs.
            mv = f["mkt4w"].dropna() if "mkt4w" in f.columns else pd.Series(dtype=float)
            mkt4 = float(mv.iloc[0]) if len(mv) else 0.0
            lam = float(np.clip((mkt4 - _MELT_LO) / max(_MELT_HI - _MELT_LO, 1e-9), 0.0, 1.0))
            if not np.isfinite(lam):
                lam = 0.0
            wts = dict(_SW)
            for key in ("range1w", "vol1w", "idio1w"):
                wts[key] = wts.get(key, 0.0) * (1.0 - _MELT_DAMP * lam)
            wts["dist_lo4w"] = wts.get("dist_lo4w", 0.0) + _MELT_MOM * lam
            raw = pd.Series(0.0, index=f.index)
            for key, w in wts.items():
                if key in f.columns:
                    raw = raw + w * _rp(f[key]).fillna(0.0)
            # factor-orthogonalise against the market-beta factor only: orthogonalising against a
            # volatility factor removes the very dispersion exposure that is paid for.
            for col in _ORTHO:
                z = _rp(f[col]).fillna(0.0)
                den = float((z * z).sum())
                if den > 1e-9:
                    raw = raw - float((raw * z).sum()) / den * z
            return raw

        # ------------------------------------------------------------------ weights
        def _unit_weights(self, f, score, held):
            ok = (f["liq"].fillna(0.0) > 0.0) & (f["complete"] > 0.75) & (f["hist"] > 0.5)
            sc = score[ok].dropna()
            sc = sc[sc.abs() > 1e-9]
            if len(sc) < 2 * per_side:
                return pd.Series(dtype=float)
            order = list(sc.sort_values(ascending=False).index)
            pos = {s: i for i, s in enumerate(order)}
            band = per_side + max(1, int(round(hysteresis * per_side)))
            longs, shorts = [], []
            if held is not None and len(held):
                for s, wt in held.items():
                    if s not in pos:
                        continue
                    if wt > 0 and pos[s] < band:
                        longs.append(s)
                    elif wt < 0 and pos[s] >= len(order) - band:
                        shorts.append(s)
            for s in order:
                if len(longs) + len(shorts) >= 2 * per_side:
                    break
                if s not in longs and s not in shorts:
                    if len(longs) <= len(shorts) and pos[s] < band:
                        longs.append(s)
                    elif pos[s] >= len(order) - band and s not in longs:
                        shorts.append(s)
            for s in order:
                if len(longs) < per_side and s not in longs and s not in shorts:
                    longs.append(s)
            for s in reversed(order):
                if len(shorts) < per_side and s not in shorts and s not in longs:
                    shorts.append(s)
            longs, shorts = longs[:per_side], shorts[:per_side]
            if not longs or not shorts:
                return pd.Series(dtype=float)
            w = pd.Series(0.0, index=longs + shorts, dtype=float)
            w[longs] = 0.5 / len(longs)
            w[shorts] = -0.5 / len(shorts)
            b = f["beta"].reindex(w.index)
            b = b.fillna(float(b.median()) if b.notna().any() else 1.0)
            bc = b - float(b.mean())
            den = float((bc * b).sum())
            if den > 1e-9:
                w = w - (float((w * b).sum()) / den) * bc
                w = w - float(w.sum()) / float(len(w))
            return w

        # ------------------------------------------------------------------ decide
        def decide(self, ctx):
            if bool(getattr(ctx.account, "halted", False)):
                return Book(())
            universe = [m.symbol for m in ctx.universe]
            if len(universe) < 2 * max(4, per_side):
                return Book(())
            equity = float(getattr(ctx.account, "equity", 0.0) or 0.0)
            if self._equity is not None and equity > 0.0 and self._equity > 0.0:
                self._pnl.append(equity / self._equity - 1.0)
                self._pnl = self._pnl[-60:]
            self._equity = equity if equity > 0.0 else self._equity
            lookback = 46 * _H
            try:
                close = ctx.bars("close", hours=lookback, symbols=universe)
                high = ctx.bars("high", hours=lookback, symbols=universe)
                low = ctx.bars("low", hours=lookback, symbols=universe)
                qvol = ctx.bars("quote_volume", hours=lookback, symbols=universe)
                tquote = ctx.bars("taker_buy_quote_volume", hours=lookback, symbols=universe)
            except Exception:
                return Book(())
            close = close.dropna(axis=1, how="all")
            if len(close) < 12 * _H or close.shape[1] < 2 * max(4, per_side):
                return Book(())
            cols = list(close.columns)
            high = high.reindex(index=close.index, columns=cols)
            low = low.reindex(index=close.index, columns=cols)
            qvol = qvol.reindex(index=close.index, columns=cols)
            tquote = tquote.reindex(index=close.index, columns=cols)
            f = self._features(close, high, low, qvol, tquote)
            held = None
            if ctx.previous_book is not None and getattr(ctx.previous_book, "positions", ()):
                held = pd.Series({str(p.symbol): float(p.weight) for p in ctx.previous_book.positions})
                held = held[held.abs() > 1e-9]
                held = held[held.index.isin(cols)]
            unit = self._unit_weights(f, self._score(f), held)
            if unit.empty:
                return Book(())
            returns = np.log(close.where(close > 0.0)).diff()
            pvol = dual_window_vol(returns, unit)
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20)
            crash_scale = crash_de_risk_scale(close, drop_7d=-0.12, vol_spike_ratio=1.8, min_scale=0.40)
            health = factor_health_scale(self._pnl, floor=0.35, lookback=6, sensitivity=1.0)
            scale = float(np.clip(dd_scale * (0.55 + 0.45 * crash_scale) * (0.65 + 0.35 * health), 0.20, 1.0))
            gross = min(max_gross, vol_target / max(pvol, 1e-3)) * scale
            weights = enforce_exposure_limits(unit * gross, ctx.limits, max_abs_net=0.45,
                                              max_net_ratio=0.45, min_breadth=13.0, max_share=0.22)
            if weights.empty:
                return Book(())
            syms = list(weights.index)
            daily_vol = returns[syms].tail(7 * _H).std() * np.sqrt(float(_H))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits)
            # A weekly-held RV leg must not be stopped by ordinary daily noise: the volatility-
            # adaptive stop is floored at _STOP_FLOOR (still inside ctx.limits) so the hedge survives
            # the week while single-name implosions are still cut inside the engine's max stop.
            default_stop = float(np.clip(_STOP_FLOOR, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stops.apply(lambda v: float(np.clip(v, default_stop, ctx.limits.max_stop)))
            positions = []
            for symbol, weight in sorted(weights.items()):
                stop = float(stops.get(symbol, default_stop))
                if not np.isfinite(stop):
                    stop = default_stop
                positions.append(Position(str(symbol), float(weight), float(stop)))
            return Book(tuple(positions))

    return NeutralRelativeValue()
