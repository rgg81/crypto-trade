"""Standing thesis eligibility survives research rounds and binds the native ranking state."""

from __future__ import annotations

import copy
import dataclasses
import json

import pytest
from tests.tournament.test_v8_rank import THESIS, synthetic

from crypto_trade.tournament.v8 import evaluate, journal, rank, registry
from crypto_trade.tournament.v8.policy import POLICY


def book(flagged=("team-01",)):
    theses = {}
    for team, family in (("team-01", "F01"), ("team-02", "F02")):
        theses[team] = copy.deepcopy(THESIS)
        theses[team]["primary_family"] = family
    base = registry.Registry.of(theses)
    entries = dict(base.entries)
    for team in flagged:
        other = "team-02" if team == "team-01" else "team-01"
        loops = POLICY.budget.max_rethesis_loops
        entries[team] = dataclasses.replace(
            entries[team],
            status="unresolved_collision",
            loops=loops,
            unresolved=registry.Unresolved(
                entries[team].thesis["primary_family"], "deterministic", (other,), loops
            ),
        )
    return registry.Registry(entries)


def freeze(path, round_id, *, flagged=("team-01",)):
    payload = {**book(flagged).payload(), "round_id": round_id, "step": 3, "held": []}
    return journal.append(path, "registry_frozen", payload)


def new_journal(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    return path


def test_no_frozen_registry_preserves_the_empty_fixture_case(tmp_path):
    path = new_journal(tmp_path)
    assert rank.unresolved_theses(path, "r2") == ()


@pytest.mark.parametrize("registration_round", ["r1-thesis", "r2", "z-registration"])
def test_research_uses_standing_flags_and_strips_runner_metadata(tmp_path, registration_round):
    path = new_journal(tmp_path)
    freeze(path, registration_round)
    journal.append(path, "round_opened", {"round_id": "r2", "kind": "research"})
    journal.append(path, "round_closed", {"round_id": "r2"})
    assert rank.unresolved_theses(path, "r2") == ("team-01",)


def test_latest_frozen_registry_replaces_prior_flags_in_journal_order(tmp_path):
    path = new_journal(tmp_path)
    freeze(path, "z-registration")
    freeze(path, "a-registration", flagged=("team-02",))
    assert rank.unresolved_theses(path, "r2") == ("team-02",)
    freeze(path, "next-registration", flagged=())
    assert rank.unresolved_theses(path, "r2") == ()


@pytest.mark.parametrize("malformation", ["digest", "unexpected_key"])
def test_malformed_latest_registry_is_refused_without_falling_back(tmp_path, malformation):
    path = new_journal(tmp_path)
    freeze(path, "r1-thesis")
    bad = {**book(()).payload(), "round_id": "r2-thesis", "step": 4, "held": []}
    if malformation == "digest":
        bad["theses"]["team-01"]["thesis_sha256"] = "0" * 64
    else:
        bad["unrecognised_metadata"] = True
    journal.append(path, "registry_frozen", bad)
    with pytest.raises(rank.RankError, match="standing frozen registry does not rebuild"):
        rank.unresolved_theses(path, "r2")


def test_flags_exclude_finalists_without_demoting_or_reordering_scores(tmp_path):
    path = new_journal(tmp_path)
    freeze(path, "r1-thesis")
    results = {
        "team-01": synthetic("team-01", sharpe=2.0),
        "team-02": synthetic("team-02", sharpe=1.0),
    }
    blocked = rank.unresolved_theses(path, "r2")
    ranked, finalists = rank.is_ranking(results, lambda a, b: False, ineligible=blocked)
    assert [(item.team, item.tier) for item in ranked] == [("team-01", "A"), ("team-02", "A")]
    assert [item.team for item in finalists] == ["team-02"]
    payload = rank.ranking_payload("r2", ranked, finalists, final=True, journal=path)
    assert payload["unresolved_theses"] == ["team-01"]
    assert payload["finalists"] == ["team-02"]
    with pytest.raises(rank.RankError, match="unresolved thesis collision"):
        rank.ranking_payload("r2", ranked, ranked, final=True, journal=path)
    provisional = rank.ranking_payload("r2", ranked, ranked, final=False, journal=path)
    assert provisional["unresolved_theses"] == ["team-01"]


def test_changed_standing_registry_invalidates_native_ranking_until_reranked(tmp_path):
    path = new_journal(tmp_path)
    freeze(path, "r1-thesis")
    current = evaluate.CurrentRound("r2", True, {}, {}, {}, None, None)
    payload = rank.ranking_payload("r2", [], [], final=True, current=current, journal=path)
    rank.record_ranking(path, payload)
    assert payload["state"]["unresolved_theses"] == ["team-01"]
    assert rank.check_ranked(path, current)["state_digest"] == payload["state_digest"]

    freeze(path, "r2-thesis", flagged=("team-02",))
    with pytest.raises(rank.RankError, match="ranking state changed"):
        rank.check_ranked(path, current)
    refreshed = rank.ranking_payload("r2", [], [], final=True, current=current, journal=path)
    assert refreshed["state_digest"] != payload["state_digest"]
    assert refreshed["state"]["unresolved_theses"] == ["team-02"]
    rank.record_ranking(path, refreshed)
    assert rank.check_ranked(path, current)["state_digest"] == refreshed["state_digest"]
    assert json.loads(json.dumps(refreshed))["unresolved_theses"] == ["team-02"]
