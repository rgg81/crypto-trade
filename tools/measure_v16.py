"""Measure one lane candidate outside the ticket/budget machinery.

This is the whole host side of a simple round: give it a source and a configuration, get the same
engine verdict the tournament uses. No plan, no ticket, no clock, no reservation — the objects that
produced every operational failure of the last two days are simply not involved.

The engine is the released one, opened through ``_organizer`` so it validates exactly as the
organizer does. Nothing here is a reimplementation.

    python tools/simple/measure.py --release <release> --lane <dir> --out <dir>

The lane must contain ``strategy.py`` and ``configuration.json``. Output is a JSON summary on
stdout and the full report under ``<out>/report.json``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def measure(release_path, lane, out, *, phase="development", stresses=False):
    from crypto_trade.tournament.v16.__main__ import _organizer
    from crypto_trade.tournament.v16.qualification import evaluate_numerical

    lane, out = Path(lane), Path(out)
    source = lane / "strategy.py"
    configuration_path = lane / "configuration.json"
    for required in (source, configuration_path):
        if not required.is_file():
            raise SystemExit(f"lane is missing {required.name}")
    configuration = json.loads(configuration_path.read_text())
    service = _organizer(str(Path(release_path)))
    out.mkdir(parents=True, exist_ok=True)
    report = evaluate_numerical(
        str(source),
        service.store,
        design=service.design,
        worker=dataclasses.replace(service.worker, configuration=configuration),
        root=out,
        configuration=configuration,
        classification=service.classification,
        phase=phase,
        policy=service.policy,
        stress_runner=service.stress_runner if stresses else None,
        run_stresses=stresses,
    )
    return report


def invalid_reason(report_dir):
    """The engine's own words for a book it refused.

    "no trades" is not an explanation: the engine records the reason as an event, and without it a
    team is told only that activity failed. Team-06 round 2 asked for 24 positions against a limit
    of 20 and every one of its 157 decisions was refused for that alone.
    """
    path = Path(report_dir) / "cost-1.0" / "events.csv.gz"
    if not path.is_file():
        return None
    try:
        import pandas as pd

        frame = pd.read_csv(path)
    except Exception:
        return None
    if "kind" not in frame.columns:
        return None
    rows = frame[frame["kind"].astype(str).str.contains("invalid", case=False, na=False)]
    if rows.empty:
        return None
    detail = str(rows.iloc[0].get("detail") or "").strip()
    return detail[:240] or None


def summarise(report):
    """The numbers a team needs, per cost view, with every failed check named.

    The engine runs the book at more than one cost multiplier and the verdict is the worst of them.
    Reading only the 1x view reported "failed" with no failing check when the 2x view was the one
    that failed, which told a team nothing it could act on.
    """
    views = {}
    for name, block in (report.get("scenarios") or {}).items():
        full = block.get("full_path") or {}
        phases = block.get("phases") or {}
        development = phases.get("development") or {}
        gates = full.get("gates") or {}
        generalization = block.get("generalization") or {}
        folds = block.get("folds") or {}
        fold_rows = [
            dict(fold=key, net_return=(value or {}).get("net_return"), net_sharpe=(value or {}).get("net_sharpe"))
            for key, value in sorted(folds.items())
        ]
        positive = [row for row in fold_rows if (row.get("net_return") or 0) > 0]
        failures = [str(item) for item in (gates.get("failures") or [])]
        failures += [name_ for name_, ok in (generalization.get("checks") or {}).items() if not ok]
        views[name] = dict(
            net_sharpe=full.get("net_sharpe"),
            net_return=full.get("net_return"),
            maximum_daily_drawdown=full.get("maximum_daily_drawdown"),
            maximum_hourly_drawdown=full.get("maximum_hourly_drawdown"),
            account_drawdown=block.get("account_drawdown"),
            maximum_underwater_hours=full.get("maximum_underwater_hours"),
            annualized_one_way_turnover=full.get("annualized_one_way_turnover"),
            annualized_fill_cost_fraction=full.get("annualized_fill_cost_fraction"),
            active_hour_fraction=full.get("active_hour_fraction"),
            maximum_symbol_gross_share=full.get("maximum_symbol_gross_share"),
            worst_day_return=full.get("worst_day_return"),
            development=dict(
                net_sharpe=development.get("net_sharpe"),
                net_return=development.get("net_return"),
                maximum_daily_drawdown=development.get("maximum_daily_drawdown"),
            ),
            folds=dict(
                count=len(fold_rows),
                positive=len(positive),
                fraction=(len(positive) / len(fold_rows)) if fold_rows else None,
                rows=fold_rows,
            ),
            gates_status=gates.get("status"),
            generalization_status=generalization.get("status"),
            failures=sorted(set(failures)),
        )
    headline = views.get("cost-1.0") or (next(iter(views.values())) if views else {})
    failures = []
    for name, view in views.items():
        for failure in view["failures"]:
            failures.append(failure if name == "cost-1.0" else f"{name}: {failure}")
    reason = invalid_reason(Path(report.get("root") or ".")) if report.get("root") else None
    return dict(
        identity=report.get("identity"),
        invalid_reason=reason,
        numerical_status=report.get("numerical_status"),
        period=report.get("period"),
        full_path={key: headline.get(key) for key in (
            "net_sharpe", "net_return", "maximum_daily_drawdown", "maximum_hourly_drawdown",
            "account_drawdown", "maximum_underwater_hours", "annualized_one_way_turnover",
            "annualized_fill_cost_fraction", "active_hour_fraction", "maximum_symbol_gross_share",
            "worst_day_return",
        )},
        development=headline.get("development") or {},
        folds=headline.get("folds") or {},
        views=views,
        failures=failures,
        halted=(report.get("scenarios") or {}).get("cost-1.0", {}).get("account_halted"),
        ruined=(report.get("scenarios") or {}).get("cost-1.0", {}).get("account_ruined"),
    )


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True)
    parser.add_argument("--lane", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--phase", default="development", choices=("training", "development", "holdout", "catchup")
    )
    args = parser.parse_args(argv[1:])
    report = measure(args.release, args.lane, args.out, phase=args.phase)
    summary = summarise(report)
    print(json.dumps(summary, indent=2, sort_keys=True))
    # Exit status reports whether the MEASUREMENT completed, not whether the book passed. A book that
    # fails its gates is a successful measurement with a negative verdict, and the runner must not
    # retry it or record it as unmeasured.
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))