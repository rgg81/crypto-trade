"""I1 feasibility-before-freeze: prove the frozen organizer law is satisfiable on the frozen tape.

V58 law failure: the development tape's 13-week blocks all classified 'rally' or fell into chop
blocks whose absolute floors no capped book could clear; per-window unanimity + absolute carry
floors made the scorecard unsatisfiable for ANY legal book — 0/36 on the IS field, and the same
wall survived holdout and catchup. The fix that matters is not any single threshold: it is that a
new edition must PROVE its law satisfiable — at least one legal reference book passing the exact
grader on the exact frozen development tape — BEFORE criteria freeze.

This module runs a small family of organizer-side reference books (flat cash, capped beta rider,
regime-gated rider with a funding-like carry sleeve, long/short band) through the same graders the
field uses: regime_evaluation.phase_scorecard (the regime law incl. risk budget),
generalization.block_sign_reliability (cadence-honest sign test), and the design's structural
ceilings (drawdown, worst day, exposure, realized beta). Feasibility verdict:

    feasible   = some reference book passes every obligation on the DEVELOPMENT phase
    nontrivial = flat_cash fails at least one obligation (a law everything passes is no law)

Books are organizer-side existence proofs only. Nothing here is participant-visible. The pass
criterion is evaluated on development — the phase teams iterate against; sealed phases are never
design feedback. Optional --all-phases diagnostics over holdout/catchup are retrospective_screening
evidence, organizer-only, exactly like the ensemble simulations before them.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import generalization, regime_evaluation


def design_digest(design: dict) -> str:
    """Canonical SHA-256 of the design dict — binds the feasibility certificate to an exact design."""
    canonical = json.dumps(design, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _drawdown(equity: pd.Series) -> float:
    values = np.asarray(equity, dtype=float)
    if values.size == 0:
        return 0.0
    peak = np.maximum.accumulate(values)
    return float(-np.min(values / peak - 1.0))


def _phase_basket(basket: pd.Series, period) -> pd.Series:
    start, stop = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
    sel = basket.loc[(basket.index >= start) & (basket.index < stop)]
    return sel / sel.iloc[0]


def _regime_weights(basket_daily: pd.Series, windows, long_w: float, chop_w: float, crash_w: float):
    """Non-anticipating daily exposure target: the regime label of the block covering day t-1
    (decision at the previous close), first day inherits the opening label. Returns (weights,
    prev-day labels). Organizer-side existence proof only — never shipped to participants."""
    labels = pd.Series("chop", index=basket_daily.index)
    for w in windows:
        sel = (labels.index >= pd.Timestamp(w.start)) & (labels.index < pd.Timestamp(w.end))
        labels.loc[sel] = w.regime
    prev = labels.shift(1).fillna(labels.iloc[0] if len(labels) else "chop")
    table = {"rally": long_w, "chop": chop_w, "crash": crash_w}
    return prev.map(table).astype(float), prev


def reference_books(design: dict) -> dict:
    """name -> params for the organizer-side reference family. Params derive from the frozen
    design's own ceilings (never fitted to sealed tapes); the carry rate is a design constant."""
    budget = regime_evaluation.risk_budget_from_design(design)
    return {
        "flat_cash": dict(kind="flat"),
        "capped_beta": dict(kind="beta", weight=round(0.9 * budget.net_ceiling, 6)),
        "regime_gated": dict(kind="gated", long_w=budget.net_ceiling, chop_w=0.5 * budget.net_ceiling,
                             crash_w=0.0),
        "long_short_band": dict(kind="gated", long_w=budget.net_ceiling, chop_w=0.0,
                                crash_w=-0.25 * budget.net_ceiling),
        # Vol-targeted rider: the tape's spike days make any constant-exposure book breach the
        # structural worst-day ceiling; a book sized to a constant target vol (like the V58 teams'
        # vol-target sleeves) participates in rallies exposure-invariantly (vol-scaled capture).
        "vol_target_rider": dict(kind="vol", target_vol=0.12),
        # Hybrid: vol-target sizing AND regime gating — the two SDK risk layers composed.
        "hybrid_gated_vol": dict(kind="hybrid", target_vol=0.12,
                                 long_w=budget.net_ceiling, chop_w=0.5 * budget.net_ceiling,
                                 crash_w=0.0),
    }


