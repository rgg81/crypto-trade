"""V63 Sealed Holdout & Catch-up Evaluation + Pre-Frozen Blind Stage-2 Multi-Family Ensemble.

Before running holdout, deterministically selects and builds the pre-frozen Stage-2 blind
multi-family ensemble (``ensemble-stage2``) strictly from pre-holdout IS/Dev reports and
``deep-dive/candidates.json`` (ZERO holdout visibility). Then runs every team's IS-selected
best book AND ``ensemble-stage2`` ONCE over the sealed holdout and catch-up.

    python tools/simple/holdout_field_v63.py --release <release> --phase holdout --all-teams
    python tools/simple/holdout_field_v63.py --release <release> --phase catchup --all-teams
"""

from __future__ import annotations

import argparse
from datetime import timezone
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_v63_ensemble import build_ensemble_lane, load_leg_from_release  # noqa: E402
from deep_dive_v63 import is_robustness_score, select_candidates, _structurally_clean  # noqa: E402
from measure_v63 import measure, summarise  # noqa: E402


def _phase_window(design, phase: str) -> tuple:
    """Pass-2 MEDIUM-5: sealed-phase evidence must cover the PHASE being judged, not the union
    of evaluation_scope. development/holdout/catchup resolve to their frozen calendar windows."""
    cal = design["calendar"][phase]
    return pd.Timestamp(cal["start"]), pd.Timestamp(cal["end"])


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
            f"V63 final-law artifacts need exactly one training mount under {stage_root}/training"
            f" (found {len(trains)}); pass --training explicitly"
        )
    return kit_dir, trains[0]


def _kit_identity(kit_dir: Path) -> str:
    """Identity of the staged participant kit actually used for P2/P4/P6 (pass-2 MEDIUM-6)."""
    import hashlib as _hl
    manifest = kit_dir / "manifest.json"
    if manifest.is_file():
        return _hl.sha256(manifest.read_bytes()).hexdigest()
    h = _hl.sha256()
    for f in sorted(kit_dir.rglob("*")):
        rel = str(f.relative_to(kit_dir)).encode()
        if f.is_symlink():
            h.update(b"L" + rel)  # path-sensitive AND type-sensitive (pass-3 LOW)
            continue
        if f.is_file():
            h.update(b"F" + rel)
            h.update(f.read_bytes())
    return h.hexdigest()


def _v63_artifacts(lane_dir: Path, target_dir: Path, store, design: dict, kit_dir: Path, training_root: Path, window: tuple | None = None):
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
    from crypto_trade.tournament.v63 import mechanism_attribution as MA

    # L3 (adversarial review): the P2 panel must attribute the PHASE WINDOW being judged,
    # not the book lifetime, and the dry run passes its visible window explicitly so the
    # shadow run is window-bounded by code, not by convention.
    panel = MA.attribution_panel(Path(target_dir), store, design, window=window)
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
    from crypto_trade.tournament.v63.ensemble import select_blind_ensemble_legs

    is_root = is_release_path or release_path
    selection_path = release_path / "stage2" / "selection.json"
    lane_dir = release_path / "stage2" / "ensemble-stage2" / "lane"
    if selection_path.is_file() and (lane_dir / "strategy.py").is_file():
        cached = json.loads(selection_path.read_text())
        # H1 (adversarial review): a cached blind selection must belong to THIS design, and only
        # a genuine blind stage-2 may enter the sealed field (L2: a composite_fallback is a
        # labeled organizer diagnostic, never a leg evaluated on sealed phases).
        from crypto_trade.tournament.v9.artifacts import digest as _digest
        if cached.get("design") != _digest(design):
            raise SystemExit(
                "stage2/selection.json under this release was built for a DIFFERENT design; refusing to reuse"
            )
        if cached.get("formation") != "blind_stage2":
            return cached, None
        return cached, lane_dir

    cand_rows = []
    is_series: dict[str, pd.Series] = {}
    for team, number in chosen:
        report_dir = is_root / "simple" / f"{team}-r{number}"
        rep = json.loads((report_dir / "report.json").read_text())
        meta_p = report_dir / "v63_meta.json"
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
                structurally_clean=_structurally_clean(rep),
                ablation_certified=deep.get("verdict") == "certified",
                signal_certified=bool(deep.get("signal_certified", False)),
                basket_signal_certified=(deep.get("basket_signal_test") or {}).get("verdict") == "certified",
                stresses_passed=bool(deep.get("stresses_passed", False)),
                is_rank_score=float(deep.get("is_rank_score", is_robustness_score(rep, meta))),
            )
        )

    selection = select_blind_ensemble_legs(cand_rows, is_series, design)
    selection_path.parent.mkdir(parents=True, exist_ok=True)
    from crypto_trade.tournament.v9.artifacts import digest as _digest
    selection_path.write_text(
        json.dumps(dict(selection, design=_digest(design)), indent=2, sort_keys=True, default=str) + "\n"
    )
    # L2 (adversarial review): only a formed blind stage-2 may be measured on sealed phases;
    # a composite_fallback stays a labeled organizer diagnostic artifact.
    if not selection.get("qualified") or selection.get("formation") != "blind_stage2":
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


