"""One report generator for the edition: every published table from the release alone.

Phase labels are derived from the calendar, never typed, so a catch-up column cannot print under a
holdout heading. Every performance row carries annualised volatility and mean gross beside Sharpe, and
a book counts as *measured* only above a declared activity floor — a near-cash book with an enormous
Sharpe on a near-zero return is flagged, not ranked. The tools import this module; a second
implementation of a table or a label would be a future bug.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

PHASE_ORDER = ("training", "development", "holdout", "catchup")


def invalid_reason(report_dir):
    """The engine's own words for a book it refused (the first invalid event's detail)."""

    path = Path(report_dir) / "cost-1.0" / "events.csv.gz"
    if not path.is_file():
        return None
    try:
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

    The verdict is the worst cost view; reading only 1x reported "failed" with no failing check when
    2x was the one that failed. The full-path row carries volatility and gross beside Sharpe so a
    meaningless near-cash number is visible.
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
            annualized_volatility_fraction=full.get("annualized_volatility_fraction"),
            mean_gross_exposure=full.get("mean_gross_exposure"),
            maximum_gross_exposure=full.get("maximum_gross_exposure"),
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
            "net_sharpe", "net_return", "annualized_volatility_fraction", "mean_gross_exposure",
            "maximum_gross_exposure", "maximum_daily_drawdown", "maximum_hourly_drawdown",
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


def measurement_semantics(full_path: dict, *, activity_floor: float, halted=False, ruined=False) -> dict:
    """Sharpe with the risk that produced it, and whether the book is meaningfully measured.

    A book counts as measured only above the declared activity floor and only if it was neither halted
    nor ruined. A near-cash book (tiny volatility and gross) can show an enormous Sharpe on a near-zero
    return; the volatility, mean gross and activity fraction make that visible instead of rankable.
    """

    activity = full_path.get("active_hour_fraction")
    measured = (
        not halted
        and not ruined
        and activity is not None
        and activity >= activity_floor
    )
    return dict(
        net_sharpe=full_path.get("net_sharpe"),
        annualized_volatility=full_path.get("annualized_volatility_fraction"),
        mean_gross=full_path.get("mean_gross_exposure"),
        maximum_gross=full_path.get("maximum_gross_exposure"),
        active_hour_fraction=activity,
        activity_floor=activity_floor,
        measured=bool(measured),
    )


def phase_labels(calendar: dict) -> list:
    """The edition's phases in order, with their windows, derived from the calendar — never typed."""

    labels = []
    for name in PHASE_ORDER:
        window = calendar.get(name)
        if isinstance(window, dict) and window.get("start") and window.get("end"):
            labels.append(dict(phase=name, start=window["start"], end=window["end"]))
    return labels


def round_rows(release, *, activity_floor: float) -> list:
    """One row per measured round, read from the release's own reports, with measurement semantics."""

    release = Path(release).resolve()
    rows = []
    for path in sorted((release / "simple").glob("team-*r*/report.json")):
        team, _, number = path.parent.name.rpartition("-r")
        try:
            summary = summarise(json.loads(path.read_text()))
        except Exception as error:
            rows.append(dict(team=team, round=int(number), error=str(error)[:160]))
            continue
        summary["team"] = team
        summary["round"] = int(number)
        summary["semantics"] = measurement_semantics(
            summary["full_path"], activity_floor=activity_floor,
            halted=summary.get("halted"), ruined=summary.get("ruined"),
        )
        rows.append(summary)
    return rows


def _show(value, scale=1.0, digits=2):
    return "  n/a" if value is None else f"{value * scale:>{digits + 4}.{digits}f}"


def render(release, design) -> str:
    """The single generator: terms, the phase table with risk beside Sharpe, failures, summary."""

    release = Path(release).resolve()
    meta = json.loads((release / "release.json").read_text())
    calendar = design["calendar"]
    activity_floor = design["evaluation"]["thresholds"]["minimum_active_hour_fraction"]
    rows = round_rows(release, activity_floor=activity_floor)
    lines = [
        "# Edition report",
        "",
        f"    release identity   {meta.get('identity')}",
        f"    data generation    {meta['binding'].get('data')}",
        "",
        "## Phases (from the calendar)",
        "",
    ]
    for label in phase_labels(calendar):
        lines.append(f"    {label['phase']:12} {label['start']} -> {label['end']}")
    lines += [
        "",
        "## Results (Sharpe with the risk that produced it)",
        "",
        "    team     rnd  sharpe    vol   gross  active  measured  dd    folds  verdict",
    ]
    for row in rows:
        if row.get("error"):
            lines.append(f"    {row['team']:8} {row['round']:>3}  unreadable: {row['error']}")
            continue
        full, folds, sem = row["full_path"], row["folds"], row["semantics"]
        verdict = "passes" if row.get("numerical_status") == "passed" else "failed"
        lines.append(
            f"    {row['team']:8} {row['round']:>3}  {_show(sem['net_sharpe'])} "
            f"{_show(sem['annualized_volatility'], 100.0)} {_show(sem['mean_gross'])} "
            f"{_show(sem['active_hour_fraction'], 100.0)} {str(sem['measured']):8} "
            f"{_show(full.get('account_drawdown'), 100.0)} "
            f"{folds.get('positive', 0)}/{folds.get('count', 0):<4} {verdict}"
        )
    lines += ["", "## Why a round failed", ""]
    any_failure = False
    for row in rows:
        if row.get("error") or row.get("numerical_status") == "passed":
            continue
        any_failure = True
        checks = row.get("failures") or ["no check named (see report.json)"]
        lines.append(f"    {row['team']} round {row['round']}: {', '.join(checks)}")
    if not any_failure:
        lines.append("    every measured round cleared the book gates")
    measured = [row for row in rows if not row.get("error") and row["semantics"]["measured"]]
    passing = [row for row in measured if row.get("numerical_status") == "passed"]
    lines += [
        "",
        "## Summary",
        "",
        f"    rounds measured        {len([row for row in rows if not row.get('error')])}",
        f"    above activity floor   {len(measured)}",
        f"    passing book gates     {len(passing)}",
        "",
    ]
    return "\n".join(lines) + "\n"