"""The V65 design: the approved numbers, one source for each, and a freeze that notices edits."""

from __future__ import annotations

import copy

import pandas as pd
import pytest

from crypto_trade.tournament.v65 import design as d
from crypto_trade.tournament.v65 import verdict


def test_the_calendar_is_the_approved_one():
    calendar = d.load()["calendar"]
    visible, holdout = d.interval(calendar["visible"]), d.interval(calendar["holdout"])
    assert all(stamp.weekday() == 0 for stamp in (*visible, *holdout))
    assert (visible[1] - visible[0]).days == 204 * 7
    assert (holdout[1] - holdout[0]).days == verdict.HOLDOUT_DAYS
    assert holdout[0] - visible[1] == pd.Timedelta(weeks=1)
    assert holdout[1] == pd.Timestamp("2026-12-21", tz="UTC")  # already over: nothing to wait for
    assert pd.Timestamp(calendar["catchup"]["earliest_start"]) - holdout[1] == pd.Timedelta(weeks=1)


def test_the_design_states_the_numbers_the_verdict_code_uses():
    design = d.load()
    assert design["screen"] == {
        "holdout_days": verdict.HOLDOUT_DAYS,
        "block_days": verdict.BLOCK_DAYS,
        "crash": verdict.CRASH,
        "rally": verdict.RALLY,
        "target_volatility": verdict.TARGET_VOLATILITY,
        "maximum_condition_loss": verdict.MAXIMUM_CONDITION_LOSS,
        "maximum_drawdown": verdict.MAXIMUM_DRAWDOWN,
    }
    assert design["final_book"] == {"books": verdict.FINAL_BOOKS}
    assert design["catchup"] == {
        "check_days": verdict.CHECK_DAYS,
        "fail_sharpe": verdict.FAIL_SHARPE,
        "confirm_days": verdict.CONFIRM_DAYS,
        "one_sided_95": verdict.ONE_SIDED_95,
    }
    assert design["engine"]["cost_multiplier"] == 2.0


def test_the_field_is_twelve_auto_teams_on_two_exams_of_the_correct_data():
    design = d.load()
    assert design["field"]["teams"] == 12 and design["field"]["model"] == "auto"
    assert set(design["data"]["visible"]) == {"exam_a", "exam_b"}
    assert not any(name.startswith("3766c1c6") for name in design["data"]["visible"].values())


def test_a_design_that_shows_sealed_days_to_teams_is_refused():
    design = copy.deepcopy(d.load())
    design["calendar"]["visible"]["end"] = "2025-02-03T00:00:00Z"
    with pytest.raises(ValueError, match="visible period"):
        d.check(design)


def test_the_freeze_covers_the_rules_and_notices_an_edit(tmp_path):
    assert d.changed_since_freeze() == []
    assert {"design.json", "verdict.py", "exam.py", "exam_b.py"} <= {
        name.rsplit("/", 1)[-1] for name in d.LAW
    }
    for name in d.LAW:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes((d.ROOT / name).read_bytes())
    (tmp_path / d.FROZEN).write_bytes((d.ROOT / d.FROZEN).read_bytes())
    assert d.changed_since_freeze(tmp_path) == []
    rules = next(name for name in d.LAW if name.endswith("verdict.py"))
    (tmp_path / rules).write_text((d.ROOT / rules).read_text().replace("0.075", "0.095"))
    assert d.changed_since_freeze(tmp_path) == [rules]
