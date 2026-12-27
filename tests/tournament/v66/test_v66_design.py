"""The calendar keeps the teams' data away from every test, and the law stays frozen."""

from __future__ import annotations

import copy

import pytest

from crypto_trade.tournament.v66 import design as d
from crypto_trade.tournament.v66.ideas import IDEAS


def test_twelve_teams_with_one_idea_each():
    field = d.load()["field"]
    assert len(field["ideas"]) == field["teams"] == 12
    assert set(field["ideas"].values()) == set(IDEAS)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"era": {"start": "2018-05-07", "end": "2020-07-06"}}, "hidden era"),
        ({"catchup": {"earliest_start": "2026-12-21"}}, "catchup"),
        ({"hidden": {"start": "2022-04-04", "end": "2026-12-28"}}, "hidden coins"),
    ],
)
def test_a_calendar_that_touches_a_test_is_refused(change, reason):
    value = copy.deepcopy(d.load())
    for name, period in change.items():
        value["calendar"][name] = {key: f"{day}T00:00:00Z" for key, day in period.items()}
    with pytest.raises(ValueError, match=reason):
        d.check(value)


@pytest.mark.skipif(not (d.HOME / "FROZEN.json").exists(), reason="not frozen yet")
def test_the_law_is_as_frozen():
    assert d.changed_since_freeze() == []
