"""V56 Sealed Holdout & Catch-up Evaluation + Pre-Frozen Blind Stage-2 Multi-Family Ensemble.

Before running holdout, deterministically selects and builds the pre-frozen Stage-2 blind
multi-family ensemble (``ensemble-stage2``) strictly from pre-holdout IS/Dev reports and
``deep-dive/candidates.json`` (ZERO holdout visibility). Then runs every team's IS-selected
best book AND ``ensemble-stage2`` ONCE over the sealed holdout and catch-up.

    python tools/simple/holdout_field_v56.py --release <release> --phase holdout --all-teams
    python tools/simple/holdout_field_v56.py --release <release> --phase catchup --all-teams
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_v56_ensemble import build_ensemble_lane, load_leg_from_release  # noqa: E402
from deep_dive_v56 import is_robustness_score, select_candidates  # noqa: E402
from measure_v56 import measure, summarise  # noqa: E402


def _stage_dirs(stage_root: Path, release):
    """Frozen kit + training mounts on the organizer machine (P9: the exam is graded by the very
    kit identity the release was built with — never a directory scan that could pick a rebuilt kit)."""
    kit_art = (release.artifacts or {}).get("kit") or {}
    kit_dir = Path(kit_art["path"]).resolve().parent if kit_art.get("path") else None
    if kit_dir is None or not (kit_dir / "stress_lab.py").is_file():
        kits = sorted(k for k in stage_root.glob("kits/*") if (k / "stress_lab.py").is_file())
        if len(kits) != 1:
            raise SystemExit(
                f"release carries no kit artifact path and {len(kits)} staged kits exist; refusing to guess"
            )
        kit_dir = kits[0]
    trains = sorted((stage_root / "training").glob("is-*"))
    if len(trains) != 1:
        raise SystemExit(
            f"V56 final-law artifacts need exactly one training mount under {stage_root}/training"
            f" (found {len(trains)}); pass --training explicitly"
        )
    return kit_dir, trains[0]


def _v56_artifacts(lane_dir: Path, target_dir: Path, store, design: dict, kit_dir: Path, training_root: Path):
    """Rally participation curves (P6), capacity curve (P4) and mechanism attribution panel (P2)."""
    import importlib

    if str(kit_dir) not in sys.path:
        sys.path.insert(0, str(kit_dir))
    lab = importlib.import_module("stress_lab")
    rallies = [
        "synth_broad_momentum_rally",
        "synth_v_reversal_rebound",
        "synth_alt_season_rotation",
        "synth_liquidity_refill_bull",
    ]
    print("    P6 rally curves (frozen kit lab, ladder 0.33/1.0/2.0, 1x+2x)", flush=True)
    rr = lab.run_stress_lab(
        str(lane_dir),
        training_root=str(training_root),
        mode="fast",
        scenarios=rallies,
        severities=(),
        historical=False,
        rally_severities=(0.33, 1.0, 2.0),
    )
    print("    P4 capacity curve (participation-cap halvings 1.0/0.5/0.25)", flush=True)
    cap = lab.run_stress_lab(
        str(lane_dir),
        training_root=str(training_root),
        mode="crisis_only",
        scenarios=[],
        severities=(1.0,),
        capacity_halvings=(1.0, 0.5, 0.25),
    )
    print("    P2 mechanism attribution panel (sealed-window positions x regime panel)", flush=True)
    from crypto_trade.tournament.v56 import mechanism_attribution as MA

    panel = MA.attribution_panel(Path(target_dir), store, design)
    return rr.get("rally_curves") or {}, (cap.get("capacity_curve") or {}), panel


def bundle(report_dir: Path):
    bundles = sorted((report_dir / "bundles").glob("*"))
    directories = [
        p for p in bundles if p.is_dir() and not p.name.startswith(".") and (p / "strategy.py").is_file()
    ]
    if not directories:
        return None, None
    directory = directories[0]
    source = directory / "strategy.py"
    sidecar = directory.with_suffix(".json")
    configuration = {}
    if sidecar.is_file():
        configuration = json.loads(sidecar.read_text()).get("configuration") or {}
    elif (directory / "configuration.json").is_file():
        configuration = json.loads((directory / "configuration.json").read_text())
    return source, configuration


def load_daily(path: Path) -> pd.Series:
    frame = pd.read_csv(path)
    return frame.set_index(pd.to_datetime(frame["day"], utc=True))["return"]


def prepare_stage2_blind_ensemble(
    release_path: Path,
    chosen: list[tuple[str, int]],
    deep_map: dict[str, dict],
    families: dict[str, str],
    design: dict,
    *,
    is_release_path: Path | None = None,
) -> tuple[dict, Path | None]:
    """Select and materialize ``ensemble-stage2`` strictly from pre-holdout IS/Dev evidence."""
    from crypto_trade.tournament.v56.ensemble import select_blind_ensemble_legs

    is_root = is_release_path or release_path
    selection_path = release_path / "stage2" / "selection.json"
    lane_dir = release_path / "stage2" / "ensemble-stage2" / "lane"
    if selection_path.is_file() and (lane_dir / "strategy.py").is_file():
        return json.loads(selection_path.read_text()), lane_dir

    cand_rows = []
    is_series: dict[str, pd.Series] = {}
    for team, number in chosen:
        report_dir = is_root / "simple" / f"{team}-r{number}"
        rep = json.loads((report_dir / "report.json").read_text())
        meta_p = report_dir / "v56_meta.json"
        meta = json.loads(meta_p.read_text()) if meta_p.is_file() else None
        deep = deep_map.get(team) or {}
        d_path = report_dir / "cost-1.0" / "daily_returns.csv.gz"
        if d_path.is_file():
            is_series[team] = load_daily(d_path)
        cand_rows.append(
            dict(
                team=team,
                round=number,
                family=families.get(team, "unknown"),
                is_passed=rep.get("numerical_status") == "passed",
                ablation_certified=deep.get("verdict") == "certified",
                basket_signal_certified=(deep.get("basket_signal_test") or {}).get("verdict") == "certified",
                stresses_passed=bool(deep.get("stresses_passed", False)),
                is_rank_score=float(deep.get("is_rank_score", is_robustness_score(rep, meta))),
            )
        )

    selection = select_blind_ensemble_legs(cand_rows, is_series, design)
    selection_path.parent.mkdir(parents=True, exist_ok=True)
    selection_path.write_text(json.dumps(selection, indent=2, sort_keys=True, default=str) + "\n")

    if not selection.get("qualified"):
        return selection, None

    legs = []
    for row in selection["selected"]:
        leg = load_leg_from_release(is_root, row["team"], int(row["round"]))
        leg["weight"] = float(row["weight"])
        legs.append(leg)
    policy = selection["policy"]
    build_ensemble_lane(
        release_path,
        legs,
        name="ensemble-stage2",
        out_lane=lane_dir,
        max_abs_net=float(policy.get("max_abs_net", 0.45)),
        max_net_ratio=float(policy.get("max_net_ratio", 0.45)),
        portfolio_dd_throttle=policy.get("portfolio_dd_throttle"),
    )
    return selection, lane_dir


def main(argv):
    from crypto_trade.tournament.v56 import final_evaluation, signal_test, templates
    from crypto_trade.tournament.v56.regime_evaluation import (
        _scope_window,
        basket_daily_equity,
        classify_from_design,
    )
    from crypto_trade.tournament.v56.release import load_release

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--is-release", default=None, help="optional separate IS release holding simple/")
    parser.add_argument("--phase", default="holdout", choices=("holdout", "catchup"))
    parser.add_argument("--all-passing", action="store_true")
    parser.add_argument("--all-teams", action="store_true")
    parser.add_argument("--no-stage2-ensemble", action="store_true")
    parser.add_argument("--out", default=None)
    parser.add_argument("--stage", default=str(Path.home() / ".top40v56-stage"),
                        help="staged kit/training root (final-law artifacts, P2/P4/P6)")
    parser.add_argument("--training", default=None, help="explicit training mount (overrides stage scan)")
    args = parser.parse_args(argv[1:])

    release_path = Path(args.release).resolve()
    is_release_path = Path(args.is_release).resolve() if args.is_release else release_path
    release = load_release(release_path)
    design = release.design
    teams = [a["team"] for a in design["roster"]["assignments"]]
    families = templates.assign_families(teams)

    deep_path = release_path / "deep-dive" / "candidates.json"
    deep_map: dict[str, dict] = {}
    if deep_path.is_file():
        for row in json.loads(deep_path.read_text()):
            deep_map[row["team"]] = row

    chosen = select_candidates(is_release_path, include_failed=args.all_teams)
    if not chosen:
        raise SystemExit("no candidates found in release/simple/")

    out = Path(args.out).resolve() if args.out else release_path / args.phase
    out.mkdir(parents=True, exist_ok=True)
    results = []
    v56_evals: dict[str, dict] = {}

    basket_full = None
    scope_windows = None
    kit_dir = training_root = None
    if args.phase == "catchup":
        kit_dir, training_root = _stage_dirs(Path(args.stage).expanduser(), release)
        if args.training:
            training_root = Path(args.training).expanduser().resolve()
        basket_full = basket_daily_equity(release.store)
        start, end = _scope_window(design)
        basket_scope = basket_full.loc[(basket_full.index >= start) & (basket_full.index < end)]
        basket_scope = basket_scope / basket_scope.iloc[0]
        scope_windows = classify_from_design(basket_scope, design)

    # Pre-frozen blind Stage-2 ensemble (strictly zero holdout visibility)
    stage2_lane = None
    if not args.no_stage2_ensemble and (design.get("generalization") or {}).get("stage2_ensemble"):
        sel, stage2_lane = prepare_stage2_blind_ensemble(
            release_path, chosen, deep_map, families, design, is_release_path=is_release_path
        )
        if stage2_lane is not None:
            leg_names = ", ".join(r["team"] for r in sel["selected"])
            print(f"=== Stage-2 blind ensemble QUALIFIED ({leg_names}) -> evaluating on {args.phase}", flush=True)
        else:
            print(
                f"=== Stage-2 blind ensemble did not meet min_families "
                f"({len(sel.get('selected') or [])}/{sel['policy']['min_families']})",
                flush=True,
            )

    eval_items: list[tuple[str, int | str, str, Path | None, dict | None, float | None, bool]] = []
    for team, number in chosen:
        report_dir = is_release_path / "simple" / f"{team}-r{number}"
        is_report = json.loads((report_dir / "report.json").read_text())
        is_summary = summarise(dict(is_report, root=str(report_dir)))
        dev_sharpe = (
            ((is_report.get("scenarios") or {}).get("cost-1.0") or {})
            .get("phases", {})
            .get("development", {})
            .get("net_sharpe")
        )
        source, configuration = bundle(report_dir)
        eval_items.append(
            (team, number, families.get(team, "unknown"), source, configuration, dev_sharpe, is_summary.get("numerical_status") == "passed")
        )
    if stage2_lane is not None:
        cfg = json.loads((stage2_lane / "configuration.json").read_text())
        eval_items.append(("ensemble-stage2", "s2", "ensemble", stage2_lane / "strategy.py", cfg, None, True))

    for team, number, family, source, configuration, dev_sharpe, is_passed in eval_items:
        if source is None:
            results.append(dict(team=team, round=number, family=family, error="bundle missing"))
            continue
        lane = out / team / "lane"
        lane.mkdir(parents=True, exist_ok=True)
        (lane / "strategy.py").write_bytes(source.read_bytes())
        (lane / "configuration.json").write_text(json.dumps(configuration, indent=2, sort_keys=True) + "\n")

        target = out / team / "report"
        if (target / "report.json").is_file():
            report = json.loads((target / "report.json").read_text())
        else:
            print(f"=== {team} r{number} [{family}] on {args.phase}", flush=True)
            report = measure(str(release_path), lane, target, phase=args.phase)

        summary = summarise(dict(report, root=str(target)))
        scenario1 = (report.get("scenarios") or {}).get("cost-1.0") or {}
        scenario2 = (report.get("scenarios") or {}).get("cost-2.0") or {}
        phase1 = (scenario1.get("phases") or {}).get(args.phase) or {}
        phase2 = (scenario2.get("phases") or {}).get(args.phase) or {}
        holdout1 = (scenario1.get("phases") or {}).get("holdout") or {}
        if dev_sharpe is None:
            dev_sharpe = (scenario1.get("phases") or {}).get("development", {}).get("net_sharpe")

        record = dict(
            team=team,
            round=number,
            family=family,
            is_passed=is_passed,
            signal_verdict=(deep_map.get(team) or {}).get("verdict"),
            stresses_passed=(deep_map.get(team) or {}).get("stresses_passed"),
            development_sharpe=dev_sharpe,
            phase=args.phase,
            status=summary.get("numerical_status"),
            sharpe=phase1.get("net_sharpe"),
            sharpe_2x=phase2.get("net_sharpe"),
            return_=phase1.get("net_return"),
            return_2x=phase2.get("net_return"),
            drawdown=phase1.get("maximum_hourly_drawdown"),
            beta=phase1.get("market_beta"),
            days=phase1.get("days"),
            phase_gates=(phase1.get("gates") or {}).get("failures"),
            regimes=report.get("regimes"),
            failures=summary.get("failures"),
            invalid_reason=summary.get("invalid_reason"),
        )

        if args.phase == "catchup" and basket_full is not None and scope_windows is not None:
            daily_path = target / "cost-1.0" / "daily_returns.csv.gz"
            if daily_path.is_file():
                book_daily = load_daily(daily_path)
                start, end = _scope_window(design)
                book_eq = (1.0 + book_daily).cumprod()
                book_scope = book_eq.loc[(book_eq.index >= start) & (book_eq.index < end)]
                basket_scope = basket_full.loc[(basket_full.index >= start) & (basket_full.index < end)]
                if len(book_scope) >= 2 and len(basket_scope) >= 2:
                    book_scope = book_scope / book_scope.iloc[0]
                    basket_scope = basket_scope / basket_scope.iloc[0]
                    rally_curves, capacity_curve, mech_panel = _v56_artifacts(
                        lane, target, release.store, design, kit_dir, training_root
                    )
                    ev = final_evaluation.evaluate_book(
                        book_scope,
                        basket_scope,
                        scope_windows,
                        design,
                        development_sharpe=float(dev_sharpe if dev_sharpe is not None else -9.0),
                        holdout_sharpe=float(holdout1.get("net_sharpe") if holdout1.get("net_sharpe") is not None else -9.0),
                        catchup_sharpe=float(phase1.get("net_sharpe") if phase1.get("net_sharpe") is not None else -9.0),
                        family=family if family != "unknown" else None,
                        mechanism_panel=mech_panel,
                        rally_curves=rally_curves,
                        capacity_curve=capacity_curve,
                        sleeve=bool((configuration or {}).get("capital_preservation_sleeve", False)),
                    )
                    unseen_start = pd.Timestamp(design["calendar"]["holdout"]["start"])
                    book_unseen = book_eq.loc[book_eq.index >= unseen_start]
                    basket_unseen = basket_full.loc[basket_full.index >= unseen_start]
                    st = design["generalization"]["signal_test"]
                    unseen_cert = signal_test.pooled_signal_test(
                        book_unseen.pct_change().dropna(),
                        basket_unseen.pct_change().dropna(),
                        groups=st["groups"],
                        field_denominator=design["roster"]["field_denominator"],
                        alpha=st["alpha"],
                        min_annual_excess=st["min_annual_excess"],
                        vol_matched=st.get("vol_matched", True),
                        require_down_regime_nonnegative=st.get("require_down_regime_nonnegative", True),
                    )
                    ev["unseen_certification"] = unseen_cert
                    v56_evals[team] = ev
                    record["v56_generalization"] = ev

        results.append(record)
        sh_txt = "n/a" if record["sharpe"] is None else f"{record['sharpe']:+.2f}"
        ret_txt = "n/a" if record["return_"] is None else f"{record['return_']*100:+.1f}%"
        dd_txt = "n/a" if record["drawdown"] is None else f"{record['drawdown']*100:.1f}%"
        print(f"    {args.phase} Sh={sh_txt} ret={ret_txt} dd={dd_txt} status={record['status']}", flush=True)

    (out / "field.json").write_text(json.dumps(results, indent=2, sort_keys=True, default=str) + "\n")
    if args.phase == "catchup" and v56_evals:
        ranked = final_evaluation.rank_field(v56_evals)
        (out / "v56-ranking.json").write_text(
            json.dumps(dict(ranked=ranked, details=v56_evals), indent=2, sort_keys=True, default=str) + "\n"
        )
        print("\n=== V56 Generalization Ranking (certified books first, worst-regime Sharpe - 0.5*decay) ===")
        for row in ranked:
            fam = "ensemble" if row["team"].startswith("ensemble-") else families.get(row["team"], "")
            print(
                f"  {row['team']:16} [{fam:28}]  "
                f"score={row['score']:+.2f}  worst={str(row['worst_regime']):6}  "
                f"decay={row['forward_decay']:.2f}  certified={row['certified']} ({row['verdict']})"
            )

    print(f"\nwritten to {out / 'field.json'}")
    print_report(results, args.phase)
    return 0


def print_report(results, phase="holdout"):
    print(
        f"\n{'team':16} {'family':28} {'rnd':>3} {'IS':>4} {'devSh':>6} "
        f"{phase[:4]+'Sh':>7} {phase[:4]+'2x':>7} {phase[:4]+'Ret':>8} {phase[:4]+'DD':>7} {'beta':>6}  phase gates"
    )
    for row in sorted(results, key=lambda r: -(r.get("sharpe") if r.get("sharpe") is not None else -99)):
        if row.get("error"):
            print(f"{row['team']:16} {str(row.get('family')):28} {str(row['round']):>3}  ERROR: {row['error']}")
            continue

        def f(v, s=1.0, d=2):
            return "n/a" if v is None else f"{v*s:.{d}f}"

        print(
            f"{row['team']:16} {str(row.get('family')):28} {str(row['round']):>3} "
            f"{'PASS' if row.get('is_passed') else 'FAIL':>4} {f(row.get('development_sharpe')):>6} "
            f"{f(row.get('sharpe')):>7} {f(row.get('sharpe_2x')):>7} "
            f"{f(row.get('return_'), 100.0, 1)+'%':>8} {f(row.get('drawdown'), 100.0, 1)+'%':>7} "
            f"{f(row.get('beta')):>6}  {', '.join(row.get('phase_gates') or []) or 'clear'}"
        )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