def _determinism_proof(args, release_path, is_release_path, out, chosen, families):
    """V63 I4: prove the measure() stack is byte-deterministic BEFORE any sealed window is opened.

    Runs entirely on the visible DEVELOPMENT phase so the proof itself consumes no sealed
    information. Re-running the identical lane must reproduce report.json byte for byte.
    """
    team = args.determinism_proof
    pick = [(t, n) for t, n in chosen if t == team]
    if not pick:
        raise SystemExit(f"team {team} not among candidates")
    number = pick[0][1]
    report_dir = is_release_path / "simple" / f"{team}-r{number}"
    source, configuration = bundle(report_dir)
    from crypto_trade.tournament.v63.release import load_release
    store = load_release(release_path).store
    digests = []
    for tag in ("a", "b"):
        base = out / "_proof" / f"{team}-{tag}"
        lane = base / "lane"
        lane.mkdir(parents=True, exist_ok=True)
        (lane / "strategy.py").write_bytes(source.read_bytes())
        (lane / "configuration.json").write_text(json.dumps(configuration, indent=2, sort_keys=True) + "\n")
        target = base / "report"
        rep = measure(str(release_path), lane, target, phase="development", family=families.get(team))
        digests.append(hashlib.sha256((target / "report.json").read_bytes()).hexdigest())
        del rep
    ok = digests[0] == digests[1]
    print(f"=== determinism proof {team}: {'PASS' if ok else 'FAIL'} ====")
    print(f"    a={digests[0][:16]} b={digests[1][:16]}")
    (out / "_proof").mkdir(parents=True, exist_ok=True)
    (out / "_proof" / "result.json").write_text(
        json.dumps(dict(team=team, digests=digests, pass_=ok), indent=2) + "\n"
    )
    return 0 if ok else 4


