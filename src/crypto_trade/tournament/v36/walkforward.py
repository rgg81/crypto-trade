"""Improvement 1: walk-forward regime feedback during research.

V27 judged the regime gates only at the end, after parameters were frozen, so teams never saw their
book fail in a crash while they could still fix it. V36 turns the regime split into a *training
signal*: during research the host measures the current lane book on each frozen regime window and
returns per-regime feedback — which regimes pass, the alpha over the basket, and the worst regime —
so the team can repair the failure before the round closes.

This module produces the feedback payload; wiring it into the research loop is the edition's job.
The regime windows are the same frozen split used for the final gate, so research and judgment agree.
"""

from __future__ import annotations

import pandas as pd

from crypto_trade.tournament.v36 import regimes as _regimes
from crypto_trade.tournament.v36 import regime_scoring as _gen


def walk_forward_feedback(
    book_equity: pd.Series,
    basket_equity: pd.Series,
    windows: list,
    budget: _regimes.RiskBudget,
    *,
    visible_end,
    net_exposure: float = 0.0,
) -> dict:
    """Per-regime verdicts + alpha for the current book, to show the team during research.

    Returns the regime gate verdicts (crash preservation / rally participation / chop carry), the
    per-regime alpha over the basket, and a plain-language repair hint naming the worst regime. The
    team sees this while it can still change the book — the regime gate becomes a training signal.

    ``visible_end`` is the research-visible boundary (the development end) and is REQUIRED. Only
    windows fully at or before it are shown. This is fail-closed against the critical leak: showing a
    team its holdout/catch-up regime performance while it can still tune would destroy the unseen
    confirmation. Research feedback and the final gate use the same *frozen split*, but research only
    ever sees the research-visible portion of it.
    """

    if visible_end is None:
        raise ValueError("walk-forward feedback requires the research-visible boundary (visible_end)")
    visible_end = pd.Timestamp(visible_end)
    windows = [w for w in windows if pd.Timestamp(w.end) <= visible_end]
    verdicts = _regimes.regime_gates(book_equity, basket_equity, windows, budget)
    metrics = _gen.per_regime_metrics(book_equity, basket_equity, windows)
    alpha_summary = _gen.regime_alpha_summary(metrics)
    summary = _regimes.regime_summary(verdicts)
    failing = [regime for regime, row in summary.items() if not row["passed"]]
    worst = None
    if alpha_summary:
        worst = min(alpha_summary, key=lambda r: alpha_summary[r]["mean_alpha"])
    hint = _repair_hint(failing, worst, alpha_summary)
    return dict(
        regimes=summary,
        failing_regimes=failing,
        regime_alpha=alpha_summary,
        worst_regime=worst,
        windows=verdicts,
        repair_hint=hint,
        all_pass=bool(summary) and not failing,
    )


def _repair_hint(failing: list, worst: str | None, alpha_summary: dict) -> str:
    if not failing:
        return "All regimes pass. Spend remaining time on robustness (doubled costs, the falsifier), not re-tuning."
    parts = []
    if "crash" in failing:
        parts.append(
            "Crash failure: the book loses too much or fails to preserve capital when the basket falls. "
            "Reduce crash drawdown/worst-day (hedge, lower gross, or a regime-conditional de-risk), "
            "do not chase the rally."
        )
    if "rally" in failing:
        parts.append(
            "Rally failure: the book captures too little of the basket's upside. Permit controlled beta "
            "within the risk budget rather than staying fully neutral."
        )
    if "chop" in failing:
        parts.append(
            "Chop failure: no positive net carry when the market is flat. The signal must earn its costs "
            "in a range, not only in trends."
        )
    if worst is not None and worst in alpha_summary:
        parts.append(
            f"Weakest regime is {worst} (mean alpha {alpha_summary[worst]['mean_alpha']:+.4f} over the basket)."
        )
    return " ".join(parts)


def render_feedback(feedback: dict) -> str:
    """A short, readable regime report the team reads during research."""

    lines = ["Regime feedback (walk-forward, frozen windows):"]
    for regime in ("crash", "rally", "chop"):
        row = feedback["regimes"].get(regime)
        alpha = feedback["regime_alpha"].get(regime)
        if not row:
            continue
        verdict = "pass" if row["passed"] else "FAIL"
        alpha_txt = f" alpha {alpha['mean_alpha']:+.4f}" if alpha else ""
        lines.append(f"  {regime:6} {verdict:4} ({row['windows']} windows){alpha_txt}")
    lines.append(f"  repair: {feedback['repair_hint']}")
    return "\n".join(lines)