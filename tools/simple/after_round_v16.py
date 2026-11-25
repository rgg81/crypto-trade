"""Measure the lane a team leaves behind, and write the feedback it gets next round.

A round no longer has to end in a host call to produce a result. The team works in its lane; when
the turn ends this reads whatever is there — ``strategy.py`` and ``configuration.json`` — measures
it with the released engine, and writes ``feedback.json`` into the lane. The next round starts with
that file in ``previous-round/``, so the team always learns something even if it never ran
``t14 evaluate``.

    python tools/simple/after_round.py --release <release> --stage <stage> --team <team> --round N
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from measure_v16 import measure, summarise  # noqa: E402


def news(stage, *, templates=None):
    """The lane files a team left behind, or the reason there is nothing to measure.

    A team that never wrote a strategy still deserves a number, and the tournament still deserves a
    complete record. When the lane is empty the shipped template is measured instead - labelled as
    the template, never as the team's work - so the next round starts with a real baseline rather
    than an empty feedback slot.
    """
    lane = Path(stage) / "lane"
    source, configuration = lane / "strategy.py", lane / "configuration.json"
    fallback = False
    if not source.is_file() or not configuration.is_file():
        if templates is None:
            return None, (
                "the lane has no strategy.py" if not source.is_file() else "the lane has no configuration.json"
            )
        source, configuration, fallback = (
            Path(templates) / "strategy.py",
            Path(templates) / "configuration.json",
            True,
        )
        if not source.is_file() or not configuration.is_file():
            return None, "the lane is empty and the kit template is unavailable"
    return (
        dict(stage=stage, lane=lane, source=source, configuration=configuration, fallback=fallback),
        None,
    )


def repeated_book(stage, identity):
    """The identity of the previous round's book, when this round resubmitted it unchanged.

    The host scores a team on its best round, so a repeated book cannot improve a result: it can
    only spend the round. Saying so in the feedback is the difference between a team that thinks
    the round confirmed its book and a team that knows the round bought nothing.
    """
    previous = Path(stage) / "lane" / "previous-round" / "feedback.json"
    if not previous.is_file() or not identity:
        return None
    try:
        record = json.loads(previous.read_text())
    except Exception:
        return None
    if record.get("identity") != identity:
        return None
    try:
        return int(record.get("round"))
    except (TypeError, ValueError):
        return None


def write_feedback(stage, team, number, summary, *, period, measured_at, measured_your_files=True, name="feedback"):
    lane = Path(stage) / "lane"
    payload = {
        key: value for key, value in summary.items() if key != "period"
    }
    payload.update(
        schema="top40-v16-simple-feedback-v1",
        team=team,
        round=number,
        measured_at=measured_at,
        period=period,
        interpretation=(
            "Measured by the host from the files you left in the lane at the end of the round. "
            "This is the same engine and the same gates as every other measurement; nothing in "
            "this record is a self-reported number."
        ),
        measured_your_files=measured_your_files,
    )
    repeated = repeated_book(stage, payload.get("identity"))
    if repeated is not None:
        payload["repeated_round"] = repeated
    destination = lane / (name + ".json")
    destination.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    (lane / (name + ".md")).write_text(render(payload))
    return destination, payload


def render(payload):
    """A short, readable verdict, because a team reads a sentence before it reads JSON."""
    full = payload.get("full_path") or {}
    development = payload.get("development") or {}

    def number(value, scale=1.0, digits=2):
        return "n/a" if value is None else f"{value * scale:.{digits}f}"

    failures = payload.get("failures") or []
    lines = [
        f"# Round {payload['round']} measurement",
        "",
        f"identity      {str(payload.get('identity'))[:16]}",
        f"status        {payload.get('numerical_status')}",
        "",
        f"net Sharpe    {number(full.get('net_sharpe'))}   (development year "
        f"{number(development.get('net_sharpe'))}, needs 0.50)",
        f"net return    {number(full.get('net_return'), 100.0)}%",
        f"drawdown      {number(full.get('account_drawdown'), 100.0)}%   (limit 12%)",
        f"underwater    {number(full.get('maximum_underwater_hours'), 1.0, 0)} h   (limit 13,140)",
        "",
    ]
    if payload.get("repeated_round") is not None:
        lines += [
            "",
            "This round resubmitted the book already measured in round "
            + str(payload["repeated_round"])
            + " unchanged, so it scores what it scored then. The host keeps your best round, so a",
            "repeat cannot improve your result. Spend the next round on something you have not tried.",
        ]
    if failures:
        lines += [
            "Failed numerical checks: " + ", ".join(failures),
            *(
                ["", "The engine refused your book with: " + payload["invalid_reason"]]
                if payload.get("invalid_reason")
                else []
            ),
            "",
            "Do not spend your optional engine run on the signal test yet: this book fails its own",
            "gates, so the comparison cannot make it eligible. Fix these checks first, then test the",
            "signal on the version that passes.",
            "",
        ]
    elif payload.get("numerical_status") == "passed":
        lines += [
            "This book passes its own gates, and the signal test has NOT been run on it.",
            "",
            "Your remaining work is the comparison, not more Sharpe. Spend your optional engine run",
            "on exactly these two files next round:",
            "",
            "    t14 evaluate /work/lane/strategy.py --configuration /work/lane/configuration.json \\",
            "        --registration /work/lane/registration.json \\",
            "        --comparators /work/lane/comparators.json \\",
            "        --robustness /work/lane/robustness.json --question \"<your question>\"",
            "",
            "Nothing can be certified without it: the book's gates are not the tournament's verdict.",
            "",
        ]
    else:
        lines += [
            "Every numerical check on the book itself passed.",
            "",
            "This measurement does NOT include the signal comparison. It runs your main book only,",
            "so it cannot make you eligible and it does not test whether your signal beats the",
            "controls. A book can look excellent here and still fail the mechanism test, because",
            "good Sharpe in these perpetuals is largely beta. Treat this as the gate that stops",
            "you wasting a round, not as a verdict.",
            "",
        ]
    lines += [
        "This measures the files you left in the lane when the round ended. If you ran t14 evaluate",
        "earlier on different files, that verdict was about those other bytes, not these.",
        "",
        "The engine measured these files exactly as submitted. Change the model, not the wording,",
        "and keep an eye on the 1e-04 per day resolution: an effect smaller than that cannot",
        "produce an interval that excludes zero on this window.",
        "",
    ]
    return "\n".join(lines)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--team", required=True)
    parser.add_argument("--round", type=int, required=True)
    parser.add_argument("--out", default=None)
    parser.add_argument("--templates", default=None)
    parser.add_argument("--output-name", default="feedback")
    args = parser.parse_args(argv[1:])

    found, reason = news(args.stage, templates=Path(args.templates) if args.templates else None)
    if found is None:
        print(json.dumps(dict(team=args.team, round=args.round, measured=False, reason=reason)))
        return 0
    # The engine writes its replay under an organizer root; a jail stage is not one. Keeping the
    # output next to the release also means the measurement survives the stage being cleaned up.
    out = (
        Path(args.out)
        if args.out
        else Path(args.release).resolve() / "simple" / (args.team + "-r" + str(args.round))
    )
    # Reuse a report that already covers these exact bytes: an engine run costs 7-15 minutes of the
    # single CPU the edition runs on, and a retry must not pay for it twice.
    report_path = out / "report.json"
    newest_input = max(found["source"].stat().st_mtime, found["configuration"].stat().st_mtime)
    if report_path.is_file() and report_path.stat().st_mtime >= newest_input:
        report = json.loads(report_path.read_text())
        print(json.dumps(dict(team=args.team, round=args.round, reused=str(report_path))))
    else:
        # The engine refuses an output root that already exists ("numerical evaluation requires a
        # fresh output root; prior work is immutable"). An interrupted round leaves exactly that:
        # a directory with no report. Measure into a new attempt root, then move it into place --
        # never delete the old one before the new measurement exists.
        work = out
        if work.exists():
            work = out.with_name(out.name + "-attempt-" + time.strftime("%H%M%S"))
            while work.exists():
                work = out.with_name(out.name + "-attempt-" + time.strftime("%H%M%S"))
        if found.get("fallback"):
            # Measure the template's own bytes, but never write them into the team's lane.
            staging = work / "template-lane"
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "strategy.py").write_bytes(found["source"].read_bytes())
            (staging / "configuration.json").write_bytes(found["configuration"].read_bytes())
            found = dict(found, lane=staging)
            print(
                json.dumps(
                    dict(team=args.team, round=args.round, note="lane empty; measuring the shipped template")
                )
            )
        report = measure(args.release, found["lane"], work)
        if work != out:
            import shutil

            if out.exists():
                shutil.rmtree(out)
            work.rename(out)
    summary = summarise(dict(report, root=str(out)))
    measured_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    destination, payload = write_feedback(
        args.stage,
        args.team,
        args.round,
        summary,
        period=summary.get("period"),
        measured_at=measured_at,
        measured_your_files=not found.get("fallback", False),
        name=args.output_name,
    )
    print(
        json.dumps(
            dict(
                team=args.team,
                round=args.round,
                measured=True,
                status=summary["numerical_status"],
                identity=summary["identity"],
                sharpe=(summary["full_path"] or {}).get("net_sharpe"),
                development_sharpe=(summary["development"] or {}).get("net_sharpe"),
                failures=summary["failures"],
                feedback=str(destination),
            ),
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))