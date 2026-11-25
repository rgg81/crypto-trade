"""One review across two implementation identities.

The edition ran on two builds: the first for teams 01-08, and a second for teams 09-10 after a
legacy roster check was found to refuse the ninth team at launch. The difference between the two is
that single validation line, but a review that quietly sums them would be claiming that two
different programs produced one comparable field. They did not. This document keeps them apart,
says why, and still gives the reader one place to see every result.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure import summarise  # noqa: E402

BUILDS = (
    ("A", "96b22473994b284c01645d959a498a590a1a133e1bc04d3ae4f57b3e66618703", "teams 01-08"),
    ("B", "30dcf6e93165ad79764039aaf2bb530e8728cfe29bbb96cb3a44f9ac471c3bdf", "teams 09-10"),
)


def rows(release):
    out = []
    for path in sorted(Path(release).glob("simple/team-*r*/report.json")):
        team, _, number = path.parent.name.rpartition("-r")
        try:
            summary = summarise(dict(json.loads(path.read_text()), root=str(path.parent)))
        except Exception as exc:  # a broken measurement must not hide the others
            out.append(dict(team=team, round=int(number), error=str(exc)[:120]))
            continue
        book = summary.get("views", {}).get("cost-1.0") or {}
        development = (book.get("development") or {}).get("net_sharpe")
        out.append(
            dict(
                team=team,
                round=int(number),
                sharpe=book.get("net_sharpe"),
                development=development,
                drawdown=book.get("account_drawdown"),
                underwater=book.get("maximum_underwater_hours"),
                folds=book.get("folds", {}).get("fraction"),
                status=summary.get("numerical_status"),
            )
        )
    return out


def verdicts(release):
    path = Path(release) / "deep-dive" / "candidates.json"
    if not path.is_file():
        return []
    try:
        return json.loads(path.read_text())
    except Exception:
        return []


def number(value, digits=2, scale=1.0):
    return "n/a" if value is None else f"{value * scale:.{digits}f}"


def render(a, b):
    lines = [
        "# V14 edition review, both builds",
        "",
        "The edition ran on two implementation identities. The first covered teams 01-08. While it",
        "was closing, a legacy validation was found that hardcodes the engine's original eight-team",
        "roster, so teams 09 and 10 were refused at launch in every round: no jail, no turn, three",
        "seconds of clock each time. The check was replaced with the team-name shape (the ledger",
        "already proves membership before that point), the kit was rebuilt with the corrected",
        "participant manual, and teams 09 and 10 ran on the second identity.",
        "",
        "    build  implementation  teams       rounds measured",
    ]
    for tag, identity, scope in BUILDS:
        release = a if tag == "A" else b
        measured = len(list(Path(release).glob("simple/team-*r*/report.json")))
        lines.append(f"    {tag}      {identity[:12]}    {scope:12}  {measured}")
    lines += [
        "",
        "The two builds differ only in that validation line. Nothing about the data, the gates, the",
        "cost views or the signal test changed between them, so results can be read side by side -",
        "but they are not pooled into a single tournament score, because they are not one program.",
        "",
        "## Every round",
        "",
        "    build  team     rnd  sharpe    dev      dd   under  folds  verdict",
    ]
    for tag, release in (("A", a), ("B", b)):
        for row in rows(release):
            if row.get("error"):
                lines.append(f"    {tag}      {row['team']:8} {row['round']:>3}  ERROR {row['error']}")
                continue
            lines.append(
                f"    {tag}      {row['team']:8} {row['round']:>3}  {number(row['sharpe']):>6} "
                f"{number(row['development']):>6} {number(row['drawdown'], 2, 100):>6} "
                f"{number(row['underwater'], 0):>6} {number(row['folds'], 0, 8)}/8   "
                f"{'passes' if row['status'] == 'passed' else 'failed'}"
            )

    lines += [
        "",
        "## Signal test on each team's best passing book",
        "",
        "    build  team     rnd  book Sh  ctrl Sh   effect/day    interval                      folds  verdict",
    ]
    certified = []
    for tag, release in (("A", a), ("B", b)):
        for row in verdicts(release):
            if row.get("error"):
                lines.append(f"    {tag}      {row.get('team'):8} {row.get('round'):>3}  {row['error']}")
                continue
            low, high = row["interval"]
            lines.append(
                f"    {tag}      {row['team']:8} {row['round']:>3}  {row['book_sharpe']:7.2f} "
                f"{row['control_sharpe']:8.2f}  {row['pooled_effect']:+.3e}  "
                f"[{low:+.3e}, {high:+.3e}]  {row['positive_fraction']:5.0%}  {row['verdict']}"
            )
            if row.get("verdict") == "certified":
                certified.append((tag, row))

    lines += ["", f"## Certified strategies: {len(certified)}", ""]
    for tag, row in sorted(certified, key=lambda item: -item[1]["pooled_effect"]):
        lines.append(
            f"    {row['team']} round {row['round']}  "
            f"+{row['pooled_effect']:.2e}/day over holding, "
            f"{row['positive_fraction']:.0%} of folds positive   (build {tag})"
        )

    lines += [
        "",
        "## What the reader should weigh",
        "",
        "    team-05  ran one round, not three: an earlier infrastructure cascade emptied two of them.",
        "             Its single book certified anyway.",
        "    team-09  submitted the same book in all three rounds. It passes every gate, but three",
        "             identical rounds are one experiment, not three.",
        "    team-10  failed its first and last rounds on fold consistency at 2x costs; round 2 passed.",
        "    teams    every certified result above came from an organizer-side reproduction of the",
        "             signal test on the exact measured bytes, not from a participant-run evaluation.",
        "",
        "No real orders were placed and no capital was committed anywhere in this edition.",
    ]
    return "\n".join(lines) + "\n"


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="state root holding both releases")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    root = Path(args.root)
    a, b = (root / identity for _, identity, _ in BUILDS)
    for release in (a, b):
        if not (release / "simple").is_dir():
            print(f"missing measurements under {release}", file=sys.stderr)
            return 1
    destination = Path(args.out) if args.out else root / "COMBINED-FINAL-REVIEW.md"
    destination.write_text(render(a, b))
    print(f"written to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))