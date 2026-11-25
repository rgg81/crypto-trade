"""A4: one report generator, calendar-derived phase labels, and measurement semantics.

A near-cash book (enormous Sharpe on tiny volatility/gross) must be flagged below the activity floor,
not ranked. Phase labels come from the calendar, never typed. The renderer is the single code path the
tools import.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from crypto_trade.tournament.v16 import reporting


def _full_path(sharpe, vol, gross, active):
    return dict(
        net_sharpe=sharpe,
        net_return=0.002,
        annualized_volatility_fraction=vol,
        mean_gross_exposure=gross,
        maximum_gross_exposure=gross,
        active_hour_fraction=active,
        maximum_underwater_hours=10,
        account_drawdown=0.01,
        gates=dict(status="passed", failures=[]),
    )


def _report(sharpe, vol, gross, active, status="passed"):
    full = _full_path(sharpe, vol, gross, active)
    return dict(
        identity="a" * 64,
        numerical_status=status,
        period=dict(start="2000-01-03", end="2000-04-24"),
        scenarios={
            "cost-1.0": dict(
                full_path=full,
                account_drawdown=0.01,
                phases=dict(development=dict(net_sharpe=sharpe, net_return=0.001)),
                generalization=dict(status="passed", checks=dict()),
                folds=dict(),
                account_halted=False,
                account_ruined=False,
            )
        },
    )


def test_semantics_flags_near_cash():
    floor = 0.01
    normal = reporting.measurement_semantics(_full_path(1.2, 0.10, 0.5, 0.6), activity_floor=floor)
    assert normal["measured"] is True
    assert normal["annualized_volatility"] == 0.10
    assert normal["mean_gross"] == 0.5
    # team-06 shape: 2.68 Sharpe on 0.21% vol and a near-zero gross
    near_cash = reporting.measurement_semantics(_full_path(2.68, 0.0021, 0.001, 0.001), activity_floor=floor)
    assert near_cash["measured"] is False
    assert near_cash["net_sharpe"] == 2.68  # the number is still shown, with the risk that produced it


def test_semantics_halted_or_ruined_is_not_measured():
    full = _full_path(1.2, 0.10, 0.5, 0.6)
    assert reporting.measurement_semantics(full, activity_floor=0.01, halted=True)["measured"] is False
    assert reporting.measurement_semantics(full, activity_floor=0.01, ruined=True)["measured"] is False


def test_phase_labels_derive_from_calendar():
    calendar = dict(
        training=dict(start="2000-01-03", end="2000-02-21"),
        development=dict(start="2000-02-28", end="2000-03-13"),
        holdout=dict(start="2000-03-20", end="2000-04-03"),
        catchup=dict(start="2000-04-10", end="2000-04-24"),
    )
    labels = reporting.phase_labels(calendar)
    assert [label["phase"] for label in labels] == ["training", "development", "holdout", "catchup"]
    assert labels[2]["start"] == "2000-03-20"
    # a calendar without a holdout omits it rather than inventing a label
    partial = {k: v for k, v in calendar.items() if k != "holdout"}
    assert "holdout" not in [label["phase"] for label in reporting.phase_labels(partial)]


def _release(tmp_path, design):
    release = tmp_path / "release"
    (release / "simple" / "team-01-r1").mkdir(parents=True)
    (release / "simple" / "team-02-r1").mkdir(parents=True)
    (release / "release.json").write_text(
        json.dumps(dict(identity="x" * 64, binding=dict(data="y" * 64), design=design))
    )
    (release / "simple" / "team-01-r1" / "report.json").write_text(json.dumps(_report(1.2, 0.10, 0.5, 0.6)))
    (release / "simple" / "team-02-r1" / "report.json").write_text(json.dumps(_report(2.68, 0.0021, 0.001, 0.001)))
    return release


def test_render_single_generator(tmp_path):
    design = dict(
        calendar=dict(
            training=dict(start="2000-01-03", end="2000-02-21"),
            development=dict(start="2000-02-28", end="2000-03-13"),
            holdout=dict(start="2000-03-20", end="2000-04-03"),
            catchup=dict(start="2000-04-10", end="2000-04-24"),
        ),
        evaluation=dict(thresholds=dict(minimum_active_hour_fraction=0.01)),
    )
    release = _release(tmp_path, design)
    text = reporting.render(release, design)
    # phase labels come from the calendar
    assert "holdout" in text and "2000-03-20" in text
    # both rows carry volatility and gross beside Sharpe
    assert "team-01" in text and "team-02" in text
    assert "vol" in text and "gross" in text and "measured" in text
    rows = reporting.round_rows(release, activity_floor=0.01)
    by_team = {row["team"]: row for row in rows}
    assert by_team["team-01"]["semantics"]["measured"] is True
    assert by_team["team-02"]["semantics"]["measured"] is False  # near-cash, flagged not ranked
    assert "above activity floor   1" in text


def test_summarise_surfaces_volatility_and_gross():
    summary = reporting.summarise(_report(1.2, 0.10, 0.5, 0.6))
    assert summary["full_path"]["annualized_volatility_fraction"] == 0.10
    assert summary["full_path"]["mean_gross_exposure"] == 0.5