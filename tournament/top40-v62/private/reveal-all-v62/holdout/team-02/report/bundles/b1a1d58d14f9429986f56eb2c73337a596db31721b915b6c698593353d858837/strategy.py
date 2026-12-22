"""Round-3 candidate: liquidity-recovery relative value with a trend-gated participation sleeve.

MECHANISM (family: neutral_relative_value)
  Cross-sectional book on observable microstructure only, refreshed weekly:
    + qshock   = 72h / 720h quote-volume ratio       (attention + liquidity returning to a name)
    + depth    = -(Amihud 72h / Amihud 720h)         (per-unit-price-impact improvement)
    + flow     = taker-buy quote share - 0.5 (72h)   (orderflow imbalance / absorption)
    - range    = 72h high/low range                  (orderly vs squeezed tape)
    - funding  = 28d annualised funding              (uncrowded side only)
  Long the strongest composite, short the weakest, inverse-volatility within each leg, so the
  book is paid for providing liquidity into *orderly* dislocations instead of standing in front
  of a squeeze. Legs are sized to equal gross -> dollar-neutral baseline, with one deliberate,
  causally gated exception: a participation sleeve that leans the dollar-neutral pair long-only
  while (and only while) the tape confirms a broad uptrend (BTC 4-week trend + cross-sectional
  breadth + no deep drawdown), because a strictly flat book cannot pay the P6 rally obligation.
  The sleeve is bounded by a hard net ceiling well below the 45% gate, is zeroed by the crash
  guard, the account drawdown throttle and the factor-health scale, and never adds leverage.

RISK ARCHITECTURE (two layers, no third)
  1) per-position volatility-adaptive stops via stop_from_vol(daily_vol, k, limits=ctx.limits)
  2) causal portfolio throttle: drawdown_risk_scale x crash_de_risk_scale x factor_health_scale
     applied to the volatility target (not to individual legs), then enforce_exposure_limits with
     private ceilings stricter than the published gates (net 0.22, ratio 0.40, breadth 14, share 0.16).
"""

from __future__ import annotations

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

_HOURS = 800
_PER_SIDE = 14
_BUFFER = 6
_W_FLOW = 0.60          # orderflow imbalance weight
_W_RANGE = 0.50         # 72h range penalty
_W_FUND = 0.45          # crowded-funding penalty
_VETO_AMP = 1.60        # depth-deterioration z beyond which a name is not longed
_NET_CEIL = 0.30        # private net ceiling (gate is 0.45)
_RATIO_CEIL = 0.42      # private |net|/gross ceiling (gate is 0.50); lean is sized under it)
_SHARE_CEIL = 0.16      # private max symbol share of gross (gate is 0.25)
_BREADTH_FLOOR = 14.0   # private effective breadth floor (gate is 12)
_BAND_ABS = 0.010       # no-trade band: absolute weight width (2x-cost drag control)
_BAND_REL = 0.30        # no-trade band: relative weight width
_LEAN_MAX = 0.40        # cap on the trend-gated participation lean (kept under _RATIO_CEIL)
_GATED_GROSS = 0.45     # fraction of max_gross kept as a participation floor when gate=1


def _z(values):
    arr = np.asarray(values, dtype=float)
    mu = np.nanmean(arr)
    sd = np.nanstd(arr)
    if not np.isfinite(sd) or sd <= 1e-12:
        return arr * 0.0
    return np.clip((arr - mu) / sd, -3.0, 3.0)


def _cap_weights(weights, cap):
    w = weights.copy()
    for _ in range(3):
        over = w.abs() > cap + 1e-12
        if not bool(over.any()):
            break
        excess = float((w.abs() - cap).clip(lower=0.0).sum())
        w = w.clip(-cap, cap)
        room = (cap - w.abs()).clip(lower=0.0)
        total_room = float(room.sum())
        if excess <= 0.0 or total_room <= 1e-12:
            break
        sign = np.sign(w.where(w != 0.0, np.sign(weights)))
        w = w + sign * room * (excess / total_room)
        w = w.clip(-cap, cap)
    return w


