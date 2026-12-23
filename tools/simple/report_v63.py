"""Summarise every simple measurement of an edition: one row per round, one best candidate per team.

The simple model leaves its evidence in ``<release>/simple/<team>-r<round>/report.json`` and the
team-facing verdict in the lane's ``feedback.json``. This reads the reports directly, so the summary
is the engine's own numbers rather than anything a team wrote.

    python tools/simple/report.py --release <release> [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v63 import summarise  # noqa: E402
from crypto_trade.tournament.v63.reporting import measurement_semantics  # noqa: E402

GATES = dict(
    # V63 wall geography: the development-Sharpe hurdle is abolished. The visible slice is the
    # only span feedback ever came from, and ranking or gating on it optimized exactly what
    # later failed unseen (prior-edition reflection). Book gates below are risk-shape only.
    drawdown=0.12,
    underwater_hours=13140,
    positive_folds=0.625,
)


def rows(release):
    release = Path(release).resolve()
    meta = json.loads((release / "release.json").read_text())
    activity_floor = meta["design"]["evaluation"]["thresholds"]["minimum_active_hour_fraction"]
    found = []
    for report_path in sorted((release / "simple").glob("team-*r*/report.json")):
        group = report_path.parent.name  # team-01-r2
        team, _, round_number = group.rpartition("-r")
        try:
            summary = summarise(json.loads(report_path.read_text()))
        except Exception as error:  # a partial report is not a result
            found.append(dict(team=team, round=int(round_number), error=str(error)[:120]))
            continue
        summary.update(team=team, round=int(round_number))
        summary["semantics"] = measurement_semantics(
            summary["full_path"], activity_floor=activity_floor,
            halted=summary.get("halted"), ruined=summary.get("ruined"),
        )
        found.append(summary)
    return found


def verdict(row):
    """Eligible on the book's own gates. The signal test is a separate, later measurement."""
    full, development, folds = row.get("full_path") or {}, row.get("development") or {}, row.get("folds") or {}
    if row.get("numerical_status") != "passed":
        return "failed"
    if (full.get("account_drawdown") or 9) > GATES["drawdown"]:
        return "failed"
    if (full.get("maximum_underwater_hours") or 9e9) > GATES["underwater_hours"]:
        return "failed"
    if (folds.get("fraction") or 0) < GATES["positive_folds"]:
        return "failed"
    return "passes book gates"


def mechanisms(release):
    """Any mechanism verdicts the teams produced themselves with the optional engine."""
    release = Path(release).resolve()
    found = []
    for path in sorted((release / "assessments").glob("team-*/*/*.json")):
        try:
            value = json.loads(path.read_text())
        except Exception:
            continue
        mechanism = value.get("mechanism") or {}
        comparisons = mechanism.get("comparisons") or {}
        effects = [
            row.get("effect")
            for key, row in comparisons.items()
            if key.startswith("ablation") and isinstance(row, dict) and row.get("effect") is not None
        ]
        found.append(
            dict(
                team=value.get("team"),
                round=value.get("round"),
                identity=(value.get("identity") or "")[:12],
                numerical=value.get("numerical_status"),
                mechanism=mechanism.get("status"),
                ablation_effects=sorted({round(effect, 7) for effect in effects})[:4],
                eligible=value.get("eligible_for_outer"),
            )
        )
    return found


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv[1:])

    measured = rows(args.release)
    for row in measured:
        if "error" not in row:
            row["verdict"] = verdict(row)
    if args.json:
        print(json.dumps(measured, indent=2, sort_keys=True, default=str))
        return 0

    if not measured:
        print("no simple measurements yet")
        return 0
    print(f"{'team':8} {'rnd':>3}  {'sharpe':>7} {'vol':>6} {'gross':>6} {'meas':>5} {'dev':>6} {'dd':>6} {'folds':>6}  verdict")
    for row in measured:
        if "error" in row:
            print(f"{row['team']:8} {row['round']:>3}  unreadable report: {row['error']}")
            continue
        full, development, folds = row["full_path"], row["development"], row["folds"]
        def show(value, scale=1.0, digits=2):
            return "  n/a " if value is None else f"{value * scale:>{digits + 4}.{digits}f}"
        sem = row["semantics"]
        print(
            f"{row['team']:8} {row['round']:>3}  {show(full.get('net_sharpe'))} "
            f"{show(sem['annualized_volatility'], 100.0)} {show(sem['mean_gross'])} "
            f"{str(sem['measured']):>5} "
            f"{show(development.get('net_sharpe'))} {show(full.get('account_drawdown'), 100.0)} "
            f"{folds.get('positive', 0)}/{folds.get('count', 0):<4} {row['verdict']}"
        )

    print()
    best = {}
    for row in measured:
        if row.get("error") or row["verdict"] == "failed":
            continue
        sharpe = (row["development"] or {}).get("net_sharpe") or -9
        if row["team"] not in best or sharpe > best[row["team"]][1]:
            best[row["team"]] = (row, sharpe)
    verdicts = mechanisms(args.release)
    print()
    if verdicts:
        print("mechanism verdicts the teams produced with the optional engine:")
        for row in verdicts:
            print(
                f"  {row['team']} r{row['round']}  {row['identity']}  numerical {row['numerical']}  "
                f"mechanism {row['mechanism']}  eligible {row['eligible']}  ablation {row['ablation_effects']}"
            )
    else:
        print("no mechanism verdicts yet: no team has spent its optional engine run on the signal test")
    print()
    if best:
        print("best book-gate-passing candidate per team (the signal test still has to run):")
        for team, (row, sharpe) in sorted(best.items()):
            print(f"  {team}  round {row['round']}  development Sharpe {sharpe:+.2f}  identity {str(row['identity'])[:12]}")
    else:
        print("no team has a candidate that passes the book's own gates yet")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))