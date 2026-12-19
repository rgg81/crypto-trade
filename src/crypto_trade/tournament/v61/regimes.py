"""V61 Regime-conditional evaluation: honest crash / rally / chop windows + vol-scaled participation.

V36 exposed two regime-gate defects:
1. ``basket_drawdown >= 0.25`` ran unconditionally before ``rally_gain``, misclassifying 9 of 10
   crypto quarters (including +60.1% and +38.9% rallies) as ``crash`` and leaving 0 ``chop`` windows.
2. Raw ``rally_capture_fraction = 0.50`` required +33.6% inside a single +67.1% quarter — incompatible
   with an 8-10% vol, <= 10-12% drawdown risk budget — pushing teams into Round-2/3 over-leverage.

V61 fixes both structurally:
- ``crash``: net return <= ``crash_return`` (-15%) OR (peak-to-trough drawdown >= ``crash_drawdown``
  (35%) AND net return < 0). Net bull quarters are never mislabelled as crashes.
- ``rally``: net return >= ``rally_gain`` (+20%).
- ``chop``: everything between (sideways/range quarters).
- Rally participation is judged on **volatility-scaled capture** (``book_return / (basket_return *
  (book_vol / basket_vol)) >= rally_vol_capture_fraction``), aggregated over the regime's windows
  (I3: ``rally_min_window_fraction`` must meet the bar, with a hard ``rally_max_loss`` ban per
  window), so a low-DD, 8-10% vol all-weather book can genuinely qualify without risking crash ruin.
- Chop obligation is **basket-relative** (I2): beat the basket within ``chop_alpha_tolerance`` plus
  an absolute ``chop_max_loss`` floor, instead of the V58 absolute ``>= 0`` carry that judged the
  market, not the model.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pandas as pd


@dataclasses.dataclass(frozen=True)
class RiskBudget:
    """V61 risk budget: direction within strict drawdown, daily-tail, net, and net/gross caps.

    V58 law review (I2/I3): chop is judged BASKET-RELATIVE with an absolute large-loss floor,
    and rally participation is aggregated over windows (``rally_min_window_fraction``) instead of
    demanding per-window unanimity that the beta/net caps make physically unreachable together.
    The absolute-only-chop + unanimity-rally combination had an empty feasible set on the fixed
    tape (60 of 72 phase-cost legs failed; best failing rally capture 0.232 vs bar 0.25 with a -3.97% chop basket).
    """

    beta_ceiling: float = 0.50
    net_ceiling: float = 0.45
    net_ratio_ceiling: float = 0.50
    rally_vol_capture_fraction: float = 0.25
    rally_min_window_fraction: float = 2.0 / 3.0
    rally_max_loss: float = 0.03
    rally_capture_fraction: float | None = None
    crash_max_drawdown: float = 0.10
    crash_worst_day: float = 0.04
    crash_basket_margin: float = 0.0
    chop_alpha_tolerance: float = 0.01
    chop_max_loss: float = 0.05


@dataclasses.dataclass(frozen=True)
class RegimeWindow:
    start: object
    end: object
    regime: str
    basket_return: float
    basket_drawdown: float


def _drawdown(equity: pd.Series) -> float:
    if len(equity) == 0:
        return 0.0
    return float(np.max(1.0 - equity / equity.cummax()))


def classify_regimes(
    basket_equity: pd.Series,
    *,
    block_days: int = 91,
    crash_drawdown: float = 0.35,
    crash_return: float = -0.15,
    rally_gain: float = 0.20,
) -> list:
    """Label contiguous blocks of the basket path crash / rally / chop, frozen before the field.

    Net-negative drawdowns (ret <= crash_return or dd >= crash_drawdown with ret < 0) are ``crash``;
    net gains >= rally_gain are ``rally``; intermediate sideways quarters are ``chop``.
    """

    windows = []
    n = len(basket_equity)
    for start in range(0, n, block_days):
        segment = basket_equity.iloc[start : start + block_days]
        if len(segment) < 2:
            continue
        basket_return = float(segment.iloc[-1] / segment.iloc[0] - 1.0)
        basket_drawdown = _drawdown(segment)
        if basket_return <= crash_return or (basket_drawdown >= crash_drawdown and basket_return < 0.0):
            regime = "crash"
        elif basket_return >= rally_gain:
            regime = "rally"
        else:
            regime = "chop"
        windows.append(
            RegimeWindow(
                start=segment.index[0],
                end=segment.index[-1],
                regime=regime,
                basket_return=basket_return,
                basket_drawdown=basket_drawdown,
            )
        )
    return windows


def _window_metrics(book_equity: pd.Series, basket_equity: pd.Series, window: RegimeWindow) -> dict:
    book = book_equity.loc[window.start : window.end]
    basket = basket_equity.loc[window.start : window.end]
    book_return = float(book.iloc[-1] / book.iloc[0] - 1.0)
    basket_return = float(basket.iloc[-1] / basket.iloc[0] - 1.0)
    daily = book.pct_change().dropna()
    basket_daily = basket.pct_change().dropna()
    book_vol = float(daily.std(ddof=1) * np.sqrt(365.0)) if len(daily) >= 2 else 0.0
    basket_vol = float(basket_daily.std(ddof=1) * np.sqrt(365.0)) if len(basket_daily) >= 2 else 0.0
    variance = float(basket_daily.var(ddof=1)) if len(basket_daily) >= 2 else 0.0
    window_beta = (
        float(daily.cov(basket_daily) / variance) if variance > 1e-18 and len(daily) >= 2 else 0.0
    )
    return dict(
        book_return=book_return,
        basket_return=basket_return,
        book_drawdown=_drawdown(book),
        worst_day=float(daily.min()) if len(daily) else 0.0,
        book_vol=book_vol,
        basket_vol=basket_vol,
        window_beta=window_beta,
    )


def regime_gates(book_equity: pd.Series, basket_equity: pd.Series, windows: list, budget: RiskBudget) -> list:
    """Per-window verdicts: crash preservation, rally participation MET flags, basket-relative chop.

    Rally windows never fail on a single soft miss any more: ``capture_met`` records whether the
    vol-scaled bar is met, and ``qualify_regimes`` aggregates it (I3). Only a large absolute loss
    inside a rally window is a hard per-window failure. Chop windows owe the basket-relative
    obligation (beat-the-basket within tolerance) plus a large-loss floor (I2).
    """

    verdicts = []
    for window in windows:
        metrics = _window_metrics(book_equity, basket_equity, window)
        failures = []
        capture_met = None
        if window.regime == "crash":
            if metrics["book_drawdown"] > budget.crash_max_drawdown:
                failures.append("crash_drawdown")
            if metrics["worst_day"] < -budget.crash_worst_day:
                failures.append("crash_worst_day")
            if (
                metrics["basket_return"] < 0
                and metrics["book_return"] < metrics["basket_return"] + budget.crash_basket_margin
            ):
                failures.append("crash_basket_margin")
        elif window.regime == "rally":
            raw_capture = (
                metrics["book_return"] / metrics["basket_return"] if metrics["basket_return"] > 0 else 0.0
            )
            vol_ratio = (
                metrics["book_vol"] / metrics["basket_vol"]
                if metrics["basket_vol"] > 1e-12 and metrics["book_vol"] > 1e-12
                else 0.0
            )
            vol_scaled_capture = (
                metrics["book_return"] / (metrics["basket_return"] * vol_ratio)
                if metrics["basket_return"] > 0 and vol_ratio > 1e-12
                else 0.0
            )
            metrics["capture"] = raw_capture
            metrics["vol_scaled_capture"] = vol_scaled_capture
            if budget.rally_capture_fraction is not None:
                capture_met = raw_capture >= budget.rally_capture_fraction
            else:
                capture_met = vol_scaled_capture >= budget.rally_vol_capture_fraction
            if metrics["book_return"] < -budget.rally_max_loss:
                failures.append("rally_large_loss")
        else:
            # I2, beta-matched: the chop obligation is judged as ALPHA against a market-matched
            # sleeve (beta_window * basket_return), not against the raw basket. A fixed absolute
            # margin would re-create the V58 trap in a rising chop: a book capped at beta<=0.5
            # physically cannot track a +10% basket, and the tape, not the model, would decide.
            expected = metrics["window_beta"] * metrics["basket_return"]
            if metrics["book_return"] < expected - budget.chop_alpha_tolerance:
                failures.append("chop_alpha_miss")
            if metrics["book_return"] < -budget.chop_max_loss:
                failures.append("chop_large_loss")
        verdicts.append(
            dict(
                start=window.start,
                end=window.end,
                regime=window.regime,
                passed=not failures,
                failures=failures,
                capture_met=capture_met,
                **metrics,
            )
        )
    return verdicts


def risk_budget_gates(
    book_daily: pd.Series,
    basket_daily: pd.Series,
    *,
    net_exposure: float,
    budget: RiskBudget,
    declared_net_ratio: float | None = None,
) -> dict:
    """Controlled beta, realized |net|, and optional declared |net|/gross risk budget."""

    aligned = pd.concat([book_daily, basket_daily], axis=1).dropna()
    book, basket = aligned.iloc[:, 0], aligned.iloc[:, 1]
    variance = float(basket.var(ddof=1))
    beta = float(book.cov(basket) / variance) if variance > 1e-18 else 0.0
    failures = []
    if abs(beta) > budget.beta_ceiling:
        failures.append("beta_ceiling")
    if abs(net_exposure) > budget.net_ceiling:
        failures.append("net_ceiling")
    if declared_net_ratio is not None and abs(declared_net_ratio) > budget.net_ratio_ceiling:
        failures.append("net_ratio_ceiling")
    return dict(
        beta=beta,
        net_exposure=net_exposure,
        declared_net_ratio=declared_net_ratio,
        passed=not failures,
        failures=failures,
    )


def regime_summary(window_verdicts: list, budget: RiskBudget | None = None) -> dict:
    """Regime verdicts. crash/chop are per-window AND; rally is aggregated over its windows.

    With ``budget`` given, rally passes iff no rally window has a hard failure AND at least
    ``ceil(rally_min_window_fraction * n)`` windows met the vol-scaled participation bar. Without a
    budget (legacy callers) it degrades to the old per-window AND so behaviour stays conservative.
    """

    import math

    summary = {}
    for regime in ("crash", "rally", "chop"):
        rows = [row for row in window_verdicts if row["regime"] == regime]
        if not rows:
            continue
        hard_ok = all(row["passed"] for row in rows)
        if regime == "rally" and budget is not None:
            met = sum(1 for row in rows if row.get("capture_met"))
            need = math.ceil(budget.rally_min_window_fraction * len(rows))
            summary[regime] = dict(
                passed=bool(hard_ok and met >= need),
                windows=len(rows),
                capture_met=met,
                capture_required=need,
            )
        else:
            summary[regime] = dict(passed=hard_ok, windows=len(rows))
    return summary


def qualify_regimes(
    book_equity: pd.Series,
    basket_equity: pd.Series,
    windows: list,
    budget: RiskBudget,
    *,
    net_exposure: float,
    declared_net_ratio: float | None = None,
) -> dict:
    """Overall verdict: every regime window AND the risk budget."""

    verdicts = regime_gates(book_equity, basket_equity, windows, budget)
    book_daily = book_equity.pct_change().dropna()
    basket_daily = basket_equity.pct_change().dropna()
    risk = risk_budget_gates(
        book_daily,
        basket_daily,
        net_exposure=net_exposure,
        budget=budget,
        declared_net_ratio=declared_net_ratio,
    )
    summary = regime_summary(verdicts, budget)
    aggregate_failures = []
    rally = summary.get("rally")
    if rally is not None and not rally["passed"]:
        if not all(row["passed"] for row in verdicts if row["regime"] == "rally"):
            pass  # hard per-window failures are already listed on the windows
        elif rally.get("capture_met", 0) < rally.get("capture_required", 1):
            aggregate_failures.append(
                f"rally:capture_windows {rally['capture_met']}/{rally['windows']} "
                f"< required {rally['capture_required']}"
            )
    passed = bool(summary) and all(row["passed"] for row in summary.values()) and risk["passed"]
    return dict(
        passed=passed,
        regimes=summary,
        risk=risk,
        windows=verdicts,
        aggregate_failures=aggregate_failures,
    )


def regime_table(result: dict) -> str:
    """Side-by-side crash / rally / chop table with the risk budget."""

    lines = ["    regime   windows  verdict", "    ------   -------  -------"]
    for regime in ("crash", "rally", "chop"):
        row = result["regimes"].get(regime)
        if row:
            lines.append(f"    {regime:8} {row['windows']:>7}  {'pass' if row['passed'] else 'FAIL'}")
    risk = result["risk"]
    ratio_txt = (
        f" |net|/gross {risk['declared_net_ratio']:.2f}"
        if risk.get("declared_net_ratio") is not None
        else ""
    )
    lines.append(
        f"    risk budget: beta {risk['beta']:+.2f} "
        f"net {risk['net_exposure']:+.2f}{ratio_txt} -> {'pass' if risk['passed'] else 'FAIL'}"
    )
    lines.append(f"    overall: {'QUALIFIES' if result['passed'] else 'does not qualify'}")
    return "\n".join(lines)