def _dry_run_artifacts(args, release, design, is_release_path, out, chosen, families):
    """V63 I7: shadow dry run of the P2/P4/P6 artifact stack on organizer-side, read-only,
    DEVELOPMENT-window artifacts only. Never opens a sealed window, never writes outside
    out/_dryrun, and its result is never participant-visible. Its job is to surface the
    V56-class real-data-shape crashes (hourly index, RegimeWindow objects) before reveal."""
    from crypto_trade.tournament.v63 import final_evaluation
    from crypto_trade.tournament.v63.regime_evaluation import basket_daily_equity, classify_from_design
    from crypto_trade.tournament.v63.qualification import organizer_tools_digest

    kit_dir, training_root = _stage_dirs(Path(args.stage).expanduser(), release)
    if args.training:
        training_root = Path(args.training).expanduser().resolve()
    cal = design["calendar"]["development"]
    start, end = pd.Timestamp(cal["start"]), pd.Timestamp(cal["end"])
    basket_full = basket_daily_equity(release.store)
    basket_scope = basket_full.loc[(basket_full.index >= start) & (basket_full.index < end)]
    basket_scope = basket_scope / basket_scope.iloc[0]
    windows = classify_from_design(basket_scope, design)
    picks = [c for c in chosen][: args.dry_run_teams]
    summary_rows = []
    for team, number in picks:
        report_dir = is_release_path / "simple" / f"{team}-r{number}"
        daily_path = report_dir / "cost-1.0" / "daily_returns.csv.gz"
        if not daily_path.is_file():
            summary_rows.append(dict(team=team, status="skipped", reason="no IS daily"))
            continue
        source, configuration = bundle(report_dir)
        lane = out / "_dryrun" / team / "lane"
        lane.mkdir(parents=True, exist_ok=True)
        (lane / "strategy.py").write_bytes(source.read_bytes())
        (lane / "configuration.json").write_text(json.dumps(configuration, indent=2, sort_keys=True) + "\n")
        is_report = json.loads((report_dir / "report.json").read_text())
        dev_sharpe = float(
            ((is_report.get("scenarios") or {}).get("cost-1.0") or {})
            .get("phases", {}).get("development", {}).get("net_sharpe") or 0.0
        )
        rally_curves, capacity_curve, mech_panel = _v63_artifacts(
            lane, report_dir, release.store, design, kit_dir, training_root,
            window=(start, end),
        )
        book_daily = load_daily(daily_path)
        book_eq = (1.0 + book_daily).cumprod()
        book_scope = book_eq.loc[(book_eq.index >= start) & (book_eq.index < end)]
        if len(book_scope) < 2:
            summary_rows.append(dict(team=team, status="skipped", reason="empty dev scope"))
            continue
        book_scope = book_scope / book_scope.iloc[0]
        ev = final_evaluation.evaluate_book(
            book_scope, basket_scope, windows, design,
            development_sharpe=dev_sharpe, holdout_sharpe=dev_sharpe,
            family=families.get(team), mechanism_panel=mech_panel,
            rally_curves=rally_curves, capacity_curve=capacity_curve,
        )
        summary_rows.append(dict(
            team=team, status="computed",
            panel=str((mech_panel or {}).get("status")),
            rally_tapes=len(rally_curves or {}), capacity_points=len(capacity_curve or {}),
            rally_auc=(ev.get("gates", {}).get("rally_participation") or {}).get("rally_capture_auc"),
            certified=ev.get("certified"),
        ))
    ok = all(r["status"] in ("computed", "skipped") for r in summary_rows) and any(
        r["status"] == "computed" for r in summary_rows
    )
    (out / "_dryrun").mkdir(parents=True, exist_ok=True)
    (out / "_dryrun" / "artifacts-ok.json").write_text(json.dumps(
        dict(pass_=ok, rows=summary_rows, organizer_tools=organizer_tools_digest()),
        indent=2, sort_keys=True, default=str) + "\n")
    print(f"=== SHADOW DRY RUN {'OK' if ok else 'FAILED'} ({len(picks)} books, development window only) ===")
    for r in summary_rows:
        print("   ", r)
    return 0 if ok else 4


