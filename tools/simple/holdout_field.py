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

from measure import measure, summarise  # noqa: E402

# The edition ran on two implementation identities; the best book may live in either.
BUILDS = (
    "96b22473994b284c01645d959a498a590a1a133e1bc04d3ae4f57b3e66618703",
    "30dcf6e93165ad79764039aaf2bb530e8728cfe29bbb96cb3a44f9ac471c3bdf",
)


def candidates(root):
    """One entry per team: its best gate-passing round, or its best round if none passed."""
    best = {}
    for identity in BUILDS:
        release = Path(root) / identity
        for path in sorted((release / "simple").glob("team-*r*/report.json")):
            team, _, number = path.parent.name.rpartition("-r")
            try:
                summary = summarise(dict(json.loads(path.read_text()), root=str(path.parent)))
            except Exception:
                continue
            view = (summary.get("views") or {}).get("cost-1.0") or {}
            development = (view.get("development") or {}).get("net_sharpe")
            passed = summary.get("numerical_status") == "passed"
            entry = dict(
                team=team,
                round=int(number),
                build=identity[:12],
                passed=passed,
                development=development if development is not None else -99.0,
                report_dir=path.parent,
            )
            # A passing book always beats a failing one; among equals, the higher development Sharpe.
            rank = (passed, entry["development"])
            if team not in best or rank > (best[team]["passed"], best[team]["development"]):
                best[team] = entry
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
    parser.add_argument("--root", required=True, help="state root holding the builds")
    parser.add_argument("--release", required=True, help="current build, used as the measuring context")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    root = Path(args.root)
    out = Path(args.out) if args.out else root / "holdout"
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for entry in candidates(root):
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
            print(f"=== {entry['team']} round {entry['round']} on the holdout", flush=True)
            report = measure(args.release, lane, target, phase="holdout")
        summary = summarise(dict(report, root=str(target)))
        view = (summary.get("views") or {}).get("cost-1.0") or {}
        record = dict(
            entry,
            configuration=configuration,
            status=summary.get("numerical_status"),
            sharpe=view.get("net_sharpe"),
            drawdown=view.get("account_drawdown"),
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
    print_report(results)
    return 0


def print_report(results):
    print(f"\n{'team':8} {'rnd':>3}  {'dev Sh':>7} {'hold Sh':>7} {'drawdown':>9} {'underwater':>10} {'folds':>5}  result")
    for row in sorted(results, key=lambda r: -(r.get("sharpe") or -99)):
        if row.get("error"):
            print(f"{row['team']:8} {row['round']:>3}  {row['error']}")
            continue
        dev = row.get("development")
        sharpe = row.get("sharpe")
        drawdown = row.get("drawdown")
        print(
            f"{row['team']:8} {row['round']:>3}  {dev:7.2f} "
            f"{'n/a' if sharpe is None else f'{sharpe:7.2f}'} "
            f"{'n/a' if drawdown is None else f'{drawdown * 100:8.2f}%'} "
            f"{row.get('underwater') or 0:>10.0f} {int((row.get('folds') or 0) * 8):>2}/8  "
            f"{'passes' if row.get('status') == 'passed' else 'fails'}"
            f"{'  ' + ', '.join(row['failures'][:2]) if row.get('failures') else ''}"
        )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))