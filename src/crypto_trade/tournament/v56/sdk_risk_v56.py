"""V56 two-layer causal risk helpers shipped inside t56sdk.

Layer 1 (per-position): volatility-adaptive stops clipped to ctx.limits ([0.03, 0.18]).
Layer 2 (portfolio): strictly causal equity-curve drawdown throttle (drawdown_risk_scale),
dual-window portfolio volatility targeting (max 7d/21d), and joint exposure projection
(|net| <= 0.45, |net|/gross <= 0.48, breadth >= 13, single-name share <= 0.22).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd


def drawdown_risk_scale(
    account,
    *,
    soft_dd: float = 0.04,
    hard_dd: float = 0.09,
    min_scale: float = 0.20,
) -> float:
    """Strictly causal portfolio drawdown throttle derived from ctx.account equity/high_water.

    Returns 1.0 while trailing account drawdown <= soft_dd, linearly scales down to min_scale
    at hard_dd, and stays at min_scale beyond hard_dd until equity recovers.
    """

    if account is None:
        return 1.0
    if bool(getattr(account, "halted", False)):
        return 0.0
    equity = getattr(account, "equity", None)
    high_water = getattr(account, "high_water", None)
    dd = None
    if equity is not None and high_water is not None:
        try:
            eq_f = float(equity)
            hw_f = float(high_water)
            if math.isfinite(eq_f) and math.isfinite(hw_f) and hw_f > 0.0:
                dd = max(0.0, 1.0 - eq_f / hw_f)
        except (TypeError, ValueError):
            dd = None
    if dd is None:
        raw = getattr(account, "drawdown", None)
        if raw is None:
            raw = getattr(account, "maximum_drawdown", 0.0)
        try:
            dd = max(0.0, float(raw))
        except (TypeError, ValueError):
            dd = 0.0
    if not math.isfinite(dd):
        return float(min_scale)
    lo = max(0.0, float(min_scale))
    if dd <= soft_dd:
        return 1.0
    if dd >= hard_dd or hard_dd <= soft_dd:
        return lo
    frac = (dd - soft_dd) / (hard_dd - soft_dd)
    return float(max(lo, min(1.0, 1.0 - frac * (1.0 - lo))))


def dual_window_vol(
    hourly_returns: pd.DataFrame,
    weights: pd.Series,
    *,
    short_hours: int = 168,
    long_hours: int = 504,
) -> float:
    """Max of short (7d) and long (21d) annualized portfolio volatility.

    Reacts immediately when realized volatility jumps instead of lagging a 21-28d window.
    """

    cols = [c for c in weights.index if c in hourly_returns.columns]
    if not cols or len(hourly_returns) < 48:
        return 0.50
    w = weights.reindex(cols).fillna(0.0).to_numpy(dtype=float)
    r = hourly_returns[cols].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    tail = r.tail(min(len(r), long_hours)).to_numpy(dtype=float)
    port = tail @ w
    ann = math.sqrt(24.0 * 365.0)
    v_long = float(np.std(port, ddof=1) * ann) if len(port) >= 24 else 0.50
    v_short = float(np.std(port[-short_hours:], ddof=1) * ann) if len(port) >= short_hours else v_long
    vol = max(v_long, v_short)
    return vol if (math.isfinite(vol) and vol > 1e-9) else 0.50


def enforce_exposure_limits(
    weights: pd.Series,
    limits,
    *,
    max_abs_net: float = 0.45,
    max_net_ratio: float = 0.48,
    min_breadth: float = 13.0,
    max_share: float = 0.22,
) -> pd.Series:
    """Project proposed weights onto gross, single-name, |net|, |net|/gross, share, and breadth caps."""

    w = pd.Series(weights, dtype=float).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    min_w = max(float(getattr(limits, "min_abs_weight", 0.0)), 1e-6)
    w = w[w.abs() >= min_w]
    if w.empty:
        return pd.Series(dtype=float)

    max_pos = int(getattr(limits, "max_positions", 40))
    if len(w) > max_pos:
        w = w.loc[w.abs().nlargest(max_pos).index]

    max_gross = float(getattr(limits, "gross", 1.0)) * 0.999
    max_w = float(getattr(limits, "max_abs_weight", 0.15)) * 0.995
    ratio_mult = (1.0 + max_net_ratio) / max(1e-6, 1.0 - max_net_ratio)

    def _cap_net(series: pd.Series) -> pd.Series:
        out = series.copy()
        for _ in range(4):
            gross = float(out.abs().sum())
            if gross <= 1e-12:
                return pd.Series(dtype=float)
            net = float(out.sum())
            pos = out > 0.0
            neg = out < 0.0
            ls = float(out[pos].sum())
            ss = float((-out[neg]).sum())
            if net > 0.0:
                target_l = min(ls, ss + max_abs_net, ss * ratio_mult)
                if ls > 0.0 and target_l < ls:
                    out.loc[pos] = out.loc[pos] * max(0.0, target_l / ls)
            elif net < 0.0:
                target_s = min(ss, ls + max_abs_net, ls * ratio_mult)
                if ss > 0.0 and target_s < ss:
                    out.loc[neg] = out.loc[neg] * max(0.0, target_s / ss)
            g2 = float(out.abs().sum())
            n2 = abs(float(out.sum()))
            if n2 <= max_abs_net + 1e-9 and (g2 <= 1e-12 or n2 / g2 <= max_net_ratio + 1e-9):
                break
        return out

    w = _cap_net(w)
    if w.empty:
        return pd.Series(dtype=float)

    eff_max_share = max(float(max_share), 1.0 / float(len(w)) + 1e-6)
    eff_min_breadth = min(float(min_breadth), float(len(w)) * 0.99)

    for _ in range(5):
        g = float(w.abs().sum())
        if g <= 1e-12:
            return pd.Series(dtype=float)
        cap_i = min(max_w, eff_max_share * g)
        w = w.clip(-cap_i, cap_i)
        g = float(w.abs().sum())
        if g <= 1e-12:
            return pd.Series(dtype=float)
        shares = (w.abs() / g).to_numpy(dtype=float)
        breadth = float(1.0 / np.sum(shares ** 2))
        if breadth >= eff_min_breadth and float(np.max(shares)) <= eff_max_share + 0.005:
            break
        eq_w = (np.sign(w) * (g / float(len(w)))).clip(-max_w, max_w)
        w = 0.65 * w + 0.35 * eq_w

    w = _cap_net(w)
    if w.empty:
        return pd.Series(dtype=float)
    w = w.clip(-max_w, max_w)
    g = float(w.abs().sum())
    if g > max_gross and g > 0.0:
        w = w * (max_gross / g)
    return w[w.abs() >= min_w]


def factor_health_scale(
    weekly_returns,
    *,
    floor: float = 0.30,
    lookback: int = 6,
    sensitivity: float = 1.0,
) -> float:
    """Smooth causal gross multiplier driven by a factor's own trailing weekly t-statistic.

    Automatically dials gross down toward ``floor`` when the strategy's own causal factor spread
    experiences a persistent losing streak (regime break or whipsaw), cutting both drawdown and
    rebalance turnover without using any future data.
    """

    lo = max(0.0, min(1.0, float(floor)))
    if weekly_returns is None:
        return 1.0
    arr = np.asarray(list(weekly_returns), dtype=float)
    arr = arr[np.isfinite(arr)]
    if lookback > 0 and len(arr) > lookback:
        arr = arr[-lookback:]
    if len(arr) < 3:
        return 1.0
    sd = float(np.std(arr, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-12:
        return 1.0 if float(np.mean(arr)) >= 0.0 else lo
    t_stat = float(np.mean(arr) / (sd / math.sqrt(float(len(arr)))))
    if not math.isfinite(t_stat):
        return 1.0
    smooth = 0.5 + 0.5 * math.tanh(float(sensitivity) * t_stat)
    return float(max(lo, min(1.0, lo + (1.0 - lo) * smooth)))


def crash_de_risk_scale(
    close,
    *,
    drop_7d: float = -0.12,
    vol_spike_ratio: float = 1.80,
    min_scale: float = 0.35,
) -> float:
    """Smooth causal gross/tilt throttle for acute market crashes and volatility spikes.

    Accepts a causal hourly ``close`` DataFrame (universe panel) or Series (benchmark). Combines
    trailing 7-day equal-weight return drop and 3-day vs 30-day realized volatility ratio.
    """

    lo = max(0.0, min(1.0, float(min_scale)))
    if close is None or len(close) < 72:
        return 1.0
    if isinstance(close, pd.DataFrame):
        clean = close.where(close > 0.0)
        log_r = np.log(clean).diff().replace([np.inf, -np.inf], np.nan).mean(axis=1).dropna()
    else:
        s = pd.Series(close, dtype=float)
        s = s.where(s > 0.0)
        log_r = np.log(s).diff().replace([np.inf, -np.inf], np.nan).dropna()
    if len(log_r) < 72:
        return 1.0

    # 1. Acute 7-day cumulative return stress
    ret_7d = float(np.expm1(log_r.tail(min(len(log_r), 168)).sum()))
    thresh = min(-0.02, float(drop_7d))
    soft_drop = 0.5 * thresh
    hard_drop = 1.5 * thresh
    if not math.isfinite(ret_7d) or ret_7d >= soft_drop:
        drop_scale = 1.0
    elif ret_7d <= hard_drop:
        drop_scale = lo
    else:
        frac = (soft_drop - ret_7d) / max(1e-9, soft_drop - hard_drop)
        drop_scale = lo + (1.0 - lo) * (1.0 - frac)

    # 2. Short-vs-medium volatility spike stress (3d vs 30d)
    tail_30d = log_r.tail(min(len(log_r), 720)).to_numpy(dtype=float)
    tail_3d = tail_30d[-72:]
    v30 = float(np.std(tail_30d, ddof=1)) if len(tail_30d) >= 72 else 0.0
    v3 = float(np.std(tail_3d, ddof=1)) if len(tail_3d) >= 24 else 0.0
    if not (math.isfinite(v30) and math.isfinite(v3) and v30 > 1e-12):
        vol_scale = 1.0
    else:
        ratio = v3 / v30
        spike = max(1.15, float(vol_spike_ratio))
        if ratio <= 1.10:
            vol_scale = 1.0
        elif ratio >= spike:
            vol_scale = lo
        else:
            frac = (ratio - 1.10) / max(1e-9, spike - 1.10)
            vol_scale = lo + (1.0 - lo) * (1.0 - frac)

    return float(max(lo, min(1.0, min(drop_scale, vol_scale))))