def main(argv):
    from crypto_trade.tournament.v63 import final_evaluation, signal_test, templates
    from crypto_trade.tournament.v63.regime_evaluation import (
        _scope_window,
        basket_daily_equity,
        classify_from_design,
    )
    from crypto_trade.tournament.v63.release import load_release

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--is-release", default=None, help="optional separate IS release holding simple/")
    parser.add_argument("--phase", default="holdout", choices=("holdout", "catchup"))
    parser.add_argument("--all-passing", action="store_true")
    parser.add_argument("--all-teams", action="store_true")
    parser.add_argument("--no-stage2-ensemble", action="store_true")
    parser.add_argument("--out", default=None)
    parser.add_argument("--stage", default=str(Path.home() / ".top40v63-stage"),
                        help="staged kit/training root (final-law artifacts, P2/P4/P6)")
    parser.add_argument("--training", default=None, help="explicit training mount (overrides stage scan)")
    parser.add_argument("--jobs", type=int, default=1,
                        help="V63 I4: measure books in parallel via child processes (same script, "
                             "--prefetch-team); finished reports are reused, so re-running resumes")
    parser.add_argument("--prefetch-team", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--determinism-proof", default=None, metavar="TEAM",
                        help="V63 I4: measure TEAM twice into a scratch dir and byte-compare reports")
    parser.add_argument("--dry-run-teams", type=int, default=3,
                        help="how many IS books the shadow dry run rehearses (default 3)")
    parser.add_argument("--dry-run-artifacts", action="store_true",
                        help="V63 I7: organizer-side shadow dry run of the P2/P4/P6 artifact stack on "
                             "already-measured IS artifacts over the DEVELOPMENT window; sealed windows "
                             "are never read; output is never participant-visible")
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
        try:
            _deep = json.loads(deep_path.read_text())
        except json.JSONDecodeError as exc:
            raise SystemExit(f"deep-dive candidates.json is corrupt ({exc}); re-run the deep dive before revealing")
        for row in _deep:
            deep_map[row["team"]] = row

    if args.all_passing and args.all_teams:
        raise SystemExit("--all-passing and --all-teams conflict; pick one")
    # C1 (adversarial review): refuse to reveal on burned windows — registry-checked, not memo-based.
    if args.phase in ("holdout", "catchup"):
        # pass-5 (self-caught): reveal-time authority is the SEAL-TIME registry snapshot pinned
        # in the release, not the live registry — between seal and reveal the organizer
        # legitimately observes forward data (paper desks), and a live re-check would reject the
        # edition's own sealed windows. Live-registry freshness is enforced once, at seal time.
        from crypto_trade.tournament.v63.design import sealed_window_authority
        # pass-5 F4: reveal-time authority honours a disclosed fixed-benchmark design; the
        # canary-over-real check stays a SEAL-time concern (prepare_release), so the snapshot
        # copy here cannot be a canary. Registry problems are lawful refusals, not tracebacks.
        try:
            offenders = sealed_window_authority(
                design, registry_path=Path(args.release) / "registry-snapshot.json")
        except (ValueError, FileNotFoundError) as exc:
            raise SystemExit(f"SEALED WINDOW AUTHORITY UNPROVABLE for {args.phase}: {exc}")
        if offenders:
            raise SystemExit("SEALED WINDOW AUTHORITY VIOLATED — the registry state that "
                             "authorized this seal already covered it; refusing to reveal:\n  "
                             + "\n  ".join(offenders))
        # pass-3 HIGH: prove the registry is still append-only relative to this seal's snapshot
        # (load_release already verified the snapshot matches the sealed digest).
        from crypto_trade.tournament.v63.design import registry_contains
        from crypto_trade.tournament.v63.qualification import BURNED_REGISTRY
        snap_path = release_path / "registry-snapshot.json"
        live_path = ROOT / BURNED_REGISTRY
        if snap_path.is_file() and live_path.is_file():
            violations = registry_contains(json.loads(snap_path.read_text()),
                                          json.loads(live_path.read_text()))
            if violations:
                raise SystemExit("REGISTRY TAMPER — refusing to reveal:\n  " + "\n  ".join(violations))
    chosen = select_candidates(is_release_path, include_failed=args.all_teams)
    if not chosen:
        raise SystemExit("no candidates found in release/simple/")

    out = Path(args.out).resolve() if args.out else release_path / args.phase
    out.mkdir(parents=True, exist_ok=True)
    results = []
    v63_evals: dict[str, dict] = {}

    # --- V63 I4: determinism proof (measure one book twice, byte-compare) ---
    if args.determinism_proof:
        return _determinism_proof(args, release_path, is_release_path, out, chosen, families)

    # --- V63 I7: shadow dry run of the artifact stack on organizer-side IS artifacts ---
    if args.dry_run_artifacts:
        return _dry_run_artifacts(args, release, design, is_release_path, out, chosen, families)

    # --- V63 I4: parallel prefetch of the heavy measure() per book ---
    if args.jobs > 1 and not args.prefetch_team:
        pending = [
            team for team, number in chosen
            if not (out / team / "report" / "report.json").is_file()
        ]
        print(f"=== V63 parallel measure: {len(pending)} books pending, jobs={args.jobs} ===", flush=True)
        queue = list(pending)
        running: list[tuple[str, subprocess.Popen, Path]] = []
        failures: list[tuple[str, int, Path]] = []
        while queue or running:
            while queue and len(running) < max(1, args.jobs):
                team = queue.pop(0)
                cmd = [
                    sys.executable, str(Path(__file__).resolve()),
                    "--release", str(release_path), "--phase", args.phase,
                    "--prefetch-team", team, "--stage", str(args.stage),
                ]
                if args.is_release:
                    cmd += ["--is-release", str(is_release_path)]
                if args.out:
                    cmd += ["--out", str(out)]
                if args.all_teams:
                    cmd += ["--all-teams"]
                if args.all_passing:
                    cmd += ["--all-passing"]
                if args.training:
                    cmd += ["--training", str(args.training)]
                log = out / f"prefetch-{team}.log"
                handle = open(log, "ab")
                try:
                    proc = subprocess.Popen(cmd, stdout=handle, stderr=subprocess.STDOUT)
                    running.append((team, proc, log, handle))
                    print(f"    prefetch started {team} (log {log.name})", flush=True)
                finally:
                    time.sleep(3)
            try:
                time.sleep(20)
            except KeyboardInterrupt:
                for team, proc, log, handle in running:
                    proc.terminate()
                for team, proc, log, handle in running:
                    try:
                        proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    handle.close()
                print("=== prefetch interrupted; children stopped; re-run the same command to resume ===", flush=True)
                return 130
            still = []
            for entry in running:
                team, proc, log, handle = entry
                if proc.poll() is None:
                    still.append(entry)
                else:
                    handle.close()
                    if proc.returncode != 0:
                        failures.append((team, proc.returncode, log))
            running = still
        for entry in running:
            entry[3].close()
        if failures:
            for team, code, log in failures:
                print(f"    PREFETCH FAILED {team} rc={code} log={log}", flush=True)
            raise SystemExit("parallel prefetch failed; inspect logs, then re-run to resume")
        print("=== prefetch complete; assembling ===", flush=True)

    basket_full = None
    scope_windows = None
    kit_dir = training_root = None
    if args.phase in ("holdout", "catchup"):
        kit_dir, training_root = _stage_dirs(Path(args.stage).expanduser(), release)
        if args.training:
            training_root = Path(args.training).expanduser().resolve()
        basket_full = basket_daily_equity(release.store)
        start, end = _phase_window(design, args.phase)
        basket_scope = basket_full.loc[(basket_full.index >= start) & (basket_full.index < end)]
        basket_scope = basket_scope / basket_scope.iloc[0]
        scope_windows = classify_from_design(basket_scope, design)

    # Pre-frozen blind Stage-2 ensemble (strictly zero holdout visibility)
    stage2_lane = None
    if not args.no_stage2_ensemble and not args.prefetch_team and (design.get("generalization") or {}).get("stage2_ensemble"):
        sel, stage2_lane = prepare_stage2_blind_ensemble(
            release_path, chosen, deep_map, families, design, is_release_path=is_release_path
        )
        if stage2_lane is not None:
            leg_names = ", ".join(r["team"] for r in sel["selected"])
            print(f"=== Stage-2 blind ensemble QUALIFIED ({leg_names}) -> evaluating on {args.phase}", flush=True)
        else:
            print(
                f"=== Stage-2 blind ensemble not formed "
                f"(formation={sel.get('formation')}, legs={len(sel.get('selected') or [])}/"
                f"min_families={sel['policy']['min_families']}); composite stays a diagnostic, never sealed-measured",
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

    if args.prefetch_team:
        eval_items = [e for e in eval_items if e[0] == args.prefetch_team]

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
            # H1 (adversarial review): cached measurements are reused ONLY when sealed under the
            # current engine identity and the requested phase; stale evidence fails loudly instead
            # of mixing two engines' (or two windows') numbers into one field.
            from crypto_trade.tournament.v63.qualification import implementation_identity
            from crypto_trade.tournament.v9.artifacts import digest as _digest
            eng = implementation_identity()
            rb = (report.get("binding") or {}).get("engine")
            if rb != eng:
                raise SystemExit(
                    f"{target}/report.json was sealed under engine {str(rb)[:12]} but the engine is now "
                    f"{eng[:12]}. Do NOT re-measure a sealed window across an engine change: STOP, "
                    "record the identity break in exposures.json, and treat every book measured under "
                    "the old engine as measured (burned) per organizer law."
                )
            if (report.get("binding") or {}).get("design") != _digest(design):
                raise SystemExit(
                    f"{target}/report.json was sealed against a different design digest; refusing to reuse"
                )
            if report.get("phase") != args.phase:
                raise SystemExit(
                    f"{target}/report.json is phase={report.get('phase')!r} but --phase={args.phase!r}; "
                    "wrong --out directory for this phase"
                )
        else:
            if target.exists() and any(target.iterdir()):
                # M2 (adversarial review): crashed residue blocks measure()'s fresh-root rule.
                # Preserve it under a new name (never delete) and re-measure cleanly.
                stamp = pd.Timestamp.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                partial = target.parent / f"report.partial-{stamp}"
                target.rename(partial)
                print(f"    note: partial crashed evidence preserved at {partial}", flush=True)
            print(f"=== {team} r{number} [{family}] on {args.phase}", flush=True)
            report = measure(str(release_path), lane, target, phase=args.phase, family=family)

        summary = summarise(dict(report, root=str(target)))
        scenario1 = (report.get("scenarios") or {}).get("cost-1.0") or {}
        scenario2 = (report.get("scenarios") or {}).get("cost-2.0") or {}
        phase1 = (scenario1.get("phases") or {}).get(args.phase) or {}
        phase2 = (scenario2.get("phases") or {}).get(args.phase) or {}
        holdout1 = (scenario1.get("phases") or {}).get("holdout") or {}
        if dev_sharpe is None:
            dev_sharpe = (scenario1.get("phases") or {}).get("development", {}).get("net_sharpe")

        # V63 wall law: replayed self-test — integrity (claim vs kit-engine replay of the
        # declared pre-wall split) and optimism (claimed test Sharpe minus sealed phase Sharpe,
        # the generalization gap the teams were solely responsible for). Organizer-side evidence.
        _selftest = None
        _st_meta = is_release_path / "simple" / f"{team}-r{number}" / "v63_meta.json"
        if _st_meta.is_file():
            try:
                _selftest = (json.loads(_st_meta.read_text()) or {}).get("selftest")
            except Exception:
                _selftest = None
        if not isinstance(_selftest, dict):
            _selftest = None
        _opt = None
        if _selftest and _selftest.get("replay_sharpe_1x") is not None \
                and phase1.get("net_sharpe") is not None:
            _opt = round(float(phase1["net_sharpe"]) - float(_selftest["replay_sharpe_1x"]), 3)
        record = dict(
            team=team,
            round=number,
            family=family,
            is_passed=is_passed,
            selftest_claim=(_selftest or {}).get("claimed_net_sharpe"),
            selftest_replay=(_selftest or {}).get("replay_sharpe_1x"),
            integrity_delta=(_selftest or {}).get("integrity_delta"),
            optimism_gap=_opt,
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

        if basket_full is not None and scope_windows is not None:
            daily_path = target / "cost-1.0" / "daily_returns.csv.gz"
            if daily_path.is_file():
                book_daily = load_daily(daily_path)
                start, end = _phase_window(design, args.phase)
                book_eq = (1.0 + book_daily).cumprod()
                book_scope = book_eq.loc[(book_eq.index >= start) & (book_eq.index < end)]
                basket_scope = basket_full.loc[(basket_full.index >= start) & (basket_full.index < end)]
                if len(book_scope) >= 2 and len(basket_scope) >= 2:
                    book_scope = book_scope / book_scope.iloc[0]
                    basket_scope = basket_scope / basket_scope.iloc[0]
                    art_path = target / "v63-artifacts.json"
                    if art_path.is_file():
                        _arts = json.loads(art_path.read_text())
                        from crypto_trade.tournament.v63.qualification import organizer_tools_digest
                        from crypto_trade.tournament.v9.artifacts import digest as _digest
                        # H1: the tool/design stamps written with the cache must match current.
                        if _arts.get("organizer_tools") != organizer_tools_digest():
                            raise SystemExit(
                                f"{art_path} was produced by a DIFFERENT organizer tool stack; "
                                "refusing to reuse sealed-phase artifacts across tool changes"
                            )
                        if _arts.get("design") != _digest(design):
                            raise SystemExit(f"{art_path} carries a different design digest; refusing to reuse")
                        if _arts.get("training_sha256") != _kit_identity(training_root):
                            raise SystemExit(
                                f"{art_path} was produced against a DIFFERENT training mount; "
                                "sealed-phase inputs must not mix data versions"
                            )
                        if _arts.get("kit_sha256") != _kit_identity(kit_dir):
                            raise SystemExit(
                                f"{art_path} was produced by a DIFFERENT staged kit/training mount; "
                                "sealed-phase P2/P4/P6 inputs must not mix kit versions"
                            )
                        rally_curves, capacity_curve, mech_panel = (
                            _arts["rally_curves"], _arts["capacity_curve"], _arts["mech_panel"]
                        )
                        print("    V63 artifacts reused from cache (identity-checked resume)", flush=True)
                    else:
                        rally_curves, capacity_curve, mech_panel = _v63_artifacts(
                            lane, target, release.store, design, kit_dir, training_root,
                            window=(start, end),
                        )
                        from crypto_trade.tournament.v63.qualification import organizer_tools_digest
                        from crypto_trade.tournament.v9.artifacts import digest as _digest
                        art_path.write_text(json.dumps(
                            dict(
                                rally_curves=rally_curves,
                                capacity_curve=capacity_curve,
                                mech_panel=mech_panel,
                                # I1: organizer reporting stack identity travels with every artifact,
                                # separate from the engine binding that sealed the measurement.
                                organizer_tools=organizer_tools_digest(),
                                design=_digest(design),
                                kit=str(kit_dir),
                                kit_sha256=_kit_identity(kit_dir),
                                training=str(training_root),
                                training_sha256=_kit_identity(training_root),
                            ),
                            indent=2, sort_keys=True, default=str) + "\n")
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
                    v63_evals[team] = ev
                    record["v63_generalization"] = ev

        results.append(record)
        sh_txt = "n/a" if record["sharpe"] is None else f"{record['sharpe']:+.2f}"
        ret_txt = "n/a" if record["return_"] is None else f"{record['return_']*100:+.1f}%"
        dd_txt = "n/a" if record["drawdown"] is None else f"{record['drawdown']*100:.1f}%"
        print(f"    {args.phase} Sh={sh_txt} ret={ret_txt} dd={dd_txt} status={record['status']}", flush=True)

    if args.prefetch_team:
        print(f"=== prefetch {args.prefetch_team}: report + artifacts cached under {out}\n=== prefetch done ===", flush=True)
        return 0

    (out / "field.json").write_text(json.dumps(results, indent=2, sort_keys=True, default=str) + "\n")
    if v63_evals:
        ranked = final_evaluation.rank_field(v63_evals)
        (out / "v63-ranking.json").write_text(
            json.dumps(dict(ranked=ranked, details=v63_evals), indent=2, sort_keys=True, default=str) + "\n"
        )
        print("\n=== V63 Generalization Ranking (certified books first, worst-regime Sharpe - 0.5*decay) ===")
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
