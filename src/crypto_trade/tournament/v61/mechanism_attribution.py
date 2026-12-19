"""P2 mechanism registry: regime-conditional P&L attribution + declared-mechanism certification.

A book claims WHY it earns (carry/funding, trend/momentum, cross-sectional dispersion,
volatility risk premium, liquidity provision). This module splits the book's realized P&L by
funding sign, dispersion tercile, liquidity tercile and regime label, and checks the split against
the declared mechanism's theoretical sign where it should pay. "I don't know why this works" is not
a generalization claim (V54 brief P2).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .regime_evaluation import basket_daily_equity, classify_from_design

MECHANISMS = (
    "carry_funding",
    "trend_momentum",
    "cross_sectional_dispersion",
    "volatility_risk_premium",
    "liquidity_provision",
    "capital_preservation_sleeve",
)


def _monday_floor(ts):
    """Monday-00:00Z week buckets — replaces the deprecated week-offset floor/normalize.

    pandas >= 2.2 refuses floor()/normalize() on the non-fixed W offset; calendar
    arithmetic on dayofweek is exact for UTC timestamps.
    """
    idx = ts if isinstance(ts, pd.DatetimeIndex) else pd.DatetimeIndex(pd.to_datetime(ts, utc=True))
    return (idx.tz_convert("UTC") - pd.to_timedelta(idx.dayofweek, unit="D")).normalize()


def weekly_features(store, design: dict) -> pd.DataFrame:
    """Causal weekly panel: basket move, dispersion, liquidity and funding state per week."""
    close = np.load(store.root / "bars/close.npy", mmap_mode="r")
    volume = np.load(store.root / "bars/quote_volume.npy", mmap_mode="r") if (store.root / "bars/quote_volume.npy").is_file() else np.load(store.root / "bars/volume.npy", mmap_mode="r")
    hours = pd.to_datetime(np.load(store.root / "hours.npy"), unit="us", utc=True)
    weeks = _monday_floor(hours)
    uniq = pd.DatetimeIndex(sorted(set(weeks)))
    first_idx, last_idx = {}, {}
    for i, w in enumerate(weeks):
        if w not in first_idx:
            first_idx[w] = i
        last_idx[w] = i
    rows = {}
    for w in uniq:
        a, b = first_idx[w], last_idx[w]
        if b <= a:
            continue
        c0, c1 = np.asarray(close[a], dtype=float), np.asarray(close[b], dtype=float)
        ok = (c0 > 0) & (c1 > 0) & np.isfinite(c0) & np.isfinite(c1)
        if ok.sum() < 8:
            continue
        ret = (c1[ok] / c0[ok]) - 1.0
        vol = float(np.asarray(volume[b], dtype=float)[ok].mean())
        rows[w] = dict(
            basket_ret=float(np.median(ret)),
            dispersion=float(np.std(ret, ddof=1)),
            liquidity=vol,
            breadth=float((ret > 0).mean()),
        )
    feats = pd.DataFrame.from_dict(rows, orient="index").sort_index()
    # Causal terciles: rank only against strictly-past history (no look-ahead in the label).
    liq = feats["liquidity"]
    feats["liquidity_tercile"] = np.nan
    for i in range(len(feats)):
        hist = liq.iloc[max(0, i - 52) : i]
        if len(hist) >= 12:
            v = float(liq.iloc[i])
            feats.iloc[i, feats.columns.get_loc("liquidity_tercile")] = int((v >= hist.quantile(1 / 3)) + (v >= hist.quantile(2 / 3)))
    disp = feats["dispersion"]
    feats["dispersion_tercile"] = np.nan
    for i in range(len(feats)):
        hist = disp.iloc[max(0, i - 52) : i]
        if len(hist) >= 12:
            v = float(disp.iloc[i])
            feats.iloc[i, feats.columns.get_loc("dispersion_tercile")] = int((v >= hist.quantile(1 / 3)) + (v >= hist.quantile(2 / 3)))
    feats["abs_basket_ret"] = feats["basket_ret"].abs()
    feats["persistent"] = (
        feats["abs_basket_ret"].rolling(3, min_periods=2).mean() >= feats["abs_basket_ret"].rolling(12, min_periods=6).median()
    ) & feats["abs_basket_ret"].gt(0.02)
    store_funding = store.root / "funding.parquet"
    if store_funding.is_file():
        ff = pd.read_parquet(store_funding)
        ff["time"] = pd.to_datetime(ff["time"] if "time" in ff else ff["funding_time"], utc=True)
        ff["week"] = _monday_floor(ff["time"])
        feats["funding_mean"] = ff.groupby("week")["rate"].mean()
    # Regime label per week from the frozen classifier over basket equity.
    basket = basket_daily_equity(store)
    windows = classify_from_design(basket, design)
    lab = pd.Series(index=feats.index, data="neutral", dtype=object)
    for win in windows:
        get = (lambda k: win[k]) if isinstance(win, dict) else (lambda k: getattr(win, k))
        lo, hi = pd.Timestamp(get("start")), pd.Timestamp(get("end"))
        lab[(lab.index >= lo) & (lab.index < hi)] = str(get("regime"))
    feats["regime"] = lab
    return feats


def _weekly_book_pnl(report_dir: Path, store, feats: pd.DataFrame, *, week0=None, week1=None) -> pd.DataFrame:
    """Approximate weekly per-symbol P&L: positions snapshot x weekly close move + funding cash."""
    pos_path = report_dir / "cost-1.0" / "positions.csv.gz"
    if not pos_path.is_file():
        pos_path = report_dir / "cost-1.0" / "positions.csv"
    if not pos_path.is_file():
        raise FileNotFoundError(f"no positions artifact under {report_dir}")
    pos = pd.read_csv(pos_path)
    pos["week"] = _monday_floor(pd.to_datetime(pos["week"], utc=True))
    symbols = list(store.symbols)
    sym_col = {s: i for i, s in enumerate(symbols)}
    close = np.load(store.root / "bars/close.npy", mmap_mode="r")
    hours = pd.to_datetime(np.load(store.root / "hours.npy"), unit="us", utc=True)
    last_of_week = pd.Series(range(len(hours)), index=hours).groupby(_monday_floor(hours)).last()
    idx = {w: int(i) for w, i in last_of_week.items()}
    out = []
    wk_sorted = sorted(idx)
    nxt = {wk_sorted[i]: wk_sorted[i + 1] for i in range(len(wk_sorted) - 1)}
    for _, r in pos.iterrows():
        w, sym = r["week"], r["symbol"]
        if sym not in sym_col or w not in idx or nxt.get(w) is None:
            continue
        if week0 is not None and (w < week0 or w >= week1):
            continue
        c0 = float(close[idx[w], sym_col[sym]])
        c1 = float(close[idx[nxt[w]], sym_col[sym]])
        if not (np.isfinite(c0) and np.isfinite(c1)) or c0 <= 0:
            continue
        out.append(dict(week=w, symbol=sym, qty=float(r["quantity"]), price_pnl=float(r["quantity"]) * (c1 - c0)))
    pnl = pd.DataFrame(out)
    if pnl.empty:
        return pnl
    fund_path = report_dir / "cost-1.0" / "funding.csv.gz"
    if not fund_path.is_file():
        fund_path = report_dir / "cost-1.0" / "funding.csv"
    if fund_path.is_file():
        ff = pd.read_csv(fund_path)
        tcol = "time" if "time" in ff else "funding_time"
        ff["week"] = _monday_floor(pd.to_datetime(ff[tcol], utc=True))
        frate = ff.groupby(["week", "symbol"])["rate"].mean().rename("funding_rate")
        amt = ff.groupby(["week", "symbol"])["amount"].sum().rename("funding_pnl")
        pnl = pnl.merge(amt, on=["week", "symbol"], how="left").merge(frate, on=["week", "symbol"], how="left")
    else:
        pnl["funding_pnl"] = 0.0
        pnl["funding_rate"] = np.nan
    pnl["funding_pnl"] = pnl["funding_pnl"].fillna(0.0)
    return pnl


def _as_utc(ts) -> pd.Timestamp:
    """Coerce naive-or-aware inputs to UTC without pandas' aware+tz-argument error."""
    ts = pd.Timestamp(ts)
    return ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")


