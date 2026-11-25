"""The final review document: every team, every round, every control, and what it proves.

Written to be read once at the end, so it states the terms of the test before the results and names
the failing check per round rather than only a verdict.

    python tools/simple/final_report.py --release <release> [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v16 import summarise  # noqa: E402


def collect(release):
    release = Path(release).resolve()
    rounds = []
    for path in sorted((release / "simple").glob("team-*r*/report.json")):
        team, _, number = path.parent.name.rpartition("-r")
        try:
            summary = summarise(json.loads(path.read_text()))
        except Exception as error:
            rounds.append(dict(team=team, round=int(number), error=str(error)[:160]))
            continue
        summary["team"] = team
        summary["round"] = int(number)
        rounds.append(summary)
    verdicts = []
    for path in sorted((release / "assessments").glob("team-*/*/*.json")):
        try:
            value = json.loads(path.read_text())
        except Exception:
            continue
        mechanism = value.get("mechanism") or {}
        comparisons = mechanism.get("comparisons") or {}
        ablation = sorted(
            {round(row["effect"], 8) for key, row in comparisons.items()
             if key.startswith("ablation") and isinstance(row, dict) and row.get("effect") is not None}
        )
        verdicts.append(
            dict(
                team=value.get("team"),
                round=value.get("round"),
                identity=(value.get("identity") or "")[:12],
                numerical=value.get("numerical_status"),
                mechanism=mechanism.get("status"),
                eligible=value.get("eligible_for_outer"),
                ablation=ablation,
            )
        )
    return rounds, verdicts


def controls(release):
    release = Path(release).resolve()
    meta = json.loads((release / "release.json").read_text())
    design = json.loads((Path(ROOT) / "tournament/top40-v16/design.json").read_text())
    gates = design["evaluation"]["thresholds"]
    return dict(
        release=meta.get("identity"),
        data=meta["binding"].get("data"),
        implementation=meta["binding"].get("implementation"),
        calendar=design["calendar"],
        thresholds=gates,
        evidence_policy=design["evidence_policy"].get("support_policy"),
        uncertainty=design["evidence_policy"].get("uncertainty"),
        cost_multipliers=design["evaluation"].get("cost_multipliers")
        or design["evidence_policy"].get("cost_multipliers"),
    )


def verdict_of(row):
    if row.get("error"):
        return "unreadable"
    return "passes" if row.get("numerical_status") == "passed" else "failed"


def render(release):
    rounds, verdicts = collect(release)
    terms = controls(release)
    lines = [
        "# V16 research round review",
        "",
        f"generated {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        "## What was tested",
        "",
        f"    release identity      {terms['release']}",
        f"    data generation      {terms['data']}",
        f"    implementation       {terms['implementation']}",
        f"    training             {terms['calendar']['training']['start']} -> {terms['calendar']['training']['end']}",
        f"    development          {terms['calendar']['development']['start']} -> {terms['calendar']['development']['end']}",
        "",
        "Each round: the team worked in its lane, then the host measured the files it left with the same",
        "engine for every team, at every declared cost multiplier. Feedback was written into the lane and",
        "carried into the next round.",
        "",
        "Book gates (a book must clear all of them before its signal can be judged):",
        "",
    ]
    for key, value in sorted(terms["thresholds"].items()):
        lines.append(f"    {key:38} {value}")
    lines += [
        "",
        "Signal test: pooled paired comparison against a matched control (the same universe, sizing and",
        "stops, with the signal removed, levered to the book's own risk), requiring the one-sided 5%",
        "interval to exclude zero, the pooled estimate to reach the materiality floor, and 5 of 8 folds",
        "positive.",
        "",
        "## Results",
        "",
        "    team     rnd  sharpe    dev      dd    under   folds  verdict",
    ]
    for row in rounds:
        if row.get("error"):
            lines.append(f"    {row['team']:8} {row['round']:>3}  unreadable measurement: {row['error']}")
            continue
        full, development, folds = row["full_path"], row["development"], row["folds"]

        def show(value, scale=1.0, digits=2):
            return "  n/a" if value is None else f"{value * scale:>{digits + 4}.{digits}f}"

        lines.append(
            f"    {row['team']:8} {row['round']:>3}  {show(full.get('net_sharpe'))} "
            f"{show(development.get('net_sharpe'))} {show(full.get('account_drawdown'), 100.0)} "
            f"{show(full.get('maximum_underwater_hours'), 1.0, 0)} "
            f"{folds.get('positive', 0)}/{folds.get('count', 0):<4} {verdict_of(row)}"
        )
    lines += ["", "## Why a round failed", ""]
    any_failure = False
    for row in rounds:
        if row.get("error") or row.get("numerical_status") == "passed":
            continue
        any_failure = True
        checks = row.get("failures") or ["no check named (see report.json)"]
        one = [c for c in checks if not c.startswith("cost-")]
        two = [c.split(": ", 1)[1] for c in checks if c.startswith("cost-2.0: ") or c.startswith("cost-1.0: ")]
        detail = ", ".join(one) or "passes at 1x cost"
        if two:
            detail += f"   (at 2x cost: {', '.join(sorted(set(two)))})"
        lines.append(f"    {row['team']} round {row['round']}: {detail}")
    if not any_failure:
        lines.append("    every measured round cleared the book gates")
    lines += ["", "## Signal test verdicts", ""]
    if verdicts:
        lines.append("    team     rnd  identity      numerical   mechanism   eligible  ablation effects")
        for row in verdicts:
            lines.append(
                f"    {str(row['team']):8} {str(row['round']):>3}  {row['identity']:12}  "
                f"{str(row['numerical']):11} {str(row['mechanism']):11} {str(row['eligible']):8} "
                f"{row['ablation'][:3]}"
            )
    else:
        lines.append("    none: no team spent its optional engine run on the signal test")
    # The organizer-side signal test on each team's best passing book: this is the verdict that
    # decides whether a good book is a strategy, and it is reproduced outside the participant path.
    deep = []
    deep_path = Path(release).resolve() / "deep-dive" / "candidates.json"
    if deep_path.is_file():
        try:
            deep = json.loads(deep_path.read_text())
        except Exception:
            deep = []
    lines += ["", "## Organizer signal test on each team's best passing book", ""]
    if deep:
        lines.append("    team     rnd  identity      book Sh   ctrl Sh   effect/day    interval                        folds  verdict")
        for row in deep:
            if row.get("error"):
                lines.append(f"    {str(row.get('team')):8} {str(row.get('round')):>3}  {row['error']}")
                continue
            low, high = row["interval"]
            lines.append(
                f"    {row['team']:8} {str(row['round']):>3}  {row['identity']:12} "
                f"{row['book_sharpe']:7.2f}  {row['control_sharpe']:7.2f}  {row['pooled_effect']:+.3e}  "
                f"[{low:+.3e}, {high:+.3e}]  {row['positive_fraction']:5.0%}  {row['verdict']}"
            )
        certified = [row for row in deep if row.get("verdict") == "certified"]
        lines += ["", f"    certified by this test: {len(certified)}"]
        for row in certified:
            lines.append(
                f"      {row['team']} round {row['round']}: +{row['pooled_effect']:.2e}/day over holding, "
                f"{row['positive_fraction']:.0%} of folds positive"
            )
    else:
        lines.append("    not run yet")


    # The roster width belongs to the design, not to a number left over from the ten-team edition.
    field_width = len(
        json.loads(
            (Path(__file__).resolve().parents[2] / "tournament/top40-v16/design.json").read_text()
        )["roster"]["assignments"]
    )
    passing = [row for row in rounds if not row.get("error") and row.get("numerical_status") == "passed"]
    teams_passing = sorted({row["team"] for row in passing})
    certified = [row for row in deep if row.get("verdict") == "certified"]
    lines += [
        "",
        "## Summary",
        "",
        f"    rounds measured            {len([row for row in rounds if not row.get('error')])}",
        f"    teams with a passing book  {len(teams_passing)} of {field_width}  "
        f"{', '.join(teams_passing) or 'none'}",
        f"    participant signal tests   {len(verdicts)}",
        f"    certified strategies       {len(certified)}  (organizer-side reproduction)",
        "",
    ]
    if not certified:
        lines += [
            "No strategy was certified. A passing book is not a strategy: it only means the account",
            "survived the gates. Certification needs the pooled signal test on that book.",
            "",
        ]
    return "\n".join(lines) + "\n"


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv[1:])
    text = render(args.release)
    destination = Path(args.out) if args.out else Path(args.release).resolve() / "FINAL-REVIEW.md"
    destination.write_text(text)
    print(text)
    print(f"written to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))