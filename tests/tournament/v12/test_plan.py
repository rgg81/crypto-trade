import dataclasses
import json

import pandas as pd
import pytest

from crypto_trade.tournament.v12.__main__ import main
from crypto_trade.tournament.v12.plan import Exposure, Interval, Plan
from crypto_trade.tournament.v12.policy import ResearchLimits
from crypto_trade.tournament.v12.providers import Roster, TeamModel


def test_calendar_is_historical_and_allocated_backwards():
    plan = Plan.default()
    assert plan.inner.bounds[1] == pd.Timestamp("2025-07-14T00:00:00Z")
    assert plan.holdout.bounds == (
        pd.Timestamp("2025-07-21T00:00:00Z"),
        pd.Timestamp("2026-07-20T00:00:00Z"),
    )
    assert plan.catchup.bounds[1] == pd.Timestamp("2026-10-26T00:00:00Z")
    assert all(b.bounds[1] - b.bounds[0] == pd.Timedelta(weeks=13) for b in plan.outer)
    assert Plan.from_dict(dataclasses.asdict(plan)) == plan
    assert plan.summary()["end_exclusive"]


def test_exposed_history_is_disclosed_without_claiming_independence():
    entry = Exposure(
        "binance-usdm",
        Interval("2025-01-01T00:00:00Z", "2026-10-31T00:00:00Z"),
        "prior organizer",
        "prior opened observations",
        "2026-11-01T00:00:00Z",
        "a" * 64,
    )
    plan = Plan.default(exposures=(entry,))
    assert plan.identity != Plan.default().identity
    assert not plan.summary()["cross_edition_independence"]
    assert len(plan.summary()["prior_exposure"]) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"outcome_horizon_days": 8},
        {"outcome_horizon_days": True},
        {"research_rounds": 1},
        {"data_sha256": "0" * 64},
        {"catchup": Interval("2026-07-20T00:00:00Z", "2026-10-19T00:00:00Z")},
    ],
)
def test_refuse_calendar_and_maturity_drift(change):
    with pytest.raises(ValueError):
        dataclasses.replace(Plan.default(), **change)


def test_existing_coverage_must_include_holdout_and_catchup():
    plan = Plan.default()
    files = {
        name: dict(min_time="2021-10-04T00:00:00Z", max_time="2026-10-26T00:00:00Z")
        for name in ("hours.npy", "membership.parquet", "funding.parquet")
    }
    manifest = dict(start="2021-10-04T00:00:00Z", end="2026-10-26T00:00:00Z", files=files)
    plan.require_coverage(manifest)
    with pytest.raises(ValueError, match="catch-up"):
        plan.require_coverage(manifest | {"end": "2026-06-29T00:00:00Z"})


def test_read_only_status_and_unassigned_roster(capsys, monkeypatch, tmp_path):
    (tmp_path / "plan.json").write_text(json.dumps(dataclasses.asdict(Plan.default())))
    (tmp_path / "roster.json").write_text(json.dumps(Roster.empty().as_dict()))
    monkeypatch.setattr("crypto_trade.tournament.v12.__main__.CONFIG", tmp_path)
    monkeypatch.setattr("crypto_trade.tournament.v12.__main__.require_runtime", lambda: None)
    assert main(["status"]) == 0
    value = json.loads(capsys.readouterr().out)
    assert not value["ready"] and not value["runtime_status_observed"]
    assert value["research_started"] is None and value["services_armed"] is None
    assert len(value["provider_slots"]) == 8 and not any(value["provider_slots"].values())
    assert value["minimum_paper_weeks"] == 13 and value["paper_selection"] == "user_decides"


def test_model_assignments_are_explicit_and_never_silently_switch():
    roster = Roster.empty()
    with pytest.raises(ValueError, match="eight"):
        roster.require_complete()
    sol = TeamModel("openai", "gpt-6.1-sol", "max", "codex")
    with pytest.raises(ValueError, match="max"):
        dataclasses.replace(sol, reasoning_effort="high")
    pins = dict.fromkeys(roster.assignments, sol)
    pins["team-08"] = TeamModel(
        "deepseek", "deepseek-flash", "max", "deepseek", "DeepSeek-V4.1-Flash-1017"
    )
    full = Roster(pins)
    assert full.team_policy("team-01", ResearchLimits()).agents.model == "gpt-6.1-sol"
    assert full.require_transport("team-08").model == "deepseek-flash"
    with pytest.raises(ValueError, match="advertised revision"):
        dataclasses.replace(pins["team-08"], advertised_revision=None)
