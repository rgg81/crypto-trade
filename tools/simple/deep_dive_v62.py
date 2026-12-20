"""V62 Organizer Signal Test + Mandatory 8-Shock Coherent Stress Certification.

For each candidate (selected strictly on pre-holdout IS/Dev 2x-cost robustness, never 1x dev Sharpe):
1. Replays the execution-matched equal-weight ablation control on the exact same V62 release.
2. Computes the pooled paired stationary-bootstrap effect across the 8 chronological training folds.
3. Computes the V62 powered vol-matched multi-regime pooled_signal_test (8 blocks, alpha/12,
   down-regime non-negativity floor, min_annual_excess=2%/yr) on IS+Dev.
4. Optionally (--with-stresses, default True for passing books) executes the full 8-shock coherent
   stress suite on the candidate so finalists are certified against sudden gaps, whipsaws, adverse
   funding, liquidity crunches, delistings, missing bars, and mid-shock restarts BEFORE holdout.

    python tools/simple/deep_dive_v62.py --release <release> --all-teams [--skip-stresses]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v62 import measure, summarise  # noqa: E402
from crypto_trade.tournament.v62 import fold_layers  # noqa: E402
from crypto_trade.tournament.v62 import anti_overfit  # noqa: E402


def measured_bundle(release: Path, team: str, number: int):
    out = Path(release) / "simple" / f"{team}-r{number}"
    report = json.loads((out / "report.json").read_text())
    bundle = report.get("bundle")
    meta = out / "bundles" / (str(bundle) + ".json")
    source = out / "bundles" / str(bundle) / "strategy.py"
    if not (meta.is_file() and source.is_file()):
        return None, None, report
    return source, json.loads(meta.read_text())["configuration"], report


def daily(path: Path) -> pd.Series:
    frame = pd.read_csv(path)
    return frame.set_index(pd.to_datetime(frame["day"], utc=True))["return"]


def resolve_kit(release: Path) -> Path:
    from crypto_trade.tournament.v62.release import load_release

    return Path(load_release(release).artifacts["kit"]["path"]).resolve().parent


def is_robustness_score(
    report: dict, meta: dict | None = None, book_daily: "pd.Series | None" = None
) -> float:
    """Pre-holdout V62 ranking score. All terms are Sharpe-scaled (no unit mixing).

    V53 lesson: its IS rank (pooled min of point Sharpes) was ANTI-predictive of holdout.
    V62 scores the MEDIAN of regime-block Sharpes from the development-phase scorecard (flat
    positive beats one lucky block), subtracts a block-spikeiness penalty, keeps the hard
    worst-view floor (structural min across full/dev/bear/walk-forward), adds the four new
    regime-length tapes to the crisis fragility weights, penalizes steep severity-ladder
    degradation (slope), and reports concentration as a continuous soft penalty (V53's binary
    concentration gate failed 12/12 and selected nothing).
    """
    sc2 = (report.get("scenarios") or {}).get("cost-2.0") or {}
    fp2 = sc2.get("full_path") or {}
    dev2 = (sc2.get("phases") or {}).get("development") or {}
    folds2 = sc2.get("folds") or {}

    sh_full = float(fp2["net_sharpe"]) if fp2.get("net_sharpe") is not None else -9.0
    sh_dev = float(dev2["net_sharpe"]) if dev2.get("net_sharpe") is not None else -9.0
    bear_sh = [
        float(folds2[fid]["net_sharpe"])
        for fid in ("fold-1", "fold-2", "fold-3")
        if fid in folds2 and folds2[fid].get("net_sharpe") is not None
    ]
    sh_bear = float(np.mean(bear_sh)) if bear_sh else sh_full
    dd2 = float(fp2.get("maximum_hourly_drawdown") or 0.15)
    wf_worst = None
    crisis_penalty = 0.0
    slope = None
    if isinstance(meta, dict):
        ra = ((meta.get("walk_forward") or {}).get("regime_alpha") or {})
        if ra:
            wf_worst = min(float(v.get("mean_sharpe", -9.0)) for v in ra.values())
        sc = meta.get("synthetic_crises") or {}
        cs = sc.get("crisis_summary") or {}
        crises = sc.get("crises") or {}
        if cs:
            crisis_penalty += 0.50 * float(cs.get("failed", 0))
            crisis_penalty += 2.50 * max(0.0, float(cs.get("max_crisis_dd", 0.0)) - 0.10)
        curve_sum = sc.get("crisis_curves_summary") or {}
        if curve_sum.get("mean_slope") is not None:
            slope = float(curve_sum["mean_slope"])
            crisis_penalty += 0.50 * max(0.0, -slope - 0.5)   # only steep degradation counts
        for key, weight in (
            ("synth_prolonged_bear", 0.20),
            ("synth_whipsaw_v_reversal", 0.10),
            ("synth_mirrored_bear_tape", 0.15),
            ("synth_flash_crash_cascade", 0.10),
            ("synth_single_name_implosion", 0.20),
            ("synth_multi_name_cascade", 0.25),
            ("synth_grinding_altcoin_winter", 0.30),
            ("synth_carry_unwind_stagflation", 0.15),
            ("synth_dominance_rotation", 0.15),
            ("synth_real_episode_splice", 0.20),
        ):
            sh_c = (crises.get(key) or {}).get("sharpe")
            if sh_c is not None:
                crisis_penalty += weight * max(0.0, -float(sh_c))

    # Block-median economics from the scorecard detail (development phase, 1x view).
    gates = ((report.get("phases") or {}).get("development") or {}).get("gates") or {}
    wins = ((gates.get("scorecard_detail") or {}).get("windows")) or []
    block_sh: list[float] = []
    block_rets: list[float] = []
    for w in wins:
        try:
            br = float(w.get("book_return") or 0.0)
            bv = float(w.get("book_vol") or 0.0)
            days = max(
                14,
                (pd.Timestamp(w["end"]) - pd.Timestamp(w["start"])).days,
            )
            block_rets.append(br)
            if bv > 1e-9:
                block_sh.append(br / (bv * math.sqrt(days / 365.0)))
        except (KeyError, TypeError, ValueError):
            continue
    floors = [sh_full, sh_dev, sh_bear] + ([wf_worst] if wf_worst is not None else [])
    floor = min(floors)

    def _economics(sh: list[float]) -> tuple[float, float]:
        """(median block Sharpe, spike penalty) for one block-boundary alignment."""
        med = float(np.median(sh))
        q75, q25 = np.percentile(sh, [75, 25])
        spike = max(0.0, float(q75 - q25) - 0.50)
        return med, 0.50 * spike

    # Continuous time-concentration (V53's binary version failed 12/12 and selected nothing):
    # share of all positive block return that the single best block contributes, soft-penalised
    # beyond 40%.
    conc_pen = 0.0
    if len(block_rets) >= 3:
        pos_sum = sum(r for r in block_rets if r > 0)
        if pos_sum > 0:
            conc_pen = 0.50 * max(0.0, max(block_rets) / pos_sum - 0.40)

    if block_sh:
        med, spike = _economics(block_sh)
        economics = med - spike - conc_pen
    else:
        economics = floor

    # Perturbation replicate (organiser-side, no re-measurement): re-block the same witnessed
    # daily path at shifted 13-week boundaries. A book that only looks flat-positive under one
    # arbitrary boundary alignment loses rank; median across alignments is what counts.
    if book_daily is not None and len(book_daily) >= 7 * 13 * 3:
        vals = np.asarray(pd.Series(book_daily).dropna().to_numpy(dtype=float))
        block_days = 7 * 13
        aligns: list[float] = []
        for off in (0, 45, 90):
            v = vals[off:]
            n = (len(v) // block_days) * block_days
            if n < 2 * block_days:
                continue
            br = np.prod(1.0 + v[:n].reshape(n // block_days, block_days), axis=1) - 1.0
            bs = [
                float(r) / (float(v[i * block_days:(i + 1) * block_days].std()) * math.sqrt(block_days / 365.0))
                for i, r in enumerate(br)
                if v[i * block_days:(i + 1) * block_days].std() > 1e-9
            ]
            if bs:
                m, s = _economics(bs)
                aligns.append(m - s)
        if len(aligns) >= 2:
            economics = min(economics, float(np.median(aligns)))
    if slope is not None:
        economics = min(economics, sh_dev)   # a degrading book cannot rank above its own dev view
    return float(min(floor, economics) - 2.0 * max(0.0, dd2 - 0.06) - crisis_penalty)


def evaluate_candidate(
    release_path: Path,
    team: str,
    number: int,
    *,
    kit: Path,
    design: dict,
    run_stresses: bool = True,
    is_release_path: Path | None = None,
) -> dict:
    from crypto_trade.tournament.v62 import signal_test, templates
    from crypto_trade.tournament.v62.evidence import _signed_interval
    from crypto_trade.tournament.v62.regime_evaluation import basket_daily_equity
    from crypto_trade.tournament.v62.release import load_release

    is_root = is_release_path or release_path
    report_dir = is_root / "simple" / f"{team}-r{number}"
    report_path = report_dir / "report.json"
    if not report_path.is_file():
        return dict(team=team, round=number, error="no measurement for that round")
    report = json.loads(report_path.read_text())
    meta_path = report_dir / "v62_meta.json"
    v62_meta = json.loads(meta_path.read_text()) if meta_path.is_file() else None
    summary = summarise(dict(report, root=str(report_dir)))
    source, configuration, _ = measured_bundle(is_root, team, number)
    if source is None:
        return dict(team=team, round=number, error="the measured bundle is no longer on disk")

    teams = [a["team"] for a in design["roster"]["assignments"]]
    assigned_family = templates.assign_families(teams).get(team)
    # V54 FIELD INCIDENT (2026-12-15): stored numerical_status was produced by the pre-fix
    # qualification pass whose crisis_fold_resilience read stale PRE-beta fold gates (universal
    # False). Re-derive the verdict from the persisted POST-beta block gates — the same
    # _refresh_post_beta_checks rule the organizer recomputation uses — instead of trusting the
    # buggy stored flag. Numbers are untouched; only the boolean summary is re-derived.
    from crypto_trade.tournament.v62.qualification import _refresh_post_beta_checks

    _thresholds = design["evaluation"]["thresholds"]
    for _scenario in (report.get("scenarios") or {}).values():
        if isinstance(_scenario, dict):
            _refresh_post_beta_checks(_scenario, _thresholds, full=_scenario.get("full_path"))
    _statuses = [
        s.get("generalization", {}).get("status")
        for s in (report.get("scenarios") or {}).values()
        if isinstance(s, dict)
    ]
    gates_passed = bool(_statuses) and all(st == "passed" for st in _statuses)

    control_lane = release_path / "deep-dive" / f"{team}-r{number}" / "control-lane"
    control_lane.mkdir(parents=True, exist_ok=True)
    (control_lane / "strategy.py").write_bytes((kit / "templates/compare_ablation.py").read_bytes())

    control_configuration = dict(configuration or {})
    defaulted = []
    if "positions" not in control_configuration:
        control_configuration["positions"] = 20
        defaulted.append("positions=20")
    if "control_vol_target" in control_configuration:
        control_configuration["vol_target"] = control_configuration["control_vol_target"]
        defaulted.append("vol_target<-control_vol_target")
    (control_lane / "configuration.json").write_text(
        json.dumps(control_configuration, indent=2, sort_keys=True) + "\n"
    )

    out = release_path / "deep-dive" / f"{team}-r{number}" / "control"
    control_report = out / "report.json"
    if not control_report.is_file():
        measure(str(release_path), control_lane, out, phase="development", stresses=False)
    control_file = control_report

    book_daily = daily(report_dir / "cost-1.0" / "daily_returns.csv.gz")
    control_daily = daily(out / "cost-1.0" / "daily_returns.csv.gz")

    resized = None
    attempt = 0
    while (not np.isfinite(control_daily.to_numpy()).all()) or float(control_daily.std()) == 0.0:
        attempt += 1
        if attempt > 2:
            default_lane = control_lane.parent / "control-lane-default"
            default_lane.mkdir(parents=True, exist_ok=True)
            (default_lane / "strategy.py").write_bytes((kit / "templates/compare_ablation.py").read_bytes())
            shipped = json.loads((ROOT / "tournament/top40-v62/CONFIGURATION.json").read_text())
            shipped["positions"] = max(int(shipped.get("per_side", 8)) * 2, 16)
            (default_lane / "configuration.json").write_text(
                json.dumps(shipped, indent=2, sort_keys=True) + "\n"
            )
            default_out = (
                release_path / "deep-dive" / f"{team}-r{number}" / f"control-default-{time.strftime('%H%M%S')}"
            )
            measure(str(release_path), default_lane, default_out, phase="development", stresses=False)
            control_file = default_out / "report.json"
            control_daily = daily(default_out / "cost-1.0" / "daily_returns.csv.gz")
            if float(control_daily.std()) == 0.0 or not np.isfinite(control_daily.to_numpy()).all():
                return dict(
                    team=team,
                    round=number,
                    family=assigned_family,
                    error="control produced no variation at any size or configuration",
                )
            resized = "shipped default (not execution-matched)"
            break
        factor = 0.5 ** attempt
        resized = float(control_configuration.get("vol_target", 0.05)) * factor
        retry_lane = control_lane.parent / f"control-lane-{attempt}"
        retry_lane.mkdir(parents=True, exist_ok=True)
        (retry_lane / "strategy.py").write_bytes((kit / "templates/compare_ablation.py").read_bytes())
        retry_cfg = dict(control_configuration, vol_target=resized)
        (retry_lane / "configuration.json").write_text(json.dumps(retry_cfg, indent=2, sort_keys=True) + "\n")
        retry_out = (
            release_path / "deep-dive" / f"{team}-r{number}" / f"control-{attempt}-{time.strftime('%H%M%S')}"
        )
        measure(str(release_path), retry_lane, retry_out, phase="development", stresses=False)
        control_file = retry_out / "report.json"
        control_daily = daily(retry_out / "cost-1.0" / "daily_returns.csv.gz")

    policy = design["evidence_policy"]
    uncertainty = policy["uncertainty"]
    floor = policy["minimum_effects"]["mean_net_return"]
    folds = []
    pooled = []
    for name, block in sorted((report["scenarios"]["cost-1.0"].get("folds") or {}).items()):
        period = block.get("period") or {}
        start, end = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
        book_slice = book_daily.loc[(book_daily.index >= start) & (book_daily.index < end)]
        control_slice = control_daily.loc[(control_daily.index >= start) & (control_daily.index < end)]
        aligned = pd.concat([book_slice, control_slice], axis=1).dropna()
        if len(aligned) < 30:
            continue
        b_arr = aligned.iloc[:, 0].to_numpy(dtype=float)
        c_arr = aligned.iloc[:, 1].to_numpy(dtype=float)
        if float(c_arr.std(ddof=1)) <= 1e-15 or not np.isfinite(b_arr).all():
            continue
        scale = float(b_arr.std(ddof=1) / c_arr.std(ddof=1))
        differences = b_arr - c_arr * scale
        pooled.extend(differences.tolist())
        folds.append(
            dict(
                fold=name,
                start=str(start.date()),
                days=len(aligned),
                book=float(b_arr.mean()),
                control_matched=float(c_arr.mean() * scale),
                effect=float(differences.mean()),
                scale=scale,
            )
        )
    if not pooled:
        return dict(team=team, round=number, family=assigned_family, error="no aligned folds between book and control")

    effect, lower, upper = _signed_interval(np.asarray(pooled, dtype=float), uncertainty)
    control = summarise(json.loads(Path(control_file).read_text()))
    positive = sum(1 for fold in folds if fold["effect"] > 0) / len(folds)
    minimum_fraction = policy["support_policy"]["minimum_positive_fold_fraction"]
    passed = lower > 0 and effect >= floor and positive >= minimum_fraction
    if passed:
        verdict = "certified"
    elif upper <= 0 or positive < minimum_fraction:
        verdict = "evidence against"
    else:
        verdict = "inconclusive"

    # V62-B1 try-count deflation: a book's claimed dev edge must clear its own search noise.
    # N is organizer-observable — the team's UNIQUE graded configurations across every round
    # (a deliberate lower bound: untracked local looks are invisible and thus not charged).
    _bundle_dirs = sorted((release_path / "simple").glob(f"{team}-r*/bundles"))
    _n_trials = len({p.name for d in _bundle_dirs if d.is_dir() for p in d.iterdir() if not p.name.endswith(".json")})
    _dev = design["calendar"]["development"]
    _dev_years = max(
        (pd.Timestamp(_dev["end"]) - pd.Timestamp(_dev["start"])).days / 365.25, 1e-9
    )
    _dev_sharpe = (report["scenarios"]["cost-1.0"].get("phases") or {}).get(
        "development", {}
    ).get("net_sharpe")
    deflation = (
        anti_overfit.deflated_sharpe(_dev_sharpe, _n_trials, years=_dev_years)
        if _dev_sharpe is not None
        else None
    )
    signal_certified = bool(passed and deflation and deflation["survives"])
    # V62-B2: this book's own-decision rank-IC (diagnostic; recorded for the field post-mortem).
    rank_ic = (report["scenarios"]["cost-1.0"] or {}).get("rank_ic")

    # V62 powered vol-matched multi-regime pooled signal test on IS+Dev
    release = load_release(release_path)
    basket_eq = basket_daily_equity(release.store)
    basket_daily = basket_eq.pct_change().dropna()
    st = design["generalization"]["signal_test"]
    basket_test = signal_test.pooled_signal_test(
        book_daily,
        basket_daily,
        groups=st["groups"],
        field_denominator=design["roster"]["field_denominator"],
        alpha=st["alpha"],
        min_annual_excess=st["min_annual_excess"],
        vol_matched=st.get("vol_matched", True),
        require_down_regime_nonnegative=st.get("require_down_regime_nonnegative", True),
    )

    # Mandatory 8-shock coherent stress suite on gate-passing candidates (or when explicitly requested)
    stress_summary = None
    stresses_passed = False
    if run_stresses and gates_passed:
        stress_lane = release_path / "deep-dive" / f"{team}-r{number}" / "stress-lane"
        stress_lane.mkdir(parents=True, exist_ok=True)
        (stress_lane / "strategy.py").write_bytes(source.read_bytes())
        (stress_lane / "configuration.json").write_text(
            json.dumps(configuration, indent=2, sort_keys=True) + "\n"
        )
        stress_out = release_path / "deep-dive" / f"{team}-r{number}" / "stresses"
        if (stress_out / "report.json").is_file():
            s_rep = json.loads((stress_out / "report.json").read_text())
        else:
            s_rep = measure(str(release_path), stress_lane, stress_out, phase="development", stresses=True)
        stresses_block = s_rep.get("stresses") or {}
        stress_summary = {sid: blk.get("status") for sid, blk in stresses_block.items()}
        stresses_passed = bool(stress_summary) and all(v == "passed" for v in stress_summary.values())

    # V62-A6 transparent selection: the authoritative rank is the MINIMAX across ALL predeclared
    # folds at both costs (worst-cost mean Sharpe binds); the legacy isScore is kept beside it so
    # we can still publish the rank-vs-rank correlation. No fold layer is hidden from anyone.
    _val1 = fold_layers.layer_summary(report, design, cost="cost-1.0", layer="all")
    _val2 = fold_layers.layer_summary(report, design, cost="cost-2.0", layer="all")
    _means = [v.get("mean_sharpe") for v in (_val1, _val2) if v.get("mean_sharpe") is not None]
    _minimax_score = min(_means) if _means else None
    return dict(
        team=team,
        round=number,
        family=assigned_family,
        book_gates_passed=gates_passed,
        is_rank_score=is_robustness_score(report, v62_meta, book_daily),
        minimax_score=_minimax_score,
        validation_summary=dict(_val1, cost_2x_mean=_val2.get("mean_sharpe"),
                                worst_fold_cost_2x=_val2.get("worst_fold"),
                                spread_cost_2x=_val2.get("spread")),
        materiality=fold_layers.materiality_check(_val1, design),
        stresses_passed=stresses_passed,
        stress_summary=stress_summary,
        control_sizing=(
            resized
            if isinstance(resized, str)
            else (f"{resized:.4f}" if isinstance(resized, float) else "team configuration")
        ),
        defaulted=",".join(defaulted) if defaulted else None,
        identity=str(summary["identity"])[:12],
        book_sharpe=summary["full_path"]["net_sharpe"],
        development_sharpe=(summary["development"] or {}).get("net_sharpe"),
        control_sharpe=control["full_path"]["net_sharpe"],
        book_folds=(summary["folds"] or {}).get("positive"),
        folds=folds,
        pooled_effect=effect,
        annualized_effect=effect * 365.0,
        interval=[lower, upper],
        positive_fraction=positive,
        minimum_fraction=minimum_fraction,
        floor=floor,
        verdict=verdict,
        basket_signal_test=basket_test,
        required_effect_for_certification=float(lower * -1 + 1e-12) if lower <= 0 else 0.0,
        deflation=deflation,
        signal_certified=signal_certified,
        rank_ic=rank_ic,
    )


STRUCTURAL_CHECKS = (
    "account_survived", "net_exposure", "net_to_gross_ratio", "operational",
)
STRUCTURAL_GENERALIZATION = ("full_account_safety", "crisis_fold_resilience")


def _structurally_clean(rep: dict) -> bool:
    """True iff NO cost scenario shows a false structural-safety check (V62-A4).

    Uses the refreshed in-memory report (post-beta re-derivation already applied by the
    caller), never the stored pre-fix booleans."""
    for sc in (rep.get("scenarios") or {}).values():
        if not isinstance(sc, dict):
            continue
        gates = ((sc.get("full_path") or {}).get("gates") or {}).get("checks") or {}
        if any(gates.get(k) is False for k in STRUCTURAL_CHECKS):
            return False
        gen = sc.get("generalization") or {}
        checks = gen.get("checks") or {}
        if any(checks.get(k) is False for k in STRUCTURAL_GENERALIZATION):
            return False
        # an outright halt/ruin/invalid anywhere is structural by definition
        if sc.get("account_halted") or sc.get("account_ruined") or sc.get("operational_halt"):
            return False
    return True


def select_candidates(release: Path, *, include_failed: bool = False) -> list[tuple[str, int]]:
    """Each team's best round: gate-passing books beat failing ones; among failures,
    structurally-clean rounds beat broken ones (V62-A4); robustness score breaks ties."""
    from crypto_trade.tournament.v62.release import load_release

    _design_full = load_release(release).design
    _thr = _design_full["evaluation"]["thresholds"]
    chosen: dict[str, tuple[tuple[int, float], int]] = {}
    for path in sorted((release / "simple").glob("team-*r*/report.json")):
        team, _, number = path.parent.name.rpartition("-r")
        try:
            rep = json.loads(path.read_text())
            summary = summarise(rep)
        except Exception:
            continue
        # Same post-beta re-derivation as evaluate_candidate (V54 field incident 2026-12-15):
        # stored numerical_status carries the pre-fix universal crisis-fold False.
        from crypto_trade.tournament.v62.qualification import _refresh_post_beta_checks

        for _sc in (rep.get("scenarios") or {}).values():
            if isinstance(_sc, dict):
                _refresh_post_beta_checks(_sc, _thr, full=_sc.get("full_path"))
        _st = [
            _sc.get("generalization", {}).get("status")
            for _sc in (rep.get("scenarios") or {}).values()
            if isinstance(_sc, dict)
        ]
        passed = bool(_st) and all(s == "passed" for s in _st)
        if not passed and not include_failed:
            continue
        # V62-A4 (V61 closeout F4.1): a structurally-broken draft must never outrank its own
        # repaired sibling. V61 field: team-01 r1 (net_exposure False, risk gate failed) was
        # nominated for the sealed phases over clean r3 (8/8 walk-forward legs) because the
        # fallback key was pure robustness score. Structural gates hard-filter FIRST.
        struct_ok = _structurally_clean(rep)
        meta_p = path.parent / "v62_meta.json"
        meta = json.loads(meta_p.read_text()) if meta_p.is_file() else None
        score = is_robustness_score(rep, meta)
        _s1 = fold_layers.layer_summary(rep, _design_full, cost="cost-1.0", layer="all")
        _s2 = fold_layers.layer_summary(rep, _design_full, cost="cost-2.0", layer="all")
        _m = [v.get("mean_sharpe") for v in (_s1, _s2) if v.get("mean_sharpe") is not None]
        minimax_score = min(_m) if _m else score
        rank = (
            1 if passed else 0,
            1 if struct_ok else 0,
            minimax_score if minimax_score is not None else score,
        )
        if team not in chosen or rank > chosen[team][0]:
            chosen[team] = (rank, int(number))
    return [(team, number) for team, (_, _, number) in sorted(chosen.items())]


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--is-release", default=None, help="optional separate IS release holding simple/")
    parser.add_argument("--candidate", action="append", default=None, help="team-XX:round")
    parser.add_argument("--all-passing", action="store_true", help="best gate-passing round per team")
    parser.add_argument("--all-teams", action="store_true", help="best round per team including failed controls")
    parser.add_argument("--skip-stresses", action="store_true", help="skip the 8-shock stress suite")
    parser.add_argument("--kit", default=None)
    args = parser.parse_args(argv[1:])

    release = Path(args.release).resolve()
    is_release = Path(args.is_release).resolve() if args.is_release else release
    design = json.loads((release / "release.json").read_text())["design"]
    kit = Path(args.kit).resolve() if args.kit else resolve_kit(release)

    candidates = list(args.candidate or [])
    if args.all_teams:
        candidates.extend(f"{t}:{n}" for t, n in select_candidates(is_release, include_failed=True))
    elif args.all_passing:
        candidates.extend(f"{t}:{n}" for t, n in select_candidates(is_release, include_failed=False))
    if not candidates:
        print("no candidate to measure", file=sys.stderr)
        return 1

    results = []
    for spec in candidates:
        team, _, number = spec.partition(":")
        result = evaluate_candidate(
            release,
            team,
            int(number),
            kit=kit,
            design=design,
            run_stresses=not args.skip_stresses,
            is_release_path=is_release,
        )
        results.append(result)
        if result.get("error"):
            print(f"{team} r{number}: ERROR {result['error']}", flush=True)
            continue
        b_sh = result["book_sharpe"] if result["book_sharpe"] is not None else float("nan")
        c_sh = result["control_sharpe"] if result["control_sharpe"] is not None else float("nan")
        bst = result["basket_signal_test"]
        st_txt = "PASS" if result["stresses_passed"] else ("SKIP" if result["stress_summary"] is None else "FAIL")
        print(
            f"\n=== {team} r{number} [{result['family']}] gates={'PASS' if result['book_gates_passed'] else 'FAIL'} "
            f"stresses={st_txt} isScore={result['is_rank_score']:+.2f} id={result['identity']}\n"
            f"book Sh {b_sh:.2f} (dev {result['development_sharpe'] or 0:.2f}) vs ctrl Sh {c_sh:.2f}\n"
            f"ablation pooled {result['pooled_effect']:+.3e}/d ({result['annualized_effect']*100:+.2f}%/yr) "
            f"CI [{result['interval'][0]:+.3e}, {result['interval'][1]:+.3e}] folds {result['positive_fraction']:.0%} -> {result['verdict']}\n"
            f"vol-matched signal_test: verdict={bst['verdict']} ann_excess={(bst.get('annual_excess') or 0)*100:+.2f}%/yr "
            f"down_ex={(bst.get('down_regime_mean_excess') or 0)*36500:+.2f}%/yr lb={bst.get('lower_bound')}\n"
            f"deflation: {result.get('deflation') or 'n/a'} signal_certified={result.get('signal_certified')} "
            f"rank_ic={result.get('rank_ic') or 'n/a'}",
            flush=True,
        )

    # V62-A6 publication duty: all-fold minimax ranking is authoritative; report rank-vs-legacy-score
    # and (at reveal) rank-vs-window correlation so the decorative-ranker claim stays falsifiable.
    ok = [r for r in results if r.get("minimax_score") is not None and not r.get("error")]
    if ok:
        ok_sorted = sorted(ok, key=lambda r: r["minimax_score"], reverse=True)
        print("\n=== V62-A6 ALL-FOLD MINIMAX RANKING (authoritative, transparent) ===", flush=True)
        for i, r in enumerate(ok_sorted, 1):
            mat = r.get("materiality") or {}
            print(
                f"  {i:2}. {r['team']} r{r['round']} [{r.get('family')}] minimax={r['minimax_score']:+.2f} "
                f"worst_fold={r['validation_summary'].get('worst_fold')} "
                f"legacy_isScore={r['is_rank_score']:+.2f} materiality={mat.get('status')} "
                f"all_fold_gates={'PASS' if r['validation_summary'].get('all_gates_passed') else 'FAIL'}",
                flush=True,
            )
        rho = fold_layers.rank_correlation(
            [r["minimax_score"] for r in ok_sorted], [r["is_rank_score"] for r in ok_sorted]
        )
        print(f"minimax-vs-legacy rank correlation (Spearman): {rho}", flush=True)
        (release / "deep-dive").mkdir(parents=True, exist_ok=True)
        (release / "deep-dive" / "validation_ranking.json").write_text(
            json.dumps(
                dict(
                    ordered=[f"{r['team']}-r{r['round']}" for r in ok_sorted],
                    minimax_scores={f"{r['team']}-r{r['round']}": r["minimax_score"] for r in ok_sorted},
                    legacy_scores={f"{r['team']}-r{r['round']}": r["is_rank_score"] for r in ok_sorted},
                    spearman_minimax_vs_legacy=rho,
                ),
                indent=2,
                sort_keys=True,
                default=str,
            )
            + "\n"
        )

    destination = release / "deep-dive" / "candidates.json"
    if destination.is_file():
        try:
            earlier = json.loads(destination.read_text())
        except Exception:
            earlier = []
        done = {(str(r.get("team")), str(r.get("round"))) for r in results}
        results = [r for r in earlier if (str(r.get("team")), str(r.get("round"))) not in done] + results
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(results, indent=2, sort_keys=True, default=str) + "\n")
    print(f"\nwritten to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
