"""V62 neutral_relative_value: multi-scale orderflow-imbalance relative value.

MECHANISM (declared family: neutral_relative_value)
  Cross-sectional relative value from OBSERVABLE MICROSTRUCTURE only:
    1. persistent taker-buy quote imbalance (slow + fast scale) -- aggressive demand that has
       not yet been absorbed into price continues to be re-priced,
    2. trade-size intensity log(quote_volume / trades) -- large-print (informed/institutional)
       flow persists, retail micro-print flow decays,
    3. residual dispersion: idiosyncratic (market-removed) realised volatility not explained by
       flow is rich; the book is short "loud but empty" names and long "quiet but bought" names.
  Score = 0.60 z(imb_slow) + 0.40 z(imb_fast) + 0.35 z(size) - 0.45 z(dispersion_excess)
  The book is dollar- AND beta-neutral (short leg rescaled on realised beta), traded inside a
  no-trade deadband so doubled costs still leave economics intact.

WHY STOP MATTER HERE (falsifiable, see NOTES.md): crypto weekly MEAN returns are dominated by
rare lottery pumps concentrated in the "loud" bucket, while the ORDERFLOW signal predicts the
MEDIAN. Layer-1 volatility-adaptive stops truncate exactly that pump tail on the short leg,
which is what converts a positive rank-IC signal into positive mean P&L.

TWO-LAYER "NO-SURPRISE" RISK CONTROL
  Layer 1: stop_from_vol(daily_vol, multiple, limits=ctx.limits) -> [min_stop, max_stop].
  Layer 2: drawdown_risk_scale(ctx.account) * crash_de_risk_scale(basket) *
           factor_health_scale(own weekly P&L), dual_window_vol targeting, and
           enforce_exposure_limits(..., ctx.limits) for gross/net/net-to-gross/breadth/share.
"""

import math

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

# ---- fixed structural constants (design choices, not tunables) ------------------------------
FAST_DIV = 4.0          # fast orderflow window = flow_hours / FAST_DIV
W_SLOW = 0.60           # slow taker-imbalance leg
W_FAST = 0.40           # fast taker-imbalance leg
W_SIZE = 0.35           # trade-size intensity leg
W_DISP = 0.45           # unexplained residual-dispersion penalty leg
W_UNABSORBED = 0.15     # price-absorption offset (flow not yet in price)
MAX_GROSS = 0.85
MIN_GROSS = 0.20        # participation is an obligation: never fully flat on a live tape
BETA_LO, BETA_HI = 0.55, 1.80
GROSS_BAND = 0.09       # hysteresis on the gross scalar
SOFT_DD, HARD_DD, DD_FLOOR = 0.04, 0.09, 0.20
MIN_COVERAGE = 0.55     # fraction of the window a name must have traded to be scored


def _zscores(arr):
    out = np.asarray(arr, dtype=float)
    mu = np.nanmean(out)
    sd = np.nanstd(out)
    if not np.isfinite(sd) or sd <= 1e-12:
        return np.zeros(out.shape, dtype=float)
    out = (out - mu) / sd
    return np.clip(np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0), -3.0, 3.0)


