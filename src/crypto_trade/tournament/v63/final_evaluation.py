"""Organizer-side V63 field evaluation: reward all-weather generalization + powered certification."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from crypto_trade.tournament.v63 import mechanism_attribution, regime_scoring, signal_test


def _phase_sharpe(equity: pd.Series, start, end) -> float:
    window = equity.loc[pd.Timestamp(start) : pd.Timestamp(end)]
    if len(window) < 2:
        return float("nan")
    return regime_scoring._sharpe(window.pct_change())


def _rally_check(rally_curves: dict | None, spec: dict) -> dict:
    """P6 gate: capture of basket upside (net of 2x costs) on every qualifying rally rung."""
    if not rally_curves:
        return dict(name="rally_participation", status="missing", reason="no rally curves supplied")
    per_tape = {}
    for name, curve in rally_curves.items():
        qual = [
            c for c in curve.values()
            if float(c.get("basket_gross") or 0.0) >= float(spec["minimum_basket_upside"])
        ]
        if not qual:
            per_tape[name] = dict(status="insufficient")
            continue
        caps = [
            x if math.isfinite(x := float(c.get("capture_2x") or 0.0)) else 0.0 for c in qual
        ]  # L1 (adversarial review): NaN captures are measurement failures -> 0 credit, never poison
        worst = min(caps)
        per_tape[name] = dict(
            status="passed" if worst >= float(spec["minimum_capture_rate"]) else "failed",
            worst_capture_2x=round(worst, 3),
            rungs=len(qual),
        )
    decisive = [j for j in per_tape.values() if j["status"] in ("passed", "failed")]
    if not decisive:
        return dict(name="rally_participation", status="insufficient", per_tape=per_tape)
    status = "passed" if all(j["status"] == "passed" for j in decisive) else "failed"
    # V63 I5: continuous capture credit per decisive tape in [0, 1] (worst qualifying rung
    # clipped at the floor). The floor itself stays hard — AUC only feeds ranking, never
    # certification — so near-miss books become rankable instead of all tied at "failed".
    floor = float(spec["minimum_capture_rate"])
    auc = sum(
        max(0.0, min(1.0, j["worst_capture_2x"] / floor)) if floor > 0 else 1.0
        for j in decisive
    ) / len(decisive)
    out = dict(name="rally_participation", status=status, per_tape=per_tape)
    out["rally_capture_auc"] = round(auc, 4)
    return out


def _materiality_check(book_daily: pd.Series, spec: dict) -> dict:
    """P5 gate: the transparent all-fold validation layer must earn a materially positive net return,
    not just be safe (V63-A6: the "sealed layer" concept is deleted law)."""
    eq = book_daily.dropna()
    if len(eq) < 30:
        return dict(name="materiality", status="insufficient", reason="<30 daily marks")
    # annualize from actual calendar span, not row count
    span_days = max((pd.Timestamp(eq.index[-1]) - pd.Timestamp(eq.index[0])).days, 1)
    ann = float(np.log(max(float(eq.iloc[-1]), 1e-9) / max(float(eq.iloc[0]), 1e-9)) * 365.0 / span_days)
    bar = float(spec["minimum_annual_net_return"])
    return dict(
        name="materiality",
        status="passed" if ann >= bar else "failed",
        annualized_net=round(ann, 4),
        bar=bar,
        layer=spec.get("layer", "all"),
    )


def _capacity_metrics(capacity_curve: dict | None, spec: dict) -> dict:
    """P4 (rank-only): net edge vs liquidity halvings; decay = how much edge dies when depth halves."""
    if not capacity_curve:
        return dict(name="capacity", status="missing")
    halvings = [float(h) for h in spec.get("halvings", (1.0, 0.5, 0.25))]
    pts = []
    for h in halvings:
        row = capacity_curve.get(str(h)) or capacity_curve.get(h)
        if row is None:
            continue
        pts.append((h, float(row.get("net_return", row.get("net", 0.0))), float(row.get("sharpe", 0.0))))
    if len(pts) < 2:
        return dict(name="capacity", status="insufficient")
    auc = 0.0
    for (x0, _, s0), (x1, _, s1) in zip(pts, pts[1:]):
        auc += abs(x1 - x0) * (s0 + s1) / 2.0
    base = pts[0][2]
    last = pts[-1][2]
    decay = None if abs(base) < 1e-9 else round(float((base - last) / abs(base)), 3)
    return dict(
        name="capacity",
        status="computed",
        points=[dict(halving=h, net_return=round(r, 4), sharpe=round(s, 3)) for h, r, s in pts],
        sharpe_auc=round(auc, 3),
        decay=decay,
        mode=spec.get("mode", "rank_only"),
    )


def evaluate_book(
    book_daily: pd.Series,
    basket_daily: pd.Series,
    windows: list,
    design: dict,
    *,
    development_sharpe: float,
    holdout_sharpe: float,
    catchup_sharpe: float | None = None,
    family: str | None = None,
    mechanism_panel: dict | None = None,
    rally_curves: dict | None = None,
    capacity_curve: dict | None = None,
    sleeve: bool = False,
) -> dict:
    """Generalization score + V63 multi-regime certification with P2/P4/P5/P6 teeth.

    mechanism_panel: output of mechanism_attribution.attribution_panel for this book.
    rally_curves: report["rally_curves"] from the stress lab (name -> rung -> metrics).
    capacity_curve: {halving: {net_return, sharpe}} from re-running the sealed window at depth halvings.
    sleeve: declared capital_preservation_sleeve — exempt from rally floor and materiality,
            but structurally ineligible for all-weather certification and paper promotion.
    """

    gen = design["generalization"]
    metrics = regime_scoring.per_regime_metrics(book_daily, basket_daily, windows)
    alphas = regime_scoring.regime_alpha_summary(metrics)
    score = regime_scoring.generalization_score(
        development_sharpe=development_sharpe,
        holdout_sharpe=holdout_sharpe,
        catchup_sharpe=catchup_sharpe,
        regime_alphas=alphas,
        decay_weight=gen["decay_weight"],
    )
    st = gen["signal_test"]
    certification = signal_test.pooled_signal_test(
        book_daily.pct_change().dropna(),
        basket_daily.pct_change().dropna(),
        groups=st["groups"],
        field_denominator=design["roster"]["field_denominator"],
        alpha=st["alpha"],
        min_annual_excess=st["min_annual_excess"],
        vol_matched=st.get("vol_matched", True),
        require_down_regime_nonnegative=st.get("require_down_regime_nonnegative", True),
    )

    gates: dict[str, dict] = {}
    # V63-A2: family-tier exemption from the SYNTHETIC rally floor for market-neutral sleeves.
    # Materiality (P5) still binds a tiered book: neutral must be material, just not directional.
    from .regime_evaluation import rally_participation_exempt
    tier_rally_exempt = rally_participation_exempt(design, family)
    if sleeve:
        gates["rally_participation"] = dict(name="rally_participation", status="waived_sleeve")
        gates["materiality"] = dict(name="materiality", status="waived_sleeve")
    else:
        rp = gen.get("rally_participation")
        mt = gen.get("materiality")
        gates["rally_participation"] = (
            dict(name="rally_participation", status="waived_neutral_tier")
            if tier_rally_exempt
            else (
                _rally_check(rally_curves, rp) if rp
                else dict(name="rally_participation", status="not_configured")
            )
        )
        gates["materiality"] = (
            _materiality_check(book_daily, mt) if mt else dict(name="materiality", status="not_configured")
        )

    registry = gen.get("mechanism_registry") or {}
    if family and registry.get("families"):
        gates["mechanism_consistency"] = mechanism_attribution.mechanism_check(family, mechanism_panel or {}, registry)
    elif registry.get("families"):
        # Pass-2 MEDIUM-8: the registry IS the criterion. A leg carrying NO family (ensemble legs)
        # cannot demonstrate consistency — count it as a missing panel (blocker), not a free pass.
        gates["mechanism_consistency"] = dict(
            name="mechanism_consistency", status="missing", detail="leg carries no registry family"
        )
    else:
        gates["mechanism_consistency"] = dict(name="mechanism_consistency", status="not_configured")

    gates["capacity"] = _capacity_metrics(capacity_curve, gen.get("capacity") or {})

    # Teeth: certification requires the statistical verdict AND every decisive hard gate.
    hard = ("rally_participation", "materiality", "mechanism_consistency")
    blockers = [k for k in hard if gates[k].get("status") == "failed"]
    # An unregistered family fails its check outright; a missing ARTIFACT when the design
    # configured the gate is also a blocker (the organizer pipeline must supply it). Family-less
    # calls (unit-level) stay non-blocking because lane admission already enforces declaration.
    # M4 (adversarial review): an INSUFFICIENT rally gate (curves present but no qualifying rung
    # ever reached) is non-participation, exactly what the floor exists to catch — it blocks too.
    blockers += [
        k for k in hard
        if gates[k].get("status") in ("missing", "insufficient") and k != "mechanism_consistency"
    ]
    if gates["mechanism_consistency"].get("status") in ("unregistered", "missing"):
        blockers.append("mechanism_consistency")
    certified = certification["verdict"] == "certified" and not blockers and not sleeve
    # V63 I5: continuous rally credit. design.generalization.rally_participation.score_weight
    # (Sharpe units, frozen with the criteria) subtracts w*(1-AUC) from the rank score of
    # books below the floor. The floor stays a hard blocker — this ranks near-misses, it
    # never substitutes for participation certification.
    auc = gates["rally_participation"].get("rally_capture_auc")
    w = float((gen.get("rally_participation") or {}).get("score_weight") or 0.0)
    if auc is not None and w > 0.0 and gates["rally_participation"].get("status") == "failed":
        score["rally_capture_auc"] = auc
        score["rally_penalty"] = round(w * (1.0 - auc), 4)
        score["score"] = float(score["score"]) - score["rally_penalty"]
    return dict(
        score=score,
        regime_alphas=alphas,
        certification=certification,
        gates=gates,
        blockers=blockers,
        sleeve=bool(sleeve),
        ineligible_all_weather=bool(sleeve),
        certified=certified,
    )


def rank_field(evaluations: dict) -> list:
    """Rank team -> evaluate_book results; uncertified books cannot win. Capacity is the tiebreak (P4)."""

    rows = []
    for team, ev in evaluations.items():
        cap = ev.get("gates", {}).get("capacity", {})
        rows.append(
            dict(
                team=team,
                score=ev["score"]["score"],
                worst_regime=ev["score"]["worst_regime"],
                forward_decay=ev["score"]["forward_decay"],
                certified=ev["certified"],
                verdict=ev["certification"]["verdict"],
                blockers=ev.get("blockers", []),
                sleeve=ev.get("sleeve", False),
                rally=ev.get("gates", {}).get("rally_participation", {}).get("status"),
                mechanism=ev.get("gates", {}).get("mechanism_consistency", {}).get("status"),
                materiality=ev.get("gates", {}).get("materiality", {}).get("status"),
                capacity_auc=cap.get("sharpe_auc"),
                capacity_decay=cap.get("decay"),
            )
        )
    rows.sort(
        key=lambda r: (
            not r["certified"],
            -r["score"],
            r["forward_decay"],
            -(r["capacity_auc"] if r["capacity_auc"] is not None else 0.0),
        )
    )
    return rows
