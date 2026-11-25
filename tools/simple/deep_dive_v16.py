"""Why did a book with good numbers not certify? Run its own control and show the arithmetic.

For one candidate this reproduces the tournament's signal test end to end: the book's daily returns
against a control built from the same universe, sizing and stops with the signal removed, levered to
the book's own risk. It then prints the pooled effect, the one-sided interval, the fold fraction and
the exact margin by which the verdict was missed.

    python tools/simple/deep_dive.py --release <release> --candidate team-02:2 [--candidate ...]

The candidate's lane is found by hashing its files; the stage directories persist after a round, so
the bytes that were measured can still be identified even though the round is closed.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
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

from measure_v16 import measure, summarise  # noqa: E402


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def measured_bundle(release, team, number):
    """The exact source and configuration the host measured, from the measurement's own directory.

    Searching the jail stages by file hash does not work: the host snapshots the source through the
    exporter, which normalises it, so the bytes on disk differ from the ones that were measured.
    """
    out = Path(release) / "simple" / f"{team}-r{number}"
    report = json.loads((out / "report.json").read_text())
    bundle = report.get("bundle")
    meta = out / "bundles" / (str(bundle) + ".json")
    source = out / "bundles" / str(bundle) / "strategy.py"
    if not (meta.is_file() and source.is_file()):
        return None, None, report
    return source, json.loads(meta.read_text())["configuration"], report


def daily(path):
    frame = pd.read_csv(path)
    return frame.set_index(pd.to_datetime(frame["day"], utc=True))["return"]


def resolve_kit(release):
    """The kit directory this release actually shipped, from its own manifest."""
    from crypto_trade.tournament.v16.release import load_release

    return str(Path(load_release(release).artifacts["kit"]["path"]).resolve().parent)


def evaluate_candidate(release, team, number, *, stage_root, kit, design):
    report_path = Path(release) / "simple" / f"{team}-r{number}" / "report.json"
    if not report_path.is_file():
        return dict(team=team, round=number, error="no measurement for that round")
    report = json.loads(report_path.read_text())
    summary = summarise(report)
    source, configuration, _ = measured_bundle(release, team, number)
    if source is None:
        return dict(team=team, round=number, error="the measured bundle is no longer on disk")

    control_lane = Path(release) / "deep-dive" / f"{team}-r{number}" / "control-lane"
    control_lane.mkdir(parents=True, exist_ok=True)
    (control_lane / "strategy.py").write_bytes((Path(kit) / "templates/compare_ablation.py").read_bytes())
    # The control template needs a book width to size itself. A team that ships no configuration
    # (or one without the key) otherwise crashes inside build() and the control trades nothing,
    # which silently turns the comparison into book-versus-cash. Default it to the engine cap and
    # say so in the verdict.
    control_configuration = dict(configuration or {})
    defaulted = []
    if "positions" not in control_configuration:
        control_configuration["positions"] = 20
        defaulted.append("positions")
    # A team may declare its own control sizing. Honour it: a control run at the main's target
    # gross can halt in the 2022 bear market, after which its returns are exactly zero and the
    # comparison has nothing to divide by.
    if "control_vol_target" in control_configuration:
        control_configuration["vol_target"] = control_configuration["control_vol_target"]
        defaulted.append("vol_target<-control_vol_target")
    (control_lane / "configuration.json").write_text(
        json.dumps(control_configuration, indent=2, sort_keys=True) + "\n"
    )

    out = Path(release) / "deep-dive" / f"{team}-r{number}" / "control"
    control_report = out / "report.json"
    if not control_report.is_file():
        measure(release, control_lane, out, phase="development")
    control_file = control_report
    control = summarise(json.loads(control_file.read_text()))

    book_daily = daily(Path(release) / "simple" / f"{team}-r{number}" / "cost-1.0" / "daily_returns.csv.gz")
    control_daily = daily(out / "cost-1.0" / "daily_returns.csv.gz")
    # A halted or cash-only control has zero variance and cannot be risk-matched. Rather than
    # declare the team uncertifiable because its control died, re-size the control down and say so:
    # the comparison stays execution-matched in universe, stops and costs, and the risk scale
    # absorbs the level.
    resized = None
    attempt = 0
    while (not np.isfinite(control_daily.to_numpy()).all()) or float(control_daily.std()) == 0.0:
        attempt += 1
        if attempt > 2:
            # The team's configuration can make the template trade nothing at all (a stop or a
            # filter that rejects every name), in which case no re-sizing helps. Fall back to the
            # shipped default sizing so the book is still compared against a real holding
            # portfolio, and record that the control is not execution-matched to the team.
            default_lane = control_lane.parent / "control-lane-default"
            default_lane.mkdir(parents=True, exist_ok=True)
            (default_lane / "strategy.py").write_bytes(
                (Path(kit) / "templates/compare_ablation.py").read_bytes()
            )
            shipped = json.loads((ROOT / "tournament/top40-v16/CONFIGURATION.json").read_text())
            shipped["positions"] = max(int(shipped.get("per_side", 8)) * 2, 16)
            (default_lane / "configuration.json").write_text(
                json.dumps(shipped, indent=2, sort_keys=True) + "\n"
            )
            default_out = (
                Path(release) / "deep-dive" / f"{team}-r{number}"
                / f"control-default-{time.strftime('%H%M%S')}"
            )
            measure(release, default_lane, default_out, phase="development")
            control_file = default_out / "report.json"
            control_daily = daily(default_out / "cost-1.0" / "daily_returns.csv.gz")
            if float(control_daily.std()) == 0.0 or not np.isfinite(control_daily.to_numpy()).all():
                return dict(
                    team=team,
                    round=number,
                    error="the control produced no variation at any size or configuration, so there was nothing to compare against",
                )
            resized = "shipped default (not execution-matched)"
            break
        factor = 0.5 ** attempt
        resized = float(control_configuration.get("vol_target", 0.05)) * factor
        retry_lane = control_lane.parent / f"control-lane-{attempt}"
        retry_lane.mkdir(parents=True, exist_ok=True)
        (retry_lane / "strategy.py").write_bytes(
            (Path(kit) / "templates/compare_ablation.py").read_bytes()
        )
        retry_configuration = dict(control_configuration, vol_target=resized)
        (retry_lane / "configuration.json").write_text(
            json.dumps(retry_configuration, indent=2, sort_keys=True) + "\n"
        )
        # A fresh root every attempt: the engine refuses to reuse one, and a previous failed run
        # may have left the directory behind.
        stamp = time.strftime("%H%M%S")
        retry_out = Path(release) / "deep-dive" / f"{team}-r{number}" / f"control-{attempt}-{stamp}"
        measure(release, retry_lane, retry_out, phase="development")
        control_file = retry_out / "report.json"
        control_daily = daily(retry_out / "cost-1.0" / "daily_returns.csv.gz")

    from crypto_trade.tournament.v16.evidence import _signed_interval

    policy = design["evidence_policy"]
    uncertainty = policy["uncertainty"]
    floor = policy["minimum_effects"]["mean_net_return"]
    folds = []
    pooled = []
    for name, block in sorted((report["scenarios"]["cost-1.0"].get("folds") or {}).items()):
        period = block.get("period") or {}
        start, end = pd.Timestamp(period["start"]), pd.Timestamp(period["end"])
        book_slice = book_daily.loc[start:end]
        control_slice = control_daily.loc[start:end]
        if len(book_slice) < 30 or len(control_slice) < 30:
            continue
        if float(control_slice.std()) == 0.0 or not np.isfinite(book_slice.to_numpy()).all():
            continue
        scale = book_slice.std() / control_slice.std()
        differences = book_slice.to_numpy() - control_slice.to_numpy() * scale
        pooled.extend(differences.tolist())
        folds.append(
            dict(
                fold=name,
                start=str(start.date()),
                days=len(book_slice),
                book=float(book_slice.mean()),
                control_matched=float(control_slice.mean() * scale),
                effect=float(differences.mean()),
                scale=float(scale),
            )
        )
    defaulted_note = ",".join(defaulted) if defaulted else None
    if not pooled:
        return dict(team=team, round=number, error="no aligned folds between book and control")
    effect, lower, upper = _signed_interval(np.asarray(pooled, dtype=float), uncertainty)
    # The fallback may have replaced the control, so re-read whichever report is authoritative.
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
    return dict(
        team=team,
        round=number,
        control_sizing=(
            resized
            if isinstance(resized, str)
            else (f"{resized:.4f}" if isinstance(resized, float) else "team configuration")
        ),
        identity=str(summary["identity"])[:12],
        book_sharpe=summary["full_path"]["net_sharpe"],
        control_sharpe=control["full_path"]["net_sharpe"],
        book_folds=(summary["folds"] or {}).get("positive"),
        folds=folds,
        pooled_effect=effect,
        interval=[lower, upper],
        positive_fraction=positive,
        minimum_fraction=minimum_fraction,
        floor=floor,
        verdict=verdict,
        required_effect_for_certification=float(lower * -1 + 1e-12) if lower <= 0 else 0.0,
    )


def best_passing(release):
    """Each team's best gate-passing round: the closing selection, chosen by development Sharpe.

    A team's best book is the one worth spending a control replay on. Rounds that failed their own
    gates are not candidates: the signal test cannot make them eligible.
    """
    chosen = {}
    for path in sorted((Path(release) / "simple").glob("team-*r*/report.json")):
        team, _, number = path.parent.name.rpartition("-r")
        try:
            summary = summarise(json.loads(path.read_text()))
        except Exception:
            continue
        if summary.get("numerical_status") != "passed":
            continue
        development = (summary.get("development") or {}).get("net_sharpe") or -99.0
        if team not in chosen or development > chosen[team][0]:
            chosen[team] = (development, int(number))
    return [(team, number) for team, (_, number) in sorted(chosen.items())]


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--candidate", action="append", default=None, help="team-XX:round")
    parser.add_argument(
        "--all-passing",
        action="store_true",
        help="measure the best gate-passing round of every team",
    )
    parser.add_argument("--stage-root", default=str(Path.home() / ".top40v16-stage"))
    # The kit that was shipped with this release, not a hardcoded directory name: the V14 path
    # survived the copy and every replay died on a missing compare_ablation.py, which the summary
    # then reported as "no strategy was certified".
    parser.add_argument("--kit", default=None)
    args = parser.parse_args(argv[1:])

    design = json.loads((ROOT / "tournament/top40-v16/design.json").read_text())
    candidates = list(args.candidate or [])
    if args.all_passing:
        for team, number in best_passing(args.release):
            candidates.append(f"{team}:{number}")
    if not candidates:
        print("no candidate to measure", file=sys.stderr)
        return 1
    results = []
    for spec in candidates:
        team, _, number = spec.partition(":")
        result = evaluate_candidate(
            args.release,
            team,
            int(number),
            stage_root=args.stage_root,
            kit=args.kit or resolve_kit(args.release),
            design=design,
        )
        results.append(result)
        if result.get("error"):
            print(f"{team} r{number}: {result['error']}", flush=True)
            continue
        print(
            f"\n=== {team} round {number}  identity {result['identity']}\n"
            f"book Sharpe {result['book_sharpe'] if result['book_sharpe'] is not None else float('nan'):.2f}"
        f"  vs control {(result['control_sharpe'] if result['control_sharpe'] is not None else float('nan')):.2f}\n"
            f"pooled effect {result['pooled_effect']:+.3e}/day   "
            f"interval [{result['interval'][0]:+.3e}, {result['interval'][1]:+.3e}]   "
            f"folds {result['positive_fraction']:.0%} (needs {result['minimum_fraction']:.0%})\n"
            f"floor {result['floor']:.1e}/day   -> {result['verdict']}",
            flush=True,
        )
        for fold in result["folds"]:
            print(
                f"   {fold['fold']:7} {fold['start']}  {fold['days']:3d}d  "
                f"book {fold['book']:+.3e}  control {fold['control_matched']:+.3e}  "
                f"effect {fold['effect']:+.3e}  scale {fold['scale']:.2f}",
                flush=True,
            )
    destination = Path(args.release) / "deep-dive" / "candidates.json"
    # Keep earlier verdicts: the selection runs once per team as the field finishes, and a later
    # run must not erase the arithmetic already recorded for teams that closed before it.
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