def build_strategy(configuration):
    cfg = configuration if isinstance(configuration, dict) else {}
    flow_hours = int(cfg.get("flow_hours", 1008))
    per_side = int(cfg.get("per_side", 12))
    vol_target = float(cfg.get("vol_target", 0.11))
    stop_multiple = float(cfg.get("stop_multiple", 3.0))
    deadband = float(cfg.get("deadband", 0.16))

    class OrderflowRelativeValue:

        def __init__(self):
            self._equity = []
            self._gross = 0.0

        def fit(self, training):
            return None

        # -------------------------------------------------------------- microstructure factors
        def _features(self, close, qvol, tbq, trades, slow_w, fast_w):
            px = close.where(np.isfinite(close) & (close > 0.0))
            ret = np.log(px).diff()
            market = ret.mean(axis=1)
            resid = ret.sub(market, axis=0)

            qb = qvol.where(np.isfinite(qvol) & (qvol > 0.0))
            signed = (2.0 * (tbq.where(np.isfinite(tbq)) / qb) - 1.0).clip(-1.0, 1.0)
            slow_imb = signed.tail(slow_w).mean()
            fast_imb = signed.tail(fast_w).mean()

            avg_print = qb / trades.where(np.isfinite(trades) & (trades > 0.0))
            size = np.log(avg_print.where(np.isfinite(avg_print) & (avg_print > 0.0))).tail(slow_w).mean()

            rv = resid.tail(slow_w).std(ddof=1) * math.sqrt(24.0 * 365.0)
            disp_excess = rv / (1.0 + 4.0 * slow_imb.abs())

            mv = market.tail(slow_w).to_numpy(dtype=float)
            rv_arr = resid.tail(slow_w).to_numpy(dtype=float)
            mu_m = float(np.nanmean(mv)) if np.isfinite(mv).any() else 0.0
            mu_r = np.nanmean(rv_arr, axis=0)
            mu_r = np.where(np.isfinite(mu_r), mu_r, 0.0)
            m0 = np.where(np.isfinite(mv), mv - mu_m, 0.0)
            r0 = np.where(np.isfinite(rv_arr), rv_arr - mu_r, 0.0)
            cov = (r0 * m0[:, None]).sum(axis=0)
            var = float((m0 * m0).sum())
            bvals = cov / max(var, 1e-12)
            beta = pd.Series(bvals, index=close.columns).replace([np.inf, -np.inf], np.nan).fillna(1.0).clip(0.05, 2.5)

            move = (px.iloc[-1] / px.iloc[-slow_w] - 1.0)
            rows_ok = signed.tail(slow_w).notna().sum() >= int(MIN_COVERAGE * slow_w)
            score = pd.Series(
                W_SLOW * _zscores(slow_imb.to_numpy(dtype=float))
                + W_FAST * _zscores(fast_imb.to_numpy(dtype=float))
                + W_SIZE * _zscores(size.to_numpy(dtype=float))
                - W_DISP * _zscores(disp_excess.to_numpy(dtype=float))
                - W_UNABSORBED * _zscores(move.to_numpy(dtype=float)),
                index=close.columns, dtype=float)
            score[~np.asarray(rows_ok, dtype=bool)] = np.nan
            daily_vol = ret.tail(7 * 24).std(ddof=1) * math.sqrt(24.0)
            ann_vol = ret.tail(slow_w).std(ddof=1) * math.sqrt(24.0 * 365.0)
            return score, ret, beta, daily_vol, ann_vol, px

        # ---------------------------------------------------------------- leg construction
        def _unit_weights(self, score, beta, ann_vol, rank_buffer):
            s = score.dropna()
            if len(s) < 2 * per_side:
                return pd.Series(dtype=float)
            order = s.sort_values(ascending=False)
            wide = min(len(order), int(math.ceil(per_side * rank_buffer)))
            longs = list(order.index[:per_side])
            shorts = list(order.index[-per_side:])
            long_allow = set(order.index[:wide]) | set(longs)
            short_allow = set(order.index[-wide:]) | set(shorts)
            risk = ann_vol.reindex(order.index).fillna(0.8).clip(0.15, 3.5)
            inv = 1.0 / risk
            tilt = pd.Series(np.clip(0.45 + 0.55 * _zscores(order.abs().to_numpy(dtype=float)) / 3.0,
                                      0.4, 1.6), index=order.index)
            w = pd.Series(0.0, index=order.index, dtype=float)
            for leg, allow, sign in ((longs, long_allow, 1.0), (shorts, short_allow, -1.0)):
                piece = (inv.reindex(leg).abs() * tilt.reindex(leg).abs())
                total = float(piece.sum())
                if total <= 1e-12:
                    return pd.Series(dtype=float)
                w.loc[leg] = sign * 0.5 * (piece / total)
            pos = w[w > 0]
            neg = w[w < 0]
            if pos.empty or neg.empty:
                return pd.Series(dtype=float)
            # joint projection: remove BOTH dollar tilt and beta tilt (least-squares on the
            # two constraints) instead of rescaling one leg, so |net|/gross stays tight.
            b = beta.reindex(w.index).to_numpy(dtype=float)
            x = w.to_numpy(dtype=float)
            s_beta = float((x * b).sum())
            s_one = float(x.sum())
            bb = float((b * b).sum())
            bo = float(b.sum())
            nn = float(len(b))
            mat = np.array([[bb, bo], [bo, nn]], dtype=float)
            rhs = np.array([s_beta, s_one], dtype=float)
            try:
                lam = np.linalg.solve(mat, rhs)
            except np.linalg.LinAlgError:
                lam = np.array([0.0, s_one / nn])
            x = x - lam[0] * b - lam[1]
            w = pd.Series(x, index=w.index)
            keep = w.abs() > 0.01 * float(np.abs(w).max())
            w = w[keep]
            # second projection pass after the tiny-name filter, then GLOBAL rescale so both
            # constraints (dollar-neutral, beta-neutral) survive normalisation.
            b = beta.reindex(w.index).to_numpy(dtype=float)
            x = w.to_numpy(dtype=float)
            mat = np.array([[float((b * b).sum()), float(b.sum())],
                            [float(b.sum()), float(len(b))]], dtype=float)
            rhs = np.array([float((x * b).sum()), float(x.sum())], dtype=float)
            try:
                lam = np.linalg.solve(mat, rhs)
            except np.linalg.LinAlgError:
                lam = np.zeros(2)
            x = x - lam[0] * b - lam[1]
            w = pd.Series(x, index=w.index)
            pos = w[w > 0]
            neg = w[w < 0]
            if len(pos) < 3 or len(neg) < 3:
                return pd.Series(dtype=float)
            tot = float(w.abs().sum())
            if tot > 1e-12:
                w = w / tot
            w = w[w.abs() > 1e-9]
            w.attrs["allow"] = (long_allow, short_allow)
            return w

        # ------------------------------------------------------------------------- decision
        def decide(self, ctx):
            limits = ctx.limits
            if getattr(ctx.account, "halted", False):
                return Book(())
            universe = [str(m.symbol) for m in ctx.universe]
            if len(universe) < 10:
                return Book(())
            slow_w = max(240, min(flow_hours, 17520))
            fast_w = max(48, int(slow_w / FAST_DIV))
            span = min(17520, slow_w + 720)
            try:
                close = ctx.bars("close", hours=span, symbols=universe)
                qvol = ctx.bars("quote_volume", hours=span, symbols=universe)
                tbq = ctx.bars("taker_buy_quote_volume", hours=span, symbols=universe)
                trades = ctx.bars("trades", hours=span, symbols=universe)
            except Exception:
                return Book(())
            if close.shape[0] < slow_w or close.shape[1] < 10:
                return Book(())
            score, ret, beta, daily_vol, ann_vol, px = self._features(
                close, qvol, tbq, trades, slow_w, fast_w)

            unit = self._unit_weights(score, beta, ann_vol, 1.5)
            if unit.empty:
                return Book(())

            # ---- layer 2: causal throttle stack
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=SOFT_DD, hard_dd=HARD_DD,
                                           min_scale=DD_FLOOR)
            crash = crash_de_risk_scale(px, drop_7d=-0.12, vol_spike_ratio=1.8, min_scale=0.55)
            eq = getattr(ctx.account, "equity", None)
            if eq is not None and np.isfinite(float(eq)):
                self._equity.append(float(eq))
            if len(self._equity) > 4:
                curve = pd.Series(self._equity, dtype=float)
                weekly = curve.pct_change(24 * 7).dropna()
            else:
                weekly = pd.Series(dtype=float)
            health = factor_health_scale(weekly, floor=0.35, lookback=6, sensitivity=1.0)
            pv = dual_window_vol(ret, unit)
            raw_gross = float(np.clip(vol_target * dd_scale * min(crash, health) / max(pv, 1e-6),
                                      MIN_GROSS, MAX_GROSS))
            if self._gross > 0.0 and abs(raw_gross - self._gross) < GROSS_BAND:
                raw_gross = self._gross

            weights = unit * raw_gross

            # ---- no-trade deadband against the previous executed book
            pb = getattr(ctx, "previous_book", None)
            if pb is not None and deadband > 0.0:
                try:
                    prev = {str(p.symbol): (float(p.weight), float(p.stop)) for p in pb.positions}
                except Exception:
                    prev = {}
                if prev:
                    band = deadband * max(raw_gross, 0.25)

                    allow = unit.attrs.get("allow", (set(), set()))
                    keep_long, keep_short = allow
                    merged = {}
                    for sym, (old_w, _old_s) in prev.items():
                        in_new = sym in weights.index
                        still_ok = (old_w > 0 and sym in keep_long) or (old_w < 0 and sym in keep_short)
                        if in_new and still_ok and abs(float(weights.loc[sym]) - old_w) <= band:
                            merged[sym] = old_w
                        elif (not in_new) and still_ok and abs(old_w) >= 0.004:
                            merged[sym] = old_w
                    for sym in weights.index:
                        if sym not in merged:
                            merged[sym] = float(weights.loc[sym])
                    weights = pd.Series(merged, dtype=float)
                    tot = float(weights.abs().sum())
                    if tot > MAX_GROSS:
                        weights = weights * (MAX_GROSS / tot)

            weights = enforce_exposure_limits(weights, limits)
            if weights.empty:
                return Book(())
            self._gross = float(weights.abs().sum())

            default_stop = float(np.clip(0.10, limits.min_stop, limits.max_stop))
            stops = stop_from_vol(daily_vol.reindex(weights.index), stop_multiple,
                                  limits=limits).fillna(default_stop)
            positions = tuple(
                Position(str(sym), float(wt), float(min(max(stops.get(sym, default_stop),
                                                            limits.min_stop), limits.max_stop)))
                for sym, wt in sorted(weights.items(), key=lambda kv: str(kv[0]))
                if abs(float(wt)) > 1e-6)
            if not positions:
                return Book(())
            return Book(positions)

    return OrderflowRelativeValue()
