"""I1 feasibility-before-freeze, V62-A1 engine-replay form: prove the law is satisfiable by LEGAL
books on the frozen tape BEFORE criteria freeze.

V58 law failure: the development tape made the scorecard unsatisfiable for any legal book — 0/36
on the IS field, and the same wall survived holdout and catchup. The fix that matters is not any
single threshold: a new edition must PROVE its law satisfiable — by legal means — BEFORE freeze.

V61's certificate was withdrawn as invalid (V62 review addendum F1, verified against the code):
its witnesses were long-only daily toy simulations with zero fees, no funding, ``declared_net_ratio
=None`` bypassing the ratio gate, and a risk-free daily carry subsidy (``feasibility_carry_daily``,
0.0005/d ~ +20%/yr) added on exactly the flat/crash days where the law would otherwise reject the
witness. The toy proved the REGIME-LEG STRUCTURE reachable, not that a full legal ladder pass is
reachable. ``feasibility_carry_daily`` is DELETED from V62 law (design validation refuses it).

V62-A1 replaces the toy with ENGINE REPLAYS: each reference witness is a kit-legal ``strategy.py``
(passes the same AST source review participants face), executed by the same coupled engine with
real fees, slippage, funding, participation caps, lifecycle and the account governor, and judged
by the exact field graders (``evaluate_numerical`` -> per-fold gates, the development phase
scorecard_gate, structural ceilings) at BOTH cost scenarios.

Feasibility verdict (development phase, the phase teams iterate against — sealed phases are never
design feedback):

    feasible   = at least TWO legal witnesses pass every development obligation at 1x AND 2x costs
                 (V62-IMPROVEMENTS A1: freeze blocked unless ≥2 legal baselines pass on the real
                 engine; the alternative "1 blind Stage-2 ensemble" branch is not implemented —
                 the witness bar is the operative law this edition)
    nontrivial = flat_cash and near_zero both FAIL (a law everything passes is no law)

Witnesses and certificates are organizer-side existence proofs. Nothing here is participant-visible.
The certificate is bound to the exact design digest + generation, so any criteria edit invalidates
it (B8). Run the tool on the freeze-DRAFT design (state="frozen") before building the release; any
later law edit requires a fresh certificate.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import regime_evaluation

SCENARIOS = ("cost-1.0", "cost-2.0")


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


# ------------------------------------------------------------------ legal reference witnesses
#
# Every source is written the way a participant must write it: t62sdk-only, symbols from the
# universe (no ticker literals), no dates, no epochs, deterministic (no RNG), <=8 numeric
# configuration parameters, the two SDK risk layers. The AST review runs BEFORE the replay inside
# feasibility_report; a witness that fails review is a law bug, not a tolerance.

_COMMON_IMPORTS = (
    "import numpy as np\n"
    "import pandas as pd\n\n"
    "from t62sdk import (\n"
    "    Book, Position, drawdown_risk_scale, dual_window_vol, enforce_exposure_limits,\n"
    "    stop_from_vol,\n"
    ")\n"
)

_WITNESS_SOURCE_BODY = '''
def build_strategy(configuration):
    mode = str(configuration.get("mode", "tilt"))
    lookback = int(configuration.get("lookback_hours", 672))
    horizon = int(configuration.get("momentum_hours", 168))
    per_side = int(configuration.get("per_side", 8))
    stop_multiple = float(configuration.get("stop_multiple", 3.0))
    target = float(configuration.get("vol_target", 0.10))

    class Witness:
        def decide(self, ctx):
            if mode == "flat" or getattr(ctx.account, "halted", False):
                return Book(())
            universe = [member.symbol for member in ctx.universe]
            if mode == "carry":
                fund = ctx.funding(days=max(1, horizon // 24), symbols=universe)
                if fund.empty or "rate" not in fund:
                    return Book(())
                rate = fund.groupby("symbol")["rate"].mean().dropna()
                if len(rate) < 2 * per_side:
                    return Book(())
                ranked = rate.sort_values(ascending=False)
                shorts = sorted(ranked.index[:per_side])
                longs = sorted(ranked.index[-per_side:])
                unit = pd.Series(0.0, index=longs + shorts, dtype=float)
                unit.loc[longs] = 0.5 / float(per_side)
                unit.loc[shorts] = -0.5 / float(per_side)
                close = ctx.bars("close", hours=lookback, symbols=universe)
            else:
                close = ctx.bars("close", hours=lookback, symbols=universe)
                close = close.dropna(axis=1, how="all")
                if len(close) <= horizon or close.shape[1] < 2 * per_side:
                    return Book(())
                score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
                score = score[score != 0.0]
                if len(score) < 2 * per_side:
                    return Book(())
                ranked = score.sort_values()
                if mode == "cross_sectional":
                    shorts = list(ranked.index[:per_side])
                    longs = list(ranked.index[-per_side:])
                    unit = pd.Series(0.0, index=longs + shorts, dtype=float)
                    unit.loc[longs] = 0.5 / float(per_side)
                    unit.loc[shorts] = -0.5 / float(per_side)
                else:  # "tilt": directional long-short near the SDK net-ratio cap. Long-only
                    # books are not buildable: the kit SDK projects any book without an opposite
                    # leg to zero, so this is the legal shape of a trend sleeve. The short leg is
                    # half the book's NAME COUNT (not weight) so effective breadth clears 13.
                    n_short = max(4, per_side // 2)
                    longs = list(ranked.index[-per_side:])
                    shorts = list(ranked.index[:n_short])
                    unit = pd.Series(0.0, index=longs + shorts, dtype=float)
                    unit.loc[longs] = 0.72 / float(per_side)
                    unit.loc[shorts] = -0.28 / float(n_short)

            returns = np.log(close.where(close > 0.0) / close.where(close > 0.0).shift(1))
            pvol = dual_window_vol(returns, unit)
            dd_scale = drawdown_risk_scale(ctx.account, soft_dd=0.04, hard_dd=0.09, min_scale=0.20)
            gross = max(0.0, min((target * dd_scale) / max(float(pvol), 1e-6), 0.90))
            weights = enforce_exposure_limits(unit * gross, ctx.limits)
            if weights.empty:
                return Book(())
            daily_vol = returns[list(weights.index)].tail(7 * 24).std() * np.sqrt(24.0)
            default_stop = float(np.clip(0.08, ctx.limits.min_stop, ctx.limits.max_stop))
            stops = stop_from_vol(daily_vol, stop_multiple, limits=ctx.limits).fillna(default_stop)
            positions = [
                Position(symbol, float(weight), float(stops.get(symbol, default_stop)))
                for symbol, weight in sorted(weights.items())
            ]
            return Book(tuple(positions))

    return Witness()
'''

WITNESS_SOURCE = _COMMON_IMPORTS + _WITNESS_SOURCE_BODY

DEGENERACY_WITNESSES = ("flat_cash", "near_zero")

WITNESS_SOURCES: dict[str, dict] = {
    # B8 degeneracy probes: NOTHINGNESS and near-nothingness. Both MUST fail the law.
    "flat_cash": dict(
        family="carry",  # judged as a (bad) carry sleeve; it must fail regardless of tier
        configuration={"mode": "flat"},
    ),
    "near_zero": dict(
        family="neutral_relative_value",
        configuration={"mode": "cross_sectional", "vol_target": 1e-07, "per_side": 4},
    ),
    # Legal witnesses: the tier archetypes a team can actually build under the kit SDK.
    "momentum_tilt": dict(
        family="trend",
        configuration={"mode": "tilt", "vol_target": 0.12, "per_side": 10, "momentum_hours": 504},
    ),
    "carry_harvest": dict(
        family="carry",
        configuration={"mode": "carry", "vol_target": 0.08, "per_side": 6, "momentum_hours": 336},
    ),
    "template_nrv": dict(
        family="neutral_relative_value",
        configuration={
            "mode": "cross_sectional", "vol_target": 0.06, "per_side": 10, "momentum_hours": 336,
        },
    ),
}


# ------------------------------------------------------------------ engine replay + verdicts


def _scenario_verdict(scenario: dict, phase: str) -> dict:
    """Extract the field-grader verdicts from one engine scenario of an evaluate_numerical report.

    Reads only the grader's own outputs: per-fold gates, the phase gate (scorecard_gate: structural
    + regime scorecard + block sign), and the account survival flags. Never re-implements a check.
    """
    folds = {
        name: (fold.get("gates") or {}).get("status")
        for name, fold in (scenario.get("folds") or {}).items()
    }
    block = (scenario.get("phases") or {}).get(phase) or {}
    gates = block.get("gates") or {}
    checks = gates.get("checks") or {}
    card = gates.get("scorecard_detail") or {}
    sign = gates.get("sign_detail") or {}
    captures = [
        w.get("vol_scaled_capture")
        for w in (card.get("windows") or [])
        if w.get("regime") == "rally" and w.get("vol_scaled_capture") is not None
    ]
    alive = not any(
        scenario.get(key) for key in ("account_halted", "account_ruined", "operational_halt")
    )
    return dict(
        fold_statuses=folds,
        folds_all_passed=bool(folds) and all(s == "passed" for s in folds.values()),
        phase_gate_status=gates.get("status", "missing"),
        phase_gate_failures=list(gates.get("failures") or [])[:12],
        scorecard_status="passed" if checks.get("regime_scorecard") else "failed",
        sign_status="passed" if checks.get("block_sign_reliability") else "failed",
        positive_fraction=sign.get("positive_fraction"),
        rally_capture_max=(round(max(captures), 6) if captures else None),
        account_alive=alive,
        net_return=float(block.get("net_return") or 0.0),
        sharpe=float(block.get("net_sharpe") or 0.0),
        max_drawdown=float(block.get("maximum_hourly_drawdown") or 0.0),
        worst_day=float(block.get("worst_day_return") or 0.0),
        max_abs_exposure=float(block.get("maximum_absolute_net_exposure") or 0.0),
        realized_beta=float(block.get("market_beta") or 0.0),
    )


def witness_passed(scenarios: dict[str, dict]) -> dict:
    """Both cost scenarios must clear every development obligation; report WHICH did not."""
    failed = [
        sc
        for sc, v in scenarios.items()
        if not (v["folds_all_passed"] and v["phase_gate_status"] == "passed" and v["account_alive"])
    ]
    return dict(passed=bool(scenarios) and not failed, failing_scenarios=failed)


def _review_witness(store, source: str, configuration: dict) -> list:
    """Kit-law admission for the witness: the same AST review a participant submission faces."""
    from crypto_trade.tournament.v9.source_review import review as source_review

    try:
        asset_names = frozenset(store.symbols)
    except Exception:  # noqa: BLE001 - fake stores in unit paths simply carry no symbols
        asset_names = frozenset()
    findings = source_review(source, asset_names=asset_names, sdk_package="t62sdk")
    return [getattr(f, "kind", str(f)) for f in findings]


def _brief(row: dict) -> dict:
    """Certificate-visible witness summary: the grader verdicts without the full fold tables."""
    return {
        key: value
        for key, value in row.items()
        if key not in ("scenarios", "configuration")
    } | {
        "scenarios_summary": {
            sc: dict(
                passed=bool(v["folds_all_passed"]
                           and v["phase_gate_status"] == "passed"
                           and v["account_alive"]),
                phase_gate_status=v["phase_gate_status"],
                phase_gate_failures=v["phase_gate_failures"],
                folds_all_passed=v["folds_all_passed"],
                account_alive=v["account_alive"],
            )
            for sc, v in (row.get("scenarios") or {}).items()
        }
    }


def feasibility_report(
    design: dict,
    store,
    *,
    phases: tuple = ("development",),
    work_root=None,
    cpus: tuple = (15,),
    evaluate=None,
) -> dict:
    """I1 certificate for a design, by ENGINE REPLAY of legal witnesses. Read-only vs the store.

    ``evaluate`` is the test injection point (signature ``evaluate(source_path, configuration,
    root, sleeve_family, phase) -> report``); production runs qualification.evaluate_numerical on
    a kit exported from this design with the real coupled engine, costs and funding. The design
    must be the freeze-draft (state="frozen"): the actual-executed path validates the frozen law,
    and the certificate digest binding then covers exactly the design that will be released.
    """
    unknown = [p for p in phases if p not in design["calendar"] or p == "training"]
    if unknown:
        raise ValueError(f"phases outside the frozen evaluation calendar: {unknown}")
    if evaluate is None and work_root is None:
        raise ValueError("engine feasibility replay needs a work_root for kit+reports")

    classification = (
        "synthetic"
        if design["data"]["evidence_class"] == "synthetic"
        else "actual_executed"
    )

    if evaluate is None:
        work_root = Path(work_root)
        work_root.mkdir(parents=True, exist_ok=True)
        kit_dir = work_root / "kit"
        shutil.rmtree(kit_dir, ignore_errors=True)
        from .export import export_kit

        # A real (sealed-generation) replay exports a non-synthetic kit under an organizer root and
        # is bound to the frozen design; a synthetic-root replay uses the temp-tree scratch path.
        # The flag MUST mirror `classification` or private_root() refuses one of kit_dir/replay root.
        export_kit(kit_dir, design=design, synthetic=classification == "synthetic")

        def evaluate(source_path, configuration, root, sleeve_family, phase):
            from dataclasses import replace as _replace

            from crypto_trade.tournament.v9.broker import WorkerSpec

            from .policy import engine_policy
            from .qualification import evaluate_numerical
            from .runtime import ROOT

            worker = WorkerSpec(
                ROOT / ".venv/bin/python", kit_dir, "plain", cpus=tuple(cpus),
                configuration=configuration, sdk_package="t62sdk",
            )
            return evaluate_numerical(
                str(source_path), store, design=design,
                worker=_replace(worker, configuration=configuration),
                root=root, configuration=configuration,
                classification=classification, phase=phase, policy=engine_policy(design),
                run_stresses=False, sleeve_family=sleeve_family,
            )

    results: dict = {}
    for phase in phases:
        per: dict = {}
        for name, witness in WITNESS_SOURCES.items():
            configuration = dict(witness["configuration"])
            review_findings = _review_witness(store, WITNESS_SOURCE, configuration)
            root = None
            source_path = None
            if work_root is not None:
                root = Path(work_root) / "replay" / phase / name
                shutil.rmtree(root, ignore_errors=True)
                # evaluate_numerical demands a FRESH (empty) receipt root — the lane lives beside it,
                # not inside it, and is rewritten per witness.
                lane = Path(work_root) / "lanes" / phase / name
                shutil.rmtree(lane, ignore_errors=True)
                lane.mkdir(parents=True, exist_ok=True)
                source_path = lane / "strategy.py"
                source_path.write_text(WITNESS_SOURCE)
            report = evaluate(source_path, configuration, root, witness["family"], phase)
            # evaluate_numerical already persists + seals root/report.json (0o400, identity-
            # digested); rewriting it here would clobber an immutable receipt. The returned
            # dict feeds the verdict; the disk record is the sealed one.
            scenarios = {
                sc: _scenario_verdict((report.get("scenarios") or {}).get(sc) or {}, phase)
                for sc in SCENARIOS
            }
            verdict = witness_passed(scenarios)
            primary = scenarios.get("cost-1.0") or next(iter(scenarios.values()), {})
            per[name] = dict(
                family=witness["family"],
                configuration=configuration,
                source_review_passed=not review_findings,
                source_review_findings=review_findings[:8],
                passed=bool(verdict["passed"] and not review_findings),
                failing_scenarios=verdict["failing_scenarios"],
                obligations=dict(
                    folds=bool(primary.get("folds_all_passed")),
                    phase_gate=primary.get("phase_gate_status") == "passed",
                    accounts=bool(primary.get("account_alive")),
                    source_review=not review_findings,
                ),
                scorecard_status=primary.get("scorecard_status"),
                scorecard_failures=primary.get("phase_gate_failures") or [],
                sign_status=primary.get("sign_status"),
                positive_fraction=primary.get("positive_fraction"),
                rally_capture_max=primary.get("rally_capture_max"),
                max_drawdown=round(primary.get("max_drawdown", 0.0), 6),
                worst_day=round(primary.get("worst_day", 0.0), 6),
                max_abs_exposure=round(primary.get("max_abs_exposure", 0.0), 6),
                realized_beta=round(primary.get("realized_beta", 0.0), 4),
                net_return=round(primary.get("net_return", 0.0), 6),
                sharpe=round(primary.get("sharpe", 0.0), 4),
                scenarios=scenarios,
            )
        results[phase] = per

    dev = results.get("development") or {}
    passing = sorted(n for n, r in dev.items() if r["passed"])
    # The ≥2 bar counts LEGAL witnesses only; a degeneracy sneaking through would corrupt the
    # count, but nontrivial=False already blocks certification independently.
    legal_passing = [n for n in passing if n not in DEGENERACY_WITNESSES]
    flat, zero = dev.get("flat_cash"), dev.get("near_zero")
    # B8: the law must REJECT nothingness and the near-zero degeneracy — the two trivial fixed
    # points an empty obligation set would let through.
    nontrivial = bool(flat) and bool(zero) and not flat["passed"] and not zero["passed"]

    windows = None
    try:
        basket = regime_evaluation.basket_daily_equity(store)
        period = design["calendar"]["development"]
        sel = basket.loc[(basket.index >= pd.Timestamp(period["start"]))
                         & (basket.index < pd.Timestamp(period["end"]))]
        windows = [
            dict(start=str(w.start)[:10], end=str(w.end)[:10], regime=w.regime)
            for w in regime_evaluation.classify_from_design(sel / sel.iloc[0], design)
        ]
    except Exception:  # noqa: BLE001 - disclosure only; the verdict never depends on it
        windows = None

    return dict(
        schema="v62.feasibility.engine-1",
        engine_replay=True,
        generated_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        design_digest=design_digest(design),
        generation=design["data"]["identity"],
        evidence_class="organizer_side_feasibility",
        participant_visible=False,
        criterion_phase="development",
        classification=classification,
        phases=list(phases),
        risk_budget=dataclasses.asdict(regime_evaluation.risk_budget_from_design(design)),
        windows=windows,
        books={
            phase: {n: _brief(r) for n, r in per.items()}
            for phase, per in results.items()
        },
        development_passing_books=passing,
        feasible=len(legal_passing) >= 2,
        legal_passing_count=len(legal_passing),
        nontrivial=nontrivial,
    )


def verify_certificate(design: dict, cert_path) -> dict:
    """check_edition/launch gate: the feasibility certificate must be present, schema-valid,
    bound to THIS exact design, feasible, nontrivial, and internally consistent. A criteria freeze
    without a fresh certificate is the V58 failure mode this edition exists to prevent.

    V62-A1: the certificate must additionally be ENGINE REPLAY (the V61 toy path is deleted law),
    and every passing witness must have passed the participant AST source review."""
    path = Path(cert_path)
    if not path.is_file():
        return dict(ok=False, problems=["certificate_missing"], path=str(path))
    try:
        cert = json.loads(path.read_text())
    except Exception as exc:  # noqa: BLE001
        return dict(ok=False, problems=[f"certificate_unreadable:{exc}"], path=str(path))
    problems = []
    if cert.get("schema") != "v62.feasibility.engine-1":
        problems.append("schema")
    if cert.get("engine_replay") is not True:
        problems.append("certificate_is_not_engine_replay")
    if cert.get("design_digest") != design_digest(design):
        problems.append("digest_not_bound_to_this_design")
    # B8: the certificate must be self-describing as organizer-side and bound to the exact
    # sealed generation and the design's own risk budget — not a hand-written attestation.
    if cert.get("participant_visible") is not False:
        problems.append("certificate_not_organizer_side")
    if cert.get("evidence_class") != "organizer_side_feasibility":
        problems.append("wrong_evidence_class")
    if cert.get("criterion_phase") != "development":
        problems.append("criterion_phase_not_development")
    if design.get("data", {}).get("identity") and cert.get("generation") != design["data"]["identity"]:
        problems.append("generation_not_bound")
    live_budget = dataclasses.asdict(regime_evaluation.risk_budget_from_design(design))
    if cert.get("risk_budget") != live_budget:
        problems.append("risk_budget_not_bound_to_design")
    if not cert.get("feasible"):
        problems.append("not_feasible")
    if not cert.get("nontrivial"):
        problems.append("law_trivially_passable")
    dev = (cert.get("books") or {}).get("development") or {}
    legal_passing = [
        n for n, r in dev.items() if r.get("passed") and n not in DEGENERACY_WITNESSES
    ]
    if len(legal_passing) < 2:
        problems.append(
            f"fewer_than_two_legal_witnesses_pass ({len(legal_passing)} of required 2)"
        )
    if (dev.get("flat_cash") or {}).get("passed"):
        problems.append("flat_cash_passes_the_law")
    if (dev.get("near_zero") or {}).get("passed"):
        problems.append("near_zero_degeneracy_passes_the_law")
    for name, row in dev.items():
        if row.get("passed") and row.get("source_review_passed") is not True:
            problems.append(f"witness_failed_ast_review:{name}")
    return dict(
        ok=not problems,
        problems=problems,
        path=str(path),
        generated_utc=cert.get("generated_utc"),
        passing_books=sorted(n for n, r in dev.items() if r.get("passed")),
    )


def envelope_from_report(design: dict, report: dict) -> dict:
    """I5: the achievable envelope the round prompts publish. ONLY the frozen law constants —
    never tape numbers, never a reference-book identity, never the feasibility verdict. The
    certificate itself (organizer-side state) keeps the demonstrations; prompts do not."""
    budget = regime_evaluation.risk_budget_from_design(design)
    return dict(
        max_net_exposure=budget.net_ceiling,
        max_beta=budget.beta_ceiling,
        rally_capture_required=budget.rally_vol_capture_fraction,
        rally_raw_capture_floor=budget.rally_min_raw_capture,
        rally_windows_required_fraction=budget.rally_min_window_fraction,
        rally_hard_loss_floor=budget.rally_max_loss,
        min_vol_footprint=budget.min_vol_footprint,
        chop_alpha_tolerance=budget.chop_alpha_tolerance,
        chop_absolute_floor=budget.chop_max_loss,
        crash_dd_limit=budget.crash_max_drawdown,
        crash_worst_day_limit=budget.crash_worst_day,
    )
