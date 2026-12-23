"""V63 walk-forward regime feedback with anti-over-leverage guardrails.

Shows each team its per-regime performance strictly on research-visible windows (fail-closed at
``visible_end``). Unlike V36 — where raw ``rally_capture = 0.50`` hints pushed teams into chasing
beta, inflating vol +50%, and tripping ``net_exposure`` 4x more often in Rounds 2 & 3 — V63 repair
hints check current drawdown and ``|net|/gross`` first and NEVER advise increasing directional beta
when risk headroom is tight.
"""

from __future__ import annotations

import dataclasses

import pandas as pd

from crypto_trade.tournament.v63 import regime_scoring, regimes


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
    rally_exempt: bool = False,
) -> dict:
    """Per-regime verdicts, alpha summary, and risk-disciplined repair hints (fail-closed).

    V63-A2: rally_exempt (market-neutral sleeve tier) suppresses only the participation bar;
    the feedback still reports capture per window so the team sees what it did.
    """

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
    summary = regimes.regime_summary(verdicts, budget, rally_exempt=rally_exempt)
    # W2 (V63 adversarial): the risk budget is enforced by the phase scorecard too — feedback
    # that omits it lets a team believe a failing leg is regime-only when net/ratio/footprint
    # decided it. Render exactly what qualify_regimes checks.
    risk = regimes.risk_budget_gates(
        book_vis.pct_change().dropna(),
        basket_vis.pct_change().dropna(),
        net_exposure=net_exposure,
        budget=budget,
        declared_net_ratio=declared_net_ratio,
    )
    metrics = regime_scoring.per_regime_metrics(book_vis, basket_vis, seen)
    alphas = regime_scoring.regime_alpha_summary(metrics)
    failing = [regime for regime, row in summary.items() if not row["passed"]]
    if not risk["passed"]:
        failing.append("risk")
    worst = min(alphas, key=lambda r: alphas[r]["mean_alpha"]) if alphas else None
    max_dd = regimes._drawdown(book_vis)
    return dict(
        visible_end=cutoff.isoformat(),
        windows_evaluated=len(seen),
        regimes=summary,
        risk=risk,
        failing_regimes=failing,
        worst_regime=worst,
        regime_alpha=alphas,
        windows=verdicts,
        all_pass=not failing,
        budget=dataclasses.asdict(budget),
        repair_hint=_repair_hint(
            failing,
            worst,
            alphas,
            max_drawdown=max_dd,
            net_exposure=net_exposure,
            declared_net_ratio=declared_net_ratio,
            budget=budget,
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
    budget: regimes.RiskBudget | None = None,
) -> str:
    if not failing:
        return "All visible regimes pass. Verify 2x-cost resilience, bear-fold stability, and drawdown throttle."
    b = budget or regimes.RiskBudget()
    hints = []
    # W3 (V63 adversarial): no hardcoded warning thresholds against a parallel law — the brake
    # warning and projections reference THIS budget's own ceilings.
    risk_tight = (
        max_drawdown > 0.8 * b.crash_max_drawdown
        or abs(net_exposure) > 0.85 * b.net_ceiling
        or (declared_net_ratio is not None and abs(declared_net_ratio) > 0.85 * b.net_ratio_ceiling)
    )
    if risk_tight:
        hints.append(
            f"RISK BRAKE PRIORITY (DD={max_drawdown*100:.1f}%, |net|={abs(net_exposure):.2f}"
            + (f", |net|/gross={abs(declared_net_ratio):.2f}" if declared_net_ratio is not None else "")
            + f"): Do NOT add directional beta or leverage. Tighten position stops, apply "
            f"drawdown_risk_scale(ctx.account), and project |net|/gross <= {b.net_ratio_ceiling:.2f}."
        )
    if "risk" in failing:
        hints.append(
            "Risk budget breached: check beta <= "
            f"{b.beta_ceiling:.2f}, |net| <= {b.net_ceiling:.2f}, |net|/gross <= "
            f"{b.net_ratio_ceiling:.2f}, and a >= {b.min_vol_footprint:.2f}x-basket vol footprint "
            "(a book that barely moves is illegal)."
        )
    if "crash" in failing:
        hints.append(
            "Crash failure: drawdown, worst-day, or bear margin breached. Add dual-window vol targeting "
            "(max 7d/21d), drawdown_risk_scale(ctx.account), and an acute-crash smoothing bypass."
        )
    if "rally" in failing:
        base = (
            f"Rally obligation: at least round({b.rally_min_window_fraction:.3f} x n) of the n rally "
            f"windows (e.g. 2 of 3) need participation: vol-scaled capture >= "
            f"{b.rally_vol_capture_fraction:.2f} AND raw capture >= {b.rally_min_raw_capture:.2f}; no "
            f"rally window may lose more than {b.rally_max_loss * 100:.0f}%."
        )
        if risk_tight:
            hints.append(
                base + " Meet it by improving signal quality and removing short-beta drag inside your "
                "existing risk budget — do NOT crank leverage or net exposure."
            )
        else:
            hints.append(
                base + " Eliminate structural short-beta drag in confirmed uptrends while keeping "
                "|net|/gross <= 0.45."
            )
    if "chop" in failing:
        hints.append(
            f"Chop obligation: in every chop window beat your own beta-matched basket sleeve "
            f"(beta x basket return) by >= -{b.chop_alpha_tolerance * 100:.0f}pp, and never lose more "
            f"than {b.chop_max_loss * 100:.0f}% outright. Reduce turnover/2x-cost drag and verify the "
            "signal earns its costs without trending tailwinds."
        )
    if worst and worst in alphas:
        hints.append(
            f"Weakest regime is {worst} (mean alpha {alphas[worst]['mean_alpha']:+.4f} over the basket)."
        )
    return " ".join(hints)


def format_feedback(result: dict, budget: regimes.RiskBudget | None = None) -> str:
    """Compact walk-forward summary for round feedback — RENDERED FROM THE GRADER'S OWN VERDICTS.

    I4 (law): every number and verdict teams see comes from the same ``regime_gates``/
    ``regime_summary`` output that decides pass/fail, never from a parallel model. Window lines
    name the exact obligation, its threshold, and the book's own value.
    """

    if budget is None:
        raw = result.get("budget")
        allowed = {f.name for f in dataclasses.fields(regimes.RiskBudget)}
        budget = (
            regimes.RiskBudget(**{k: v for k, v in raw.items() if k in allowed})
            if isinstance(raw, dict)
            else regimes.RiskBudget()
        )
    b = budget
    lines = [
        f"Regime feedback (walk-forward, visible through {result['visible_end'][:10]}, "
        f"{result['windows_evaluated']} windows):"
    ]
    for regime in ("crash", "rally", "chop"):
        row = result["regimes"].get(regime)
        if not row:
            continue
        head = f"  {regime:6} {row['windows']}w  {'PASS' if row['passed'] else 'FAIL'}"
        if regime == "rally" and "capture_met" in row:
            # W1/W4: print the grader's own integers (required/windows) and BOTH bars it applies.
            if row.get("tier_exempt"):
                head += (
                    f"  capture_met {row['capture_met']}/{row['windows']}"
                    "  (market-neutral sleeve: rally participation bar NOT BINDING for this tier;"
                    " per-window max-loss ban and all other duties still apply)"
                )
            elif row.get("underpowered"):
                head += (
                    f"  capture_met {row['capture_met']}/{row['windows']}"
                    f"  (windows < minimum_regime_windows={b.minimum_regime_windows}: participation"
                    " bar NOT BINDING this phase (underpowered); the per-window max-loss ban still applies)"
                )
            else:
                head += (
                    f"  capture_met {row['capture_met']}/{row['windows']} (need >= {row['capture_required']}; "
                    f"bar: vol-scaled capture >= {b.rally_vol_capture_fraction:.2f} AND raw capture >= "
                    f"{b.rally_min_raw_capture:.2f}; max window loss {b.rally_max_loss * 100:.0f}%)"
                )
        lines.append(head)
        for w in result.get("windows", []):
            if w["regime"] != regime:
                continue
            stamp = str(w["start"])[:10]
            if regime == "chop" and w.get("chop_alpha_waived"):
                lines.append(
                    f"    {stamp}  {'PASS' if w['passed'] else 'FAIL'}  "
                    f"alpha WAIVED (basket fell >= {b.chop_crash_like_drawdown * 100:.0f}% "
                    "peak-to-trough in-window; only the large-loss floor binds)"
                    + ("" if w["passed"] else "  " + "; ".join(w["failures"]))
                )
                continue
            if w["passed"] and (regime != "rally" or w.get("capture_met")):
                lines.append(f"    {stamp}  PASS")
            else:
                detail = []
                if regime == "rally" and not w.get("capture_met"):
                    detail.append(
                        f"vol-scaled {w.get('vol_scaled_capture', 0.0):.3f} vs "
                        f"{b.rally_vol_capture_fraction:.2f}; raw {w.get('capture', 0.0):.3f} vs "
                        f"{b.rally_min_raw_capture:.2f}"
                        + ("" if w["passed"] else " + hard loss")
                    )
                for name in w["failures"]:
                    detail.append(name)
                lines.append(f"    {stamp}  {'PASS*' if w['passed'] else 'FAIL'}  " + "; ".join(detail))
        if regime == "chop":
            lines.append(
                f"    (chop law: book return >= clamped window beta (|beta|<={b.beta_ceiling:.2f}) x "
                f"basket return - {b.chop_alpha_tolerance * 100:.0f}pp AND >= "
                f"-{b.chop_max_loss * 100:.0f}% absolute; alpha waived where the basket fell >= "
                f"{b.chop_crash_like_drawdown * 100:.0f}% peak-to-trough in-window)"
            )
    # W2: the risk-budget leg, rendered with the same numbers risk_budget_gates enforced.
    risk = result.get("risk")
    if risk:
        lines.append(
            f"  risk   {'PASS' if risk['passed'] else 'FAIL'}  beta {risk['beta']:+.2f} (|.|<="
            f"{b.beta_ceiling:.2f}) | net {risk['net_exposure']:+.2f} (<={b.net_ceiling:.2f})"
            + (
                f" | ratio {abs(risk['declared_net_ratio']):.2f} (<={b.net_ratio_ceiling:.2f})"
                if risk.get("declared_net_ratio") is not None
                else ""
            )
            + (
                f" | footprint {risk.get('vol_footprint', 0.0):.2f} (>="
                f"{b.min_vol_footprint:.2f})"
                if "vol_footprint" in risk
                else ""
            )
            + (f"  failures: {', '.join(risk['failures'])}" if risk["failures"] else "")
        )
    lines.append(f"  next: {result['repair_hint']}")
    return "\n".join(lines)


render_feedback = format_feedback