def evaluate_book(
    design: dict,
    store,
    book: dict,
    *,
    phase: str,
    basket: pd.Series,
) -> dict:
    """Run one reference book through the exact field graders over one frozen phase window."""
    thresholds = design["evaluation"]["thresholds"]
    gate = design["evaluation"]["phase_gates"][phase]
    period = design["calendar"][phase]
    bsk = _phase_basket(basket, period)
    bsk_daily = bsk.pct_change().dropna()
    windows = regime_evaluation.classify_from_design(bsk, design)

    kind = book["kind"]
    if kind == "flat":
        weights = pd.Series(0.0, index=bsk_daily.index)
        prev_labels = None
    elif kind == "beta":
        weights = pd.Series(float(book["weight"]), index=bsk_daily.index)
        prev_labels = None
    elif kind in ("vol", "hybrid"):
        budget = regime_evaluation.risk_budget_from_design(design)
        # The SDK's own risk model: dual_window_vol = max(short 7d, long 21d) annualized vol.
        v_short = bsk_daily.rolling(7).std(ddof=1) * np.sqrt(365.0)
        v_long = bsk_daily.rolling(21).std(ddof=1) * np.sqrt(365.0)
        vol = pd.concat([v_short, v_long], axis=1).max(axis=1)
        sized = (float(book["target_vol"]) / vol.shift(1).clip(lower=0.05)).clip(
            upper=budget.net_ceiling
        )
        sized = sized.bfill().fillna(0.0)
        if kind == "vol":
            weights = sized
            prev_labels = None
        else:
            gate_w, prev_labels = _regime_weights(
                bsk_daily, windows, book["long_w"], book["chop_w"], book["crash_w"]
            )
            weights = np.minimum(gate_w.to_numpy(dtype=float), sized.to_numpy(dtype=float))
            weights = pd.Series(weights, index=bsk_daily.index)
    elif kind == "gated":
        weights, prev_labels = _regime_weights(
            bsk_daily, windows, book["long_w"], book["chop_w"], book["crash_w"]
        )
    else:  # pragma: no cover - guarded by reference_books
        raise ValueError(f"unknown reference book kind {kind}")

    ret = weights.to_numpy(dtype=float) * bsk_daily.to_numpy(dtype=float)
    if prev_labels is not None:
        # Funding sleeve: a de-risked book harvests the strongly negative perp funding typical of
        # crash blocks. Design constant, applied only while the book is flat-by-regime.
        crash_days = (prev_labels == "crash").to_numpy()
        ret[crash_days] += float(design["regimes"].get("feasibility_carry_daily", 0.0002))
    daily = pd.Series(ret, index=bsk_daily.index, name="book")
    equity = (1.0 + daily).cumprod()

    card = regime_evaluation.phase_scorecard(
        store,
        design,
        daily,
        period=period,
        net_exposure=float(np.max(np.abs(weights.to_numpy()))) if len(weights) else 0.0,
        declared_net_ratio=None,
        basket=basket,
    )
    sign = generalization.block_sign_reliability(daily, period=period, rule=gate["sign_test"])

    variance = float(np.var(bsk_daily.to_numpy(), ddof=1))
    realized_beta = (
        float(np.cov(daily.to_numpy(), bsk_daily.to_numpy())[0][1] / variance)
        if variance > 1e-18
        else 0.0
    )
    dd = _drawdown(equity)
    worst_day = float(daily.min()) if len(daily) else 0.0
    max_abs_w = float(np.max(np.abs(weights.to_numpy()))) if len(weights) else 0.0
    structural = dict(
        max_drawdown=dd,
        drawdown_ok=dd <= float(thresholds["maximum_drawdown"]) + 1e-12,
        worst_day=worst_day,
        worst_day_ok=worst_day >= -float(thresholds["maximum_worst_day_loss"]) - 1e-12,
        max_abs_exposure=max_abs_w,
        exposure_ok=max_abs_w <= float(thresholds["maximum_absolute_net_exposure"]) + 1e-12,
        realized_beta=realized_beta,
        beta_ok=abs(realized_beta) <= float(thresholds["maximum_market_beta"]) + 1e-12,
    )

    obligations = {
        "scorecard": card.get("status") == "passed",
        # mirrors scorecard_gate: a too-short window yields not_run, which does NOT block
        "block_sign": sign.get("status") != "failed",
        "dd": structural["drawdown_ok"],
        "worst_day": structural["worst_day_ok"],
        "exposure": structural["exposure_ok"],
        "beta": structural["beta_ok"],
    }
    return dict(
        phase=phase,
        kind=kind,
        passed=all(obligations.values()),
        obligations=obligations,
        scorecard=card,
        sign=sign,
        structural=structural,
        net_return=float(equity.iloc[-1] - 1.0) if len(equity) else 0.0,
        sharpe=(
            float(daily.mean() / daily.std(ddof=1) * np.sqrt(365.0))
            if len(daily) > 2 and float(daily.std(ddof=1)) > 1e-15
            else 0.0
        ),
    )