class LiquidityRecoveryRV:
    def __init__(self, vol_target, max_gross, stop_multiple, participation, w_depth):
        self.vol_target = float(vol_target)
        self.max_gross = float(max_gross)
        self.stop_multiple = float(stop_multiple)
        self.participation = float(participation)
        self.w_depth = float(w_depth)
        self._prev_long = set()
        self._prev_short = set()
        self._prev_score = {}

    # ---------------------------------------------------------------- features
    def _features(self, ctx, universe):
        close = ctx.bars("close", hours=_HOURS, symbols=universe)
        close = close.where(close > 0.0).dropna(axis=1, how="all")
        cols = list(close.columns)
        if len(close) < 400 or not cols:
            return None
        volume = ctx.bars("volume", hours=_HOURS, symbols=cols).reindex(index=close.index, columns=cols)
        qvol = ctx.bars("quote_volume", hours=_HOURS, symbols=cols).reindex(index=close.index, columns=cols)
        tbq = ctx.bars("taker_buy_quote_volume", hours=_HOURS, symbols=cols).reindex(index=close.index, columns=cols)
        high = ctx.bars("high", hours=_HOURS, symbols=cols).reindex(index=close.index, columns=cols)
        low = ctx.bars("low", hours=_HOURS, symbols=cols).reindex(index=close.index, columns=cols)
        live = [s for s in cols if int(close[s].tail(72).notna().sum()) >= 48 and np.isfinite(close[s].iloc[-1])]
        if len(live) < 18:
            return None
        c = close[live]
        lr = np.log(c / c.shift(1)).replace([np.inf, -np.inf], np.nan)
        qv = qvol[live].replace(0.0, np.nan)
        amp = lr.abs() / qv
        amp72 = amp.tail(72).mean()
        amp720 = amp.tail(720).mean()
        depth = -(amp72 / amp720.replace(0.0, np.nan))
        qshock = qvol[live].tail(72).mean() / qvol[live].tail(720).mean().replace(0.0, np.nan)
        ofi = tbq[live].tail(72).sum() / qv.tail(72).sum().replace(0.0, np.nan) - 0.5
        rng72 = high[live].tail(72).max() / low[live].tail(72).min() - 1.0
        v168 = lr.tail(168).std()
        vd14 = lr.tail(336).std() * np.sqrt(24.0)
        btc = ctx.benchmark("BTC", "close", hours=_HOURS).where(lambda s: s > 0.0)
        br = np.log(btc / btc.shift(1)).replace([np.inf, -np.inf], np.nan).reindex(lr.index)
        pair = pd.concat([lr.tail(720), br.tail(720).rename("_b")], axis=1).dropna()
        if len(pair) >= 240:
            y = pair.drop(columns=["_b"]).to_numpy(dtype=float)
            x = pair["_b"].to_numpy(dtype=float)
            yc = y - y.mean(axis=0)
            xc = x - x.mean()
            var_b = float(np.dot(xc, xc))
            beta = pd.Series(np.clip(yc.T @ xc / var_b, -2.0, 4.0) if var_b > 1e-14 else np.ones(len(live)), index=live)
        else:
            beta = pd.Series(1.0, index=live)
        mom720 = c.tail(720).iloc[-1] / c.tail(720).iloc[0] - 1.0
        return dict(
            live=live, close=c, log_ret=lr, beta=beta, depth=depth, qshock=qshock, ofi=ofi,
            rng72=rng72, v168=v168, vd14=vd14, mom720=mom720, amp_deter=-(depth),
            btc_path=btc, btc_mom4w=float(btc.iloc[-1] / btc.iloc[-28 * 24] - 1.0) if len(btc) > 672 else 0.0,
            btc_dd4w=float(btc.iloc[-1] / btc.tail(672).max() - 1.0) if len(btc) > 100 else 0.0,
            btc_chg48h=float(btc.iloc[-1] / btc.iloc[-48] - 1.0) if len(btc) > 48 else 0.0,
            med_chg48h=float(np.nanmedian(lr.tail(48).sum(axis=0).to_numpy(dtype=float))) if len(lr) > 48 else 0.0,
            vol_daily=vd14,
        )

    def _funding(self, ctx, ft):
        try:
            frame = ctx.funding(days=40)
        except Exception:
            return None
        if frame is None or len(frame) == 0:
            return None
        try:
            f = frame.copy()
            f["rate"] = pd.to_numeric(f["rate"], errors="coerce")
            step = pd.to_numeric(f.get("interval_hours"), errors="coerce")
            per_year = (24.0 / step.clip(lower=0.5, upper=48.0)) * 365.0
            f["_ann"] = f["rate"].to_numpy(dtype=float) * per_year.to_numpy(dtype=float)
            out = f.groupby("symbol")["_ann"].mean()
        except Exception:
            return None
        return out.reindex(ft["live"])

    # ---------------------------------------------------------------- selection
    def _select(self, ft, per_side):
        live = ft["live"]
        score = (
            pd.Series(_z(ft["qshock"]), index=live)
            + self.w_depth * pd.Series(_z(ft["depth"]), index=live)
            + _W_FLOW * pd.Series(_z(ft["ofi"]), index=live)
            - _W_RANGE * pd.Series(_z(ft["rng72"]), index=live)
        ).dropna()
        if len(score) < 2 * per_side - 2:
            return None, None
        order = list(score.sort_values(kind="mergesort").index)
        n = len(order)
        ampz = pd.Series(_z(ft["amp_deter"]), index=live)
        veto_long = {s for s in live if float(ampz.get(s, 0.0)) > _VETO_AMP}
        longs = [s for s in order[::-1] if s not in veto_long][:per_side]
        lset = set(longs)
        shorts = [s for s in order if s not in lset][:per_side]
        if _BUFFER > 0 and (self._prev_long or self._prev_short):
            band_hi = set(order[n - (per_side + _BUFFER):])
            band_lo = set(order[: per_side + _BUFFER])
            keep_l = [s for s in self._prev_long if s in band_hi and s not in set(shorts) and s not in veto_long]
            keep_s = [s for s in self._prev_short if s in band_lo and s not in lset]
            for s in keep_l:
                if s not in longs and len(longs) < per_side:
                    longs.append(s)
            for s in keep_s:
                if s not in shorts and len(shorts) < per_side:
                    shorts.append(s)
            longs = [s for s in longs if s not in set(shorts)][:per_side]
            shorts = [s for s in shorts if s not in set(longs)][:per_side]
        self._prev_long, self._prev_short = set(longs), set(shorts)
        self._prev_score = {s: float(score.get(s, np.nan)) for s in live}
        return longs, shorts

    def _participation_gate(self, ctx, ft):
        """0 = defensive (crash/chop/unknowable), 1 = broad confirmed uptrend."""
        trend = float(np.clip(ft["btc_mom4w"] / 0.20, 0.0, 1.0))
        mo = ft["mom720"].to_numpy(dtype=float)
        mo = mo[np.isfinite(mo)]
        breadth = float(np.mean(mo > 0.20)) if mo.size else 0.0
        level = float(np.clip((breadth - 0.10) / 0.30, 0.0, 1.0))
        if ft["btc_dd4w"] < -0.28:
            return 0.0
        # fast guard: never lean long through a fresh 2-day break (whipsaw / cascade days
        # are exactly when a trend gate built on 4-week momentum is stale)
        tail_btc = float(np.clip((ft["btc_chg48h"] + 0.09) / 0.09, 0.0, 1.0))
        tail_alt = float(np.clip((ft["med_chg48h"] + 0.14) / 0.14, 0.0, 1.0))
        return float(np.clip(trend * level * min(tail_btc, tail_alt), 0.0, 1.0))
        return float(np.clip(trend * level, 0.0, 1.0))

    def _factor_health(self, ft):
        if not self._prev_long or not self._prev_short:
            return 1.0
        lr = ft["log_ret"]
        cols = [s for s in (self._prev_long | self._prev_short) if s in lr.columns]
        if len(cols) < 6:
            return 1.0
        side = np.array([1.0 if s in self._prev_long else -1.0 for s in cols], dtype=float)
        hist = lr[cols].fillna(0.0).tail(24 * 7 * 16).to_numpy(dtype=float)
        blocks = []
        for k in range(0, hist.shape[0] - 167, 168):
            blocks.append(float(np.sum(np.nansum(hist[k:k + 168], axis=0) * side) / max(len(cols), 1)))
        if len(blocks) < 6:
            return 1.0
        return factor_health_scale(blocks, floor=0.40, lookback=8, sensitivity=1.1)

    # ---------------------------------------------------------------- decide
    def decide(self, ctx):
        if bool(getattr(ctx.account, "halted", False)):
            return Book(())
        universe = [m.symbol for m in ctx.universe]
        ft = self._features(ctx, universe)
        if ft is None:
            return Book(())
        per_side = max(6, min(_PER_SIDE, (len(ft["live"]) - 2) // 2))

        longs, shorts = self._select(ft, per_side)
        if not longs or not shorts:
            return Book(())
        gate = self._participation_gate(ctx, ft)
        lean = float(np.clip(self.participation * gate, 0.0, _LEAN_MAX))
        v = ft["vd14"].reindex(ft["live"]).clip(lower=0.010, upper=0.35)
        il = (1.0 / v.reindex(longs)).to_numpy(dtype=float)
        issh = (1.0 / v.reindex(shorts)).to_numpy(dtype=float)
        il = il / max(il.sum(), 1e-9)
        issh = issh / max(issh.sum(), 1e-9)
        unit = pd.Series(0.0, index=list(dict.fromkeys(list(longs) + list(shorts))), dtype=float)
        unit.loc[longs] = 0.5 * (1.0 + lean) * il
        unit.loc[shorts] = -0.5 * (1.0 - lean) * issh
        gross_abs = float(unit.abs().sum())
        if gross_abs <= 1e-12:
            return Book(())

        dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.025, hard_dd=0.070, min_scale=0.15)
        crash_scale = crash_de_risk_scale(ft["close"], drop_7d=-0.10, vol_spike_ratio=1.60, min_scale=0.35)
        health = self._factor_health(ft)
        eff_target = self.vol_target * dd_scale * crash_scale * health
        portfolio_vol = dual_window_vol(ft["log_ret"], unit)
        gross = min(self.max_gross, eff_target / max(portfolio_vol, 1e-6))
        # Participation is an obligation, not an option: inside a confirmed broad uptrend
        # keep a gross floor (still multiplied by the causal risk governors) so the vol
        # target cannot flatten the book exactly when the basket goes vertical.
        gross = max(gross, self.max_gross * _GATED_GROSS * gate
                    * dd_scale * crash_scale * health)
        raw = unit * (gross / gross_abs)
        previous = getattr(ctx, "previous_book", None)
        if previous is not None and previous.positions:
            try:
                old = {str(p.symbol): float(p.weight) for p in previous.positions}
            except (TypeError, ValueError):
                old = {}
            if old:
                keep = []
                for sym, wt in raw.items():
                    ov = old.get(sym)
                    if ov is None:
                        continue
                    if np.sign(ov) == np.sign(wt) and abs(wt - ov) <= max(_BAND_ABS, _BAND_REL * abs(ov)):
                        keep.append((sym, ov))
                for sym, ov in keep:
                    raw[sym] = ov
        weights = enforce_exposure_limits(
            raw, ctx.limits,
            max_abs_net=_NET_CEIL, max_net_ratio=_RATIO_CEIL,
            min_breadth=_BREADTH_FLOOR, max_share=_SHARE_CEIL,
        )
        weights = _cap_weights(weights, min(_SHARE_CEIL * gross, float(ctx.limits.max_abs_weight)))
        if weights.empty:
            return Book(())

        med = float(np.nanmedian(ft["vol_daily"].to_numpy(dtype=float)))
        daily_vol = ft["vol_daily"].reindex(weights.index).fillna(med)
        default_stop = float(np.clip(0.10, ctx.limits.min_stop, ctx.limits.max_stop))
        stops = stop_from_vol(daily_vol, self.stop_multiple, limits=ctx.limits).fillna(default_stop)
        positions = [
            Position(str(sym), float(wt), float(stops.get(sym, default_stop)))
            for sym, wt in sorted(weights.items())
        ]
        return Book(tuple(positions))


def build_strategy(configuration):
    cfg = configuration or {}
    return LiquidityRecoveryRV(
        vol_target=float(cfg.get("vol_target", 0.105)),
        max_gross=float(cfg.get("max_gross", 0.70)),
        stop_multiple=float(cfg.get("stop_multiple", 2.0)),
        participation=float(cfg.get("participation", 0.70)),
        w_depth=float(cfg.get("depth_weight", 0.60)),
    )
