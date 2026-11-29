"""Regime-conditional evaluation: a book must work in every market condition, not one blended Sharpe.

V36's hard neutrality cap (|beta| <= 0.15, |net| <= 0.05) made every qualifying book market-neutral, so
it could not capture a rally by construction, and an absolute Sharpe gate rejected books that preserved
capital in a crash. The fix is to evaluate by regime and let the design express direction within a risk
budget:

- crash: capital preservation — drawdown and worst-day within budget, and beat the basket by a margin;
- rally: participation — capture a declared fraction of the basket's upside (permits controlled beta);
- chop: positive net carry/alpha after costs.

The regime split is derived from the basket's own path and frozen before the field; the risk budget
replaces the hard neutrality cap. Neutrality becomes one admissible strategy, not the only one. Every
report prints the regime table side by side — never a single blended Sharpe across regimes.

The threshold VALUES here are starting points, not frozen criteria: the crash drawdown/worst-day budget
must be calibrated on the actual crash windows and the rally-capture fraction and beta ceiling frozen
before the field, not tuned to make a favourite book pass. That calibration is launch-prep work.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pandas as pd


@dataclasses.dataclass(frozen=True)
class RiskBudget:
    """Direction within a risk budget, in place of a hard neutrality cap. Starting points, not frozen."""

    beta_ceiling: float = 0.5
    net_ceiling: float = 0.5
    rally_capture_fraction: float = 0.5
    crash_max_drawdown: float = 0.15
    crash_worst_day: float = 0.05
    crash_basket_margin: float = 0.0
    chop_min_carry: float = 0.0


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
    crash_drawdown: float = 0.20,
    rally_gain: float = 0.20,
) -> list:
    """Label contiguous blocks of the basket path crash / rally / chop, frozen before the field.

    A block is a crash when its peak-to-trough drawdown reaches ``crash_drawdown`` (the dominant risk,
    taking precedence over any recovery), a rally when its net gain reaches ``rally_gain``, else chop.
    The thresholds are derived from the basket's own path and must be frozen before any book is seen.
    """

    windows = []
    n = len(basket_equity)
    for start in range(0, n, block_days):
        segment = basket_equity.iloc[start : start + block_days]
        if len(segment) < 2:
            continue
        basket_return = float(segment.iloc[-1] / segment.iloc[0] - 1.0)
        basket_drawdown = _drawdown(segment)
        if basket_drawdown >= crash_drawdown:
            regime = "crash"
        elif basket_return >= rally_gain:
            regime = "rally"
        else:
            regime = "chop"
        windows.append(
            RegimeWindow(
                start=segment.index[0], end=segment.index[-1], regime=regime,
                basket_return=basket_return, basket_drawdown=basket_drawdown,
            )
        )
    return windows


def _window_metrics(book_equity: pd.Series, basket_equity: pd.Series, window: RegimeWindow) -> dict:
    book = book_equity.loc[window.start : window.end]
    basket = basket_equity.loc[window.start : window.end]
    book_return = float(book.iloc[-1] / book.iloc[0] - 1.0)
    basket_return = float(basket.iloc[-1] / basket.iloc[0] - 1.0)
    daily = book.pct_change().dropna()
    return dict(
        book_return=book_return,
        basket_return=basket_return,
        book_drawdown=_drawdown(book),
        worst_day=float(daily.min()) if len(daily) else 0.0,
    )


def regime_gates(book_equity: pd.Series, basket_equity: pd.Series, windows: list, budget: RiskBudget) -> list:
    """Per-window verdicts: crash preservation, rally participation, chop carry. No blended Sharpe."""

    verdicts = []
    for window in windows:
        metrics = _window_metrics(book_equity, basket_equity, window)
        failures = []
        if window.regime == "crash":
            if metrics["book_drawdown"] > budget.crash_max_drawdown:
                failures.append("crash_drawdown")
            if metrics["worst_day"] < -budget.crash_worst_day:
                failures.append("crash_worst_day")
            # "Beat the basket" only when the basket actually fell over the block. A V-shaped block
            # (big drawdown, net-positive finish) is judged on preservation, not on riding the recovery.
            if (
                metrics["basket_return"] < 0
                and metrics["book_return"] < metrics["basket_return"] + budget.crash_basket_margin
            ):
                failures.append("crash_basket_margin")
        elif window.regime == "rally":
            capture = (
                metrics["book_return"] / metrics["basket_return"] if metrics["basket_return"] > 0 else 0.0
            )
            metrics["capture"] = capture
            if capture < budget.rally_capture_fraction:
                failures.append("rally_capture")
        else:
            if metrics["book_return"] < budget.chop_min_carry:
                failures.append("chop_carry")
        verdicts.append(
            dict(
                start=window.start, end=window.end, regime=window.regime,
                passed=not failures, failures=failures, **metrics,
            )
        )
    return verdicts


def risk_budget_gates(
    book_daily: pd.Series, basket_daily: pd.Series, *, net_exposure: float, budget: RiskBudget
) -> dict:
    """The risk budget that replaces the hard neutrality cap: controlled beta and net, not zero."""

    aligned = pd.concat([book_daily, basket_daily], axis=1).dropna()
    book, basket = aligned.iloc[:, 0], aligned.iloc[:, 1]
    variance = float(basket.var(ddof=1))
    beta = float(book.cov(basket) / variance) if variance > 1e-18 else 0.0
    failures = []
    if abs(beta) > budget.beta_ceiling:
        failures.append("beta_ceiling")
    if abs(net_exposure) > budget.net_ceiling:
        failures.append("net_ceiling")
    return dict(beta=beta, net_exposure=net_exposure, passed=not failures, failures=failures)


def regime_summary(window_verdicts: list) -> dict:
    """A regime passes only if every one of its windows passes — not a majority, not an average."""

    summary = {}
    for regime in ("crash", "rally", "chop"):
        rows = [row for row in window_verdicts if row["regime"] == regime]
        if rows:
            summary[regime] = dict(passed=all(row["passed"] for row in rows), windows=len(rows))
    return summary


def qualify_regimes(
    book_equity: pd.Series,
    basket_equity: pd.Series,
    windows: list,
    budget: RiskBudget,
    *,
    net_exposure: float,
) -> dict:
    """Overall verdict: every regime window AND the risk budget. Never a single blended Sharpe."""

    verdicts = regime_gates(book_equity, basket_equity, windows, budget)
    book_daily = book_equity.pct_change().dropna()
    basket_daily = basket_equity.pct_change().dropna()
    risk = risk_budget_gates(book_daily, basket_daily, net_exposure=net_exposure, budget=budget)
    summary = regime_summary(verdicts)
    passed = bool(summary) and all(row["passed"] for row in summary.values()) and risk["passed"]
    return dict(passed=passed, regimes=summary, risk=risk, windows=verdicts)


def regime_table(result: dict) -> str:
    """The regime table every report prints: crash / rally / chop side by side, with the risk budget."""

    lines = ["    regime   windows  verdict", "    ------   -------  -------"]
    for regime in ("crash", "rally", "chop"):
        row = result["regimes"].get(regime)
        if row:
            lines.append(f"    {regime:8} {row['windows']:>7}  {'pass' if row['passed'] else 'FAIL'}")
    risk = result["risk"]
    lines.append(
        f"    risk budget: beta {risk['beta']:+.2f} (ceiling {result.get('beta_ceiling', '')}) "
        f"net {risk['net_exposure']:+.2f} -> {'pass' if risk['passed'] else 'FAIL'}"
    )
    lines.append(f"    overall: {'QUALIFIES' if result['passed'] else 'does not qualify'}")
    return "\n".join(lines)