def attribution_panel(report_dir: Path, store, design: dict, *, window: tuple | None = None) -> dict:
    """P&L split by funding sign, dispersion tercile, liquidity tercile and regime label.

    ``window`` (start, end) bounds attribution to the PHASE being judged; None keeps lifetime
    accounting for legacy callers.
    """
    feats = weekly_features(store, design)
    week0 = _monday_floor([_as_utc(window[0])])[0] if window else None
    week1 = _monday_floor([_as_utc(window[1])])[0] if window else None
    pnl = _weekly_book_pnl(Path(report_dir), store, feats, week0=week0, week1=week1)
    if pnl.empty:
        return dict(status="insufficient", reason="no position-week P&L could be reconstructed")
    pnl = pnl.join(feats[["dispersion_tercile", "liquidity_tercile", "persistent", "regime", "funding_mean"]], on="week")
    total = pnl["price_pnl"].sum() + pnl["funding_pnl"].sum()
    if abs(total) < 1e-9:
        return dict(status="insufficient", reason="near-zero realized P&L to attribute")
    def share(mask) -> float:
        m = pnl[mask]
        v = m["price_pnl"].sum() + m["funding_pnl"].sum()
        return round(float(v / total), 3) if len(m) else 0.0

    panel = dict(
        status="computed",
        total_pnl_usd=round(float(total), 2),
        funding_pnl_share=round(float(pnl["funding_pnl"].sum() / total), 3),
        price_pnl_positive_funding_share=share((pnl["price_pnl"] > 0) & (pnl["funding_rate"] > 0)),
        price_pnl_negative_funding_share=share((pnl["price_pnl"] > 0) & (pnl["funding_rate"] < 0)),
        high_dispersion_share=share(pnl["dispersion_tercile"] >= 2),
        low_liquidity_share=share(pnl["liquidity_tercile"] == 0),
        persistent_move_share=share(pnl["persistent"].fillna(False)),
        regime_shares={
            str(k): round(float(((pnl["price_pnl"] + pnl["funding_pnl"])[pnl["regime"] == k]).sum() / total), 3)
            for k in sorted(pnl["regime"].dropna().unique())
        },
        funding_income_by_sign={
            "positive_rate_weeks": round(float(pnl.loc[pnl["funding_rate"] > 0, "funding_pnl"].sum()), 2),
            "negative_rate_weeks": round(float(pnl.loc[pnl["funding_rate"] < 0, "funding_pnl"].sum()), 2),
        },
    )
    return panel


