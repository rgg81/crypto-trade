"""V61 walk-forward regime feedback with anti-over-leverage guardrails.

Shows each team its per-regime performance strictly on research-visible windows (fail-closed at
``visible_end``). Unlike V36 — where raw ``rally_capture = 0.50`` hints pushed teams into chasing
beta, inflating vol +50%, and tripping ``net_exposure`` 4x more often in Rounds 2 & 3 — V61 repair
hints check current drawdown and ``|net|/gross`` first and NEVER advise increasing directional beta
when risk headroom is tight.
"""

from __future__ import annotations

import pandas as pd

from crypto_trade.tournament.v61 import regime_scoring, regimes


def visible_windows(windows: list, visible_end) -> list:
    """Strictly the regime windows whose END lies at or before the research-visible cutoff."""

    cutoff = pd.Timestamp(visible_end)
    return [window for window in windows if pd.Timestamp(window.end) <= cutoff]


def walk_forward_feedback(
    book_equity: pd.Series,
    basket_equity: pd.Series,
    windows: list,
    budget: regimes.RiskBudget,
    *,
    visible_end,
    net_exposure: float = 0.0,
    declared_net_ratio: float | None = None,
) -> dict:
    """Per-regime verdicts, alpha summary, and risk-disciplined repair hints (fail-closed)."""

    if visible_end is None:
        raise ValueError("visible_end is required so holdout/catch-up windows can never leak")
    seen = visible_windows(windows, visible_end)
    if not seen:
        raise ValueError(
            f"no regime window closes by {visible_end}; walk-forward feedback cannot be produced"
        )
    cutoff = pd.Timestamp(visible_end)
    book_vis = book_equity.loc[book_equity.index <= cutoff]
    basket_vis = basket_equity.loc[basket_equity.index <= cutoff]
    if len(book_vis) < 2 or len(basket_vis) < 2:
        raise ValueError(f"insufficient visible equity history up to {visible_end}")

    verdicts = regimes.regime_gates(book_vis, basket_vis, seen, budget)
    summary = regimes.regime_summary(verdicts, budget)
    metrics = regime_scoring.per_regime_metrics(book_vis, basket_vis, seen)
    alphas = regime_scoring.regime_alpha_summary(metrics)
    failing = [regime for regime, row in summary.items() if not row["passed"]]
    worst = min(alphas, key=lambda r: alphas[r]["mean_alpha"]) if alphas else None
    max_dd = regimes._drawdown(book_vis)
    return dict(
        visible_end=cutoff.isoformat(),
        windows_evaluated=len(seen),
        regimes=summary,
        failing_regimes=failing,
        worst_regime=worst,
        regime_alpha=alphas,
        windows=verdicts,
        all_pass=not failing,
        repair_hint=_repair_hint(
            failing,
            worst,
            alphas,
            max_drawdown=max_dd,
            net_exposure=net_exposure,
            declared_net_ratio=declared_net_ratio,
        ),
    )


def _repair_hint(
    failing: list,
    worst: str | None,
    alphas: dict,
    *,
    max_drawdown: float = 0.0,
    net_exposure: float = 0.0,
    declared_net_ratio: float | None = None,
) -> str:
    if not failing:
        return "All visible regimes pass. Verify 2x-cost resilience, bear-fold stability, and drawdown throttle."
    hints = []
    risk_tight = (
        max_drawdown > 0.08
        or abs(net_exposure) > 0.38
        or (declared_net_ratio is not None and abs(declared_net_ratio) > 0.42)
    )
    if risk_tight:
        hints.append(
            f"RISK BRAKE PRIORITY (DD={max_drawdown*100:.1f}%, |net|={abs(net_exposure):.2f}"
            + (f", |net|/gross={abs(declared_net_ratio):.2f}" if declared_net_ratio is not None else "")
            + "): Do NOT add directional beta or leverage. Tighten position stops, apply "
            "drawdown_risk_scale(ctx.account), and project |net|/gross <= 0.45."
        )
    if "crash" in failing:
        hints.append(
            "Crash failure: drawdown, worst-day, or bear margin breached. Add dual-window vol targeting "
            "(max 7d/21d), drawdown_risk_scale(ctx.account), and an acute-crash smoothing bypass."
        )
    if "rally" in failing:
        if risk_tight:
            hints.append(
                "Rally failure: improve signal quality and reduce short-beta drag inside your existing risk "
                "budget rather than cranking leverage or net exposure."
            )
        else:
            hints.append(
                "Rally failure: vol-scaled rally participation is below 25% or return is negative. "
                "Eliminate structural short-beta drag in confirmed uptrends while keeping |net|/gross <= 0.45."
            )
    if "chop" in failing:
        hints.append(
            "Chop failure: negative net return in sideways markets. Reduce turnover/2x-cost drag and "
            "verify your cross-sectional signal earns its costs without trending tailwinds."
        )
    if worst and worst in alphas:
        hints.append(
            f"Weakest regime is {worst} (mean alpha {alphas[worst]['mean_alpha']:+.4f} over the basket)."
        )
    return " ".join(hints)


def format_feedback(result: dict) -> str:
    """Compact walk-forward summary for round feedback."""

    lines = [
        f"Regime feedback (walk-forward, visible through {result['visible_end'][:10]}, "
        f"{result['windows_evaluated']} windows):"
    ]
    for regime in ("crash", "rally", "chop"):
        row = result["regimes"].get(regime)
        if not row:
            continue
        alpha = result["regime_alpha"].get(regime, {})
        lines.append(
            f"  {regime:6} {row['windows']}w  {'PASS' if row['passed'] else 'FAIL'}  "
            f"mean_alpha={alpha.get('mean_alpha', 0.0):+.4f}  "
            f"worst_alpha={alpha.get('worst_alpha', 0.0):+.4f}  "
            f"mean_sharpe={alpha.get('mean_sharpe', 0.0):+.2f}"
        )
    lines.append(f"  next: {result['repair_hint']}")
    return "\n".join(lines)


render_feedback = format_feedback
