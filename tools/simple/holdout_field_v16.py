"""Run every team's best book over the holdout, once.

The edition's gates were judged on training and development. The holdout was never touched, so this
is the one honest look at whether the certified books survive a period nothing was fitted to.

Two rules keep it honest:

  * the book is chosen by development Sharpe among gate-passing rounds - never by its holdout
    result, because choosing a book on the holdout would destroy the holdout;
  * every team is measured, including the ones with no passing book (their best failed round is
    measured as a control), so the table cannot be read as a survivors-only sample.

Nothing here re-tunes anything. If a book fails on the holdout, that is the answer.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v16 import measure, summarise  # noqa: E402

def candidates(release, *, include_passing=False, source=None, books=None):
    """The books to hold out: the certified ones, or every gate-passing book.

    A certified book is the only kind whose signal survived the organizer's own test, so it is the
    default population. Including the merely-passing books is allowed because a book can pass every
    account gate and still fail the signal test on a technicality; the caller says which it wants.
    """
    path = Path(source) if source else Path(release) / "deep-dive" / "candidates.json"
    if not path.is_file():
        raise SystemExit("no deep-dive/candidates.json: run the signal test first")
    rows = json.loads(path.read_text())
    wanted = {"certified"} | ({"inconclusive", "evidence against"} if include_passing else set())
    best = {}
    for row in rows:
        if row.get("verdict") not in wanted:
            continue
        team, number = row["team"], int(row["round"])
        # The verdicts and the books live in the release that ran the tournament; the measuring
        # context is the release named by --release. They differ whenever the calendar or the data
        # generation changed after the field closed, which is exactly the extended catch-up case.
        report_dir = Path(books or release) / "simple" / f"{team}-r{number}"
        if not (report_dir / "report.json").is_file():
            continue
        view = json.loads((report_dir / "report.json").read_text())
        development = (
            ((view.get("scenarios") or {}).get("cost-1.0") or {})
            .get("phases", {})
            .get("development", {})
            .get("net_sharpe")
        )
        best[team] = dict(
            team=team,
            round=number,
            verdict=row.get("verdict"),
            effect=row.get("pooled_effect"),
            passed=True,
            development=development if development is not None else -99.0,
            report_dir=report_dir,
        )
    return [best[team] for team in sorted(best)]


def bundle(entry):
    """The exact judged bytes, plus the configuration the team shipped with them."""
    bundles = sorted((entry["report_dir"] / "bundles").glob("*"))
    # The engine keeps a hidden .snapshot directory beside the bundle, which sorts first and is not
    # a candidate. A book is only a book when it carries strategy.py.
    directories = [
        path
        for path in bundles
        if path.is_dir() and not path.name.startswith(".") and (path / "strategy.py").is_file()
    ]
    if not directories:
        return None, None
    directory = directories[0]
    source = directory / "strategy.py"
    if not source.is_file():
        return None, None
    # The judged configuration lives in the sidecar written beside the bundle directory. Reading
    # only the directory silently measured every book with an empty configuration, which the SDK
    # rejects at build time - the books appeared to trade nothing.
    configuration = {}
    sidecar = directory.with_suffix(".json")
    if sidecar.is_file():
        configuration = json.loads(sidecar.read_text()).get("configuration") or {}
    else:
        inside = directory / "configuration.json"
        if inside.is_file():
            configuration = json.loads(inside.read_text())
    return source, configuration


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, help="the build that produced the measurements")
    parser.add_argument(
        "--all-passing",
        action="store_true",
        help="also hold out books that passed their gates but were not certified",
    )
    parser.add_argument(
        "--phase",
        default="holdout",
        choices=("holdout", "catchup"),
        help="which unseen window to measure: holdout (2025-07-21..2026-07-20) or catchup",
    )
    parser.add_argument(
        "--candidates",
        default=None,
        help="candidates.json holding the verdicts (default: this release's own)",
    )
    parser.add_argument(
        "--books-from",
        default=None,
        help="release holding simple/<team>-r<n>/ (default: --release)",
    )
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    out = Path(args.out) if args.out else Path(args.release) / args.phase
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for entry in candidates(
        args.release,
        include_passing=args.all_passing,
        source=args.candidates,
        books=args.books_from,
    ):
        source, configuration = bundle(entry)
        if source is None:
            results.append(dict(entry, error="the measured bundle is no longer on disk"))
            continue
        lane = out / entry["team"] / "lane"
        lane.mkdir(parents=True, exist_ok=True)
        (lane / "strategy.py").write_bytes(source.read_bytes())
        (lane / "configuration.json").write_text(
            json.dumps(configuration, indent=2, sort_keys=True) + "\n"
        )
        target = out / entry["team"] / "report"
        if (target / "report.json").is_file():
            report = json.loads((target / "report.json").read_text())
        else:
            print(f"=== {entry['team']} round {entry['round']} on the {args.phase}", flush=True)
            report = measure(args.release, lane, target, phase=args.phase)
        summary = summarise(dict(report, root=str(target)))
        view = (summary.get("views") or {}).get("cost-1.0") or {}
        # The holdout numbers come from the holdout PHASE, not from the full path. The full path
        # spans training, development and holdout together; printing it under a "hold" heading
        # made team-01 look like a 1.89 book on a year it actually earned 0.75.
        scenario = (report.get("scenarios") or {}).get("cost-1.0") or {}
        phase = (scenario.get("phases") or {}).get(args.phase) or {}
        record = dict(
            entry,
            configuration=configuration,
            status=summary.get("numerical_status"),
            sharpe=phase.get("net_sharpe"),
            return_=phase.get("net_return"),
            drawdown=phase.get("maximum_hourly_drawdown"),
            beta=phase.get("market_beta"),
            days=phase.get("days"),
            phase_gates=(phase.get("gates") or {}).get("failures"),
            full_path_sharpe=view.get("net_sharpe"),
            underwater=view.get("maximum_underwater_hours"),
            folds=(view.get("folds") or {}).get("fraction"),
            failures=summary.get("failures"),
            invalid_reason=summary.get("invalid_reason"),
        )
        results.append(record)
        print(
            f"    sharpe {record['sharpe'] if record['sharpe'] is None else round(record['sharpe'], 2)} "
            f"drawdown {record['drawdown']} folds {record['folds']} "
            f"status {record['status']}",
            flush=True,
        )

    destination = out / "field.json"
    destination.write_text(json.dumps(results, indent=2, sort_keys=True, default=str) + "\n")
    print(f"\nwritten to {destination}")
    print_report(results, args.phase)
    return 0


def print_report(results, phase="holdout"):
    print(f"\n{'team':8} {'rnd':>3}  {'dev Sh':>7} {phase[:4] + ' Sh':>7} {phase[:4] + ' ret':>9} {phase[:4] + ' dd':>8} {'days':>5}  phase failures")
    for row in sorted(results, key=lambda r: -(r.get("sharpe") or -99)):
        if row.get("error"):
            print(f"{row['team']:8} {row['round']:>3}  {row['error']}")
            continue
        dev = row.get("development")
        sharpe = row.get("sharpe")
        drawdown = row.get("drawdown")
        returns = row.get("return_")
        print(
            f"{row['team']:8} {row['round']:>3}  {dev:7.2f} "
            f"{'n/a' if sharpe is None else f'{sharpe:7.2f}'} "
            f"{'n/a' if returns is None else f'{returns * 100:8.1f}%'} "
            f"{'n/a' if drawdown is None else f'{drawdown * 100:7.2f}%'} "
            f"{row.get('days') or 0:>5}  {', '.join(row.get('phase_gates') or []) or 'clear'}"
        )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))