def mechanism_check(family: str, panel: dict, registry: dict) -> dict:
    """Score the attribution panel against the family's declared mechanism predictions (P2)."""
    spec = (registry.get("families") or {}).get(family)
    if spec is None:
        return dict(name="mechanism_consistency", status="unregistered", family=family)
    if panel.get("status") != "computed":
        return dict(name="mechanism_consistency", status="insufficient", family=family, mechanism=spec["mechanism"])
    preds = spec.get("predictions") or {}
    failed: list[str] = []
    checks: dict[str, dict] = {}

    def cmp(key: str, value: float, bar: float, mode: str) -> None:
        ok = value >= bar if mode == "min" else value <= bar
        checks[key] = dict(value=value, bar=bar, mode=mode, passed=bool(ok))
        if not ok:
            failed.append(f"{key} {value:+.3f} vs {mode} {bar:+.3f}")

    if "min_funding_pnl_share" in preds:
        cmp("funding_pnl_share", float(panel.get("funding_pnl_share") or 0.0), preds["min_funding_pnl_share"], "min")
    if "min_negative_funding_pay_share" in preds:
        cmp("price_pnl_negative_funding_share", float(panel.get("price_pnl_negative_funding_share") or 0.0), preds["min_negative_funding_pay_share"], "min")
    if "min_high_dispersion_share" in preds:
        cmp("high_dispersion_share", float(panel.get("high_dispersion_share") or 0.0), preds["min_high_dispersion_share"], "min")
    if "min_persistent_move_share" in preds:
        cmp("persistent_move_share", float(panel.get("persistent_move_share") or 0.0), preds["min_persistent_move_share"], "min")
    if "max_low_liquidity_share" in preds:
        cmp("low_liquidity_share", float(panel.get("low_liquidity_share") or 0.0), preds["max_low_liquidity_share"], "max")
    if "min_rally_regime_share" in preds:
        share = float((panel.get("regime_shares") or {}).get("rally") or 0.0)
        cmp("rally_regime_share", share, preds["min_rally_regime_share"], "min")
    return dict(
        name="mechanism_consistency",
        family=family,
        mechanism=spec["mechanism"],
        status="passed" if not failed else "failed",
        checks=checks,
        failures=failed,
    )