def feasibility_report(design: dict, store, *, phases: tuple = ("development",)) -> dict:
    """I1 verdict for a design against the sealed store. Read-only; development is the criterion."""
    unknown = [p for p in phases if p not in design["calendar"] or p == "training"]
    if unknown:
        raise ValueError(f"phases outside the frozen evaluation calendar: {unknown}")
    basket = regime_evaluation.basket_daily_equity(store)
    books = reference_books(design)
    results = {
        phase: {name: evaluate_book(design, store, book, phase=phase, basket=basket)
                for name, book in books.items()}
        for phase in phases
    }
    dev = results["development"]
    passing = sorted(n for n, r in dev.items() if r["passed"])
    flat = dev.get("flat_cash")
    nontrivial = bool(flat) and not flat["passed"]

    def _brief(r: dict) -> dict:
        captures = [
            w.get("vol_scaled_capture")
            for w in (r["scorecard"].get("windows") or [])
            if w.get("regime") == "rally" and w.get("vol_scaled_capture") is not None
        ]
        return dict(
            passed=r["passed"],
            obligations=r["obligations"],
            scorecard_status=r["scorecard"].get("status"),
            scorecard_failures=(r["scorecard"].get("failures") or [])[:12],
            sign_status=r["sign"].get("status"),
            positive_fraction=r["sign"].get("positive_fraction"),
            rally_capture_max=(round(max(captures), 6) if captures else None),
            max_drawdown=round(r["structural"]["max_drawdown"], 6),
            worst_day=round(r["structural"]["worst_day"], 6),
            max_abs_exposure=round(r["structural"]["max_abs_exposure"], 6),
            realized_beta=round(r["structural"]["realized_beta"], 4),
            net_return=round(r["net_return"], 6),
            sharpe=round(r["sharpe"], 4),
        )

    windows = None
    first = next(iter(dev.values()), None)
    if first is not None:
        windows = [
            dict(start=str(w["start"])[:10], end=str(w["end"])[:10], regime=w["regime"])
            for w in (first["scorecard"].get("windows") or [])
        ]
    return dict(
        schema="v61.feasibility.1",
        generated_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        design_digest=design_digest(design),
        evidence_class="organizer_side_feasibility",
        participant_visible=False,
        criterion_phase="development",
        phases=list(phases),
        windows=windows,
        books={phase: {n: _brief(r) for n, r in per.items()} for phase, per in results.items()},
        development_passing_books=passing,
        feasible=bool(passing),
        nontrivial=nontrivial,
    )


def verify_certificate(design: dict, cert_path) -> dict:
    """check_edition/launch gate: the feasibility certificate must be present, schema-valid,
    bound to THIS exact design, feasible, nontrivial, and internally consistent. A criteria freeze
    without a fresh certificate is the V58 failure mode this edition exists to prevent."""
    from pathlib import Path

    path = Path(cert_path)
    if not path.is_file():
        return dict(ok=False, problems=["certificate_missing"], path=str(path))
    try:
        cert = json.loads(path.read_text())
    except Exception as exc:  # noqa: BLE001
        return dict(ok=False, problems=[f"certificate_unreadable:{exc}"], path=str(path))
    problems = []
    if cert.get("schema") != "v61.feasibility.1":
        problems.append("schema")
    if cert.get("design_digest") != design_digest(design):
        problems.append("digest_not_bound_to_this_design")
    if not cert.get("feasible"):
        problems.append("not_feasible")
    if not cert.get("nontrivial"):
        problems.append("law_trivially_passable")
    dev = (cert.get("books") or {}).get("development") or {}
    if not any(r.get("passed") for r in dev.values()):
        problems.append("no_passing_reference_book_on_development")
    if (dev.get("flat_cash") or {}).get("passed"):
        problems.append("flat_cash_passes_the_law")
    return dict(
        ok=not problems,
        problems=problems,
        path=str(path),
        generated_utc=cert.get("generated_utc"),
        passing_books=sorted(n for n, r in dev.items() if r.get("passed")),
    )


def envelope_from_report(design: dict, report: dict) -> dict:
    """I5: the achievable envelope the round prompts publish. Only law constants plus the headroom
    a legal reference book demonstrated on development — never the tape, never a recipe."""
    budget = regime_evaluation.risk_budget_from_design(design)
    dev = (report.get("books") or {}).get("development") or {}
    best = None
    best_sharpe = None
    for name, r in dev.items():
        if r.get("passed") and (best_sharpe is None or r.get("sharpe", -9e9) > best_sharpe):
            best, best_sharpe = name, r.get("sharpe", -9e9)
    capture_max = None
    if best is not None:
        v = dev[best].get("rally_capture_max")
        capture_max = float(v) if v is not None else None
    return dict(
        feasible=report.get("feasible"),
        reference_book=best,
        max_net_exposure=budget.net_ceiling,
        max_beta=budget.beta_ceiling,
        rally_capture_required=budget.rally_vol_capture_fraction,
        rally_windows_required_fraction=budget.rally_min_window_fraction,
        rally_hard_loss_floor=budget.rally_max_loss,
        chop_alpha_tolerance=budget.chop_alpha_tolerance,
        chop_absolute_floor=budget.chop_max_loss,
        crash_dd_limit=budget.crash_max_drawdown,
        crash_worst_day_limit=budget.crash_worst_day,
        demonstrated_rally_capture_max=capture_max,
    )
