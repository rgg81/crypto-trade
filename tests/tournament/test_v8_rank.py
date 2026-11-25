"""Task 31: the R10 ranking, the finalist walk, the references beside it, and uniqueness.

The rule's logic is pinned on synthetic results (exact numbers, planted near-duplicates); the
real path -- uniqueness on published books and daily returns, the references on the IS mount, the
walk over real scores, the diverge directive into a lane -- runs on real official runs of fixture
candidates (bwrap worker, integrity ``quick`` to keep the module cheap).
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import evaluate, journal, kit, rank, similarity, uniqueness
from crypto_trade.tournament.v8.integrity import IntegrityReport
from crypto_trade.tournament.v8.invariance import CheckReport
from crypto_trade.tournament.v8.official import OfficialResult, official_evaluate
from crypto_trade.tournament.v8.policy import POLICY, Taxonomy
from crypto_trade.tournament.v8.rank import RankError, is_ranking, round_scores
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.uniqueness import (
    UniquenessError,
    diverge_directives,
    diverge_prompt_block,
    diverge_text,
    issue_directives,
    near_dup_lookup,
    near_duplicates,
    pairs,
)
from crypto_trade.tournament.v8.windows import Stage, stage_bounds
from crypto_trade.tournament.v8.workspace import TeamStage

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
IS_START, IS_END = stage_bounds(Stage.IS)
ROUND = "r1"
PASSED = IntegrityReport(True, (), (), (), 0.1, "integrity full: passed")
FAILED = IntegrityReport(
    False,
    (),
    (),
    (
        CheckReport("determinism_is", False, 157, "differ"),
        CheckReport("pseudonymise", True, 26, ""),
    ),
    0.1,
    "integrity full: FAILED",
)
RANK_VOLSTOP = (FIXTURES / "rank_volstop.py").read_text(encoding="utf-8")
SOURCES = {
    "team-01": RANK_VOLSTOP,
    "team-02": RANK_VOLSTOP.replace("STOP_K = 2.5\n", "STOP_K = 2.6\n"),  # same weights
    "team-03": (FIXTURES / "honest_rank.py").read_text(encoding="utf-8"),
    "team-04": (FIXTURES / "null_book.py").read_text(encoding="utf-8"),  # cash every week
    "team-06": RANK_VOLSTOP + "\n# the same books from other bytes\n",
}
THESIS = {
    "primary_family": "F01",
    "secondary_families": ["F08"],
    "direction": "long-short",
    "mechanism": "Retail flow chases recent winners for weeks; the cross-section persists.",
    "signals": [{"inputs": ["close"], "horizon": "28d", "transform": "xs_rank"}],
    "data_used": ["bars"],
    "selection_rule": "long the top and short the bottom of the rank",
    "stop_logic": "stops at a multiple of the daily volatility",
    "regime_expectations": {"bull": "works", "bear": "works", "chop": "flat", "stress": "loses"},
    "falsifier": "a 1x Sharpe at or below zero in four of the six IS folds",
}
FAMILIES = {
    "team-01": "F02",
    "team-02": "F03",
    "team-03": "F06",
    "team-04": "F09",
    "team-06": "F10",
}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def synthetic(
    team: str,
    *,
    tier: str = "A",
    sharpe: float = 1.0,
    worst: float = 0.1,
    dd: float = 0.2,
    integrity: IntegrityReport = PASSED,
    reason: str = "",
) -> OfficialResult:
    score = Score(team, sha(team), tier, sharpe, worst, dd, 5, sharpe + 0.1, 0.2, None, reason)  # type: ignore[arg-type]
    return OfficialResult(Stage.IS, sha(team), sha(team + "s"), {}, {}, score, integrity, {})


def thesis_of(team: str) -> dict:
    found = copy.deepcopy(THESIS)
    found["primary_family"] = FAMILIES[team]
    return found


# --------------------------------------------------------------------------------------------------
# the rule, on synthetic results


def test_is_ranking_with_a_planted_near_duplicate() -> None:
    results = {
        "team-01": synthetic("team-01", sharpe=2.0),
        "team-02": synthetic("team-02", sharpe=1.5),
        "team-03": synthetic("team-03", sharpe=1.0),
        "team-04": synthetic("team-04", sharpe=0.5, tier="B", reason="2 of 6 folds"),
    }
    planted = {frozenset(("team-02", "team-01"))}
    ranked, finalists = is_ranking(results, lambda a, b: frozenset((a, b)) in planted)
    assert [item.team for item in ranked] == ["team-01", "team-02", "team-03", "team-04"]
    # team-02 near-duplicates finalist team-01: skipped; the quorum is however many are left
    assert [item.team for item in finalists] == ["team-01", "team-03", "team-04"]
    ranked, finalists = is_ranking(results, lambda a, b: False)
    assert len(finalists) == 4 < POLICY.scoring.finalists


def test_a_near_duplicate_of_a_skipped_team_stays_eligible() -> None:
    results = {f"team-0{i}": synthetic(f"team-0{i}", sharpe=3.0 - i * 0.5) for i in range(1, 4)}
    planted = {frozenset(("team-01", "team-02")), frozenset(("team-02", "team-03"))}
    _, finalists = is_ranking(results, lambda a, b: frozenset((a, b)) in planted)
    assert [item.team for item in finalists] == ["team-01", "team-03"]


def test_the_finalist_count_is_the_policys() -> None:
    results = {f"team-{i:02d}": synthetic(f"team-{i:02d}", sharpe=10.0 - i) for i in range(1, 10)}
    _, finalists = is_ranking(results, lambda a, b: False)
    assert len(finalists) == POLICY.scoring.finalists
    small = dataclasses.replace(POLICY, scoring=dataclasses.replace(POLICY.scoring, finalists=2))
    _, finalists = is_ranking(results, lambda a, b: False, small)
    assert [item.team for item in finalists] == ["team-01", "team-02"]


def test_tier_c_is_skipped_and_its_reason_names_what_failed() -> None:
    results = {
        "team-01": synthetic(
            "team-01",
            tier="C",
            sharpe=5.0,
            integrity=FAILED,
            reason="strategy-linked integrity failure",
        ),
        "team-02": synthetic("team-02", sharpe=1.0),
    }
    ranked, finalists = is_ranking(results, lambda a, b: False)
    assert [item.team for item in ranked] == ["team-02", "team-01"]  # every A above every C
    assert [item.team for item in finalists] == ["team-02"]
    assert ranked[1].reason == "strategy-linked integrity failure: determinism_is"
    ruined = {"team-03": synthetic("team-03", tier="C", reason="ruin")}
    assert round_scores(ruined)["team-03"].reason == "ruin"


def test_a_confirmed_demotion_is_tier_c_with_the_reason_shown() -> None:
    results = {"team-01": synthetic("team-01", sharpe=3.0), "team-02": synthetic("team-02")}
    ranked, finalists = is_ranking(
        results, lambda a, b: False, demotions={"team-01": "a counter threshold at line 12"}
    )
    assert [item.team for item in finalists] == ["team-02"]
    demoted = ranked[-1]
    assert demoted.team == "team-01" and demoted.tier == "C"
    assert demoted.reason == (
        "strategy-linked integrity failure (confirmed critic finding): a counter threshold at "
        "line 12"
    )
    assert results["team-01"].score.tier == "A"  # the official record is never rewritten


def test_the_ranking_refuses_what_it_cannot_rank() -> None:
    with pytest.raises(RankError, match="nothing to rank"):
        is_ranking({}, lambda a, b: False)
    with pytest.raises(RankError, match="scored for team-02"):
        round_scores({"team-01": synthetic("team-02")})
    with pytest.raises(RankError, match="have no result"):
        round_scores({"team-01": synthetic("team-01")}, demotions={"team-09": "x"})
    with pytest.raises(RankError, match="needs its reason"):
        round_scores({"team-01": synthetic("team-01")}, demotions={"team-01": "  "})
    unscored = dataclasses.replace(synthetic("team-01"), score=None)
    with pytest.raises(RankError, match="not a scored official IS result"):
        round_scores({"team-01": unscored})


def test_the_ranking_is_journaled_whole(tmp_path) -> None:
    results = {"team-01": synthetic("team-01", sharpe=2.0), "team-02": synthetic("team-02")}
    ranked, finalists = is_ranking(results, lambda a, b: False)
    references = [{"name": "ref-long-top10", "kind": "reference", "sharpe_1x": 0.2}]
    payload = rank.ranking_payload(
        ROUND, ranked, finalists, final=True, references=references, pairs=[{"a": "x"}]
    )
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    rank.record_ranking(path, payload)
    record = journal.read(path)[0]
    assert record.event_type == rank.IS_RANKED
    body = record.payload
    assert [item["team"] for item in body["ranked"]] == ["team-01", "team-02"]
    assert body["finalists"] == ["team-01", "team-02"] and body["quorum"] == 2
    assert body["finalist_target"] == POLICY.scoring.finalists
    assert body["references"] == references and body["final"] is True
    assert Score(**body["ranked"][0]) == ranked[0]  # the decision packet rebuilds the scores


# --------------------------------------------------------------------------------------------------
# the real path: official runs, the references, uniqueness, the walk, the directive


@pytest.fixture(scope="module")
def real(tmp_path_factory) -> dict:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    gen = make_fixture_store(tmp_path_factory.mktemp("rank-gen"), weeks=222, start="2020-01-06")
    mount = make_fixture_mount(gen, IS_END)
    results = {}
    for team, source in SOURCES.items():
        directory = tmp_path_factory.mktemp(f"cand-{team}")
        (directory / kit.STRATEGY).write_text(source, encoding="utf-8")
        results[team] = official_evaluate(
            directory,
            stage=Stage.IS,
            store_root=mount,
            out_dir=tmp_path_factory.mktemp(f"out-{team}") / "run",
            freeze_record=None,
            team=team,
            trial_count=2,
            integrity_mode="quick",
        )
    references = rank.reference_rows(mount)
    return {"mount": mount, "results": results, "references": references}


def reference(real: dict):
    return real["references"].daily[POLICY.similarity.residual_reference]


def test_the_references_stand_beside_the_ranking(real) -> None:
    rows = real["references"].rows
    assert [row["name"] for row in rows] == ["ref-long-top10", "ref-long-top20", rank.BTC_BENCHMARK]
    assert [row["kind"] for row in rows] == ["reference", "reference", "benchmark"]
    assert rows[-1]["tier"] is None  # BTC buy and hold is a benchmark, never tiered
    assert all(row["tier"] in ("A", "B", "C") for row in rows[:2])
    assert POLICY.similarity.residual_reference in real["references"].daily
    ranked, _ = is_ranking(real["results"], lambda a, b: False)
    assert not {row["name"] for row in rows} & {item.team for item in ranked}
    days = reference(real).index
    assert days.min() == IS_START and days.max() < IS_END


def test_uniqueness_flags_the_planted_near_duplicate_on_real_runs(real) -> None:
    found = {(p.a, p.b): p for p in pairs(real["results"], reference(real))}
    planted = found[("team-01", "team-02")]
    assert planted.cosine == 1.0 and planted.exact is None  # same weights, other stops
    fold = POLICY.scoring.fold_cost_multiplier  # rho on the returns at the reference's costs
    expected = similarity.residual_correlation(
        evaluate.daily_returns(real["results"]["team-01"], fold),
        evaluate.daily_returns(real["results"]["team-02"], fold),
        reference(real),
    )
    assert planted.rho == expected
    assert planted.near_duplicate and planted.rho is not None and planted.rho > 0.85
    same_books = found[("team-01", "team-06")]
    assert same_books.exact == "stream" and same_books.near_duplicate
    flagged = near_duplicates(real["results"], reference(real))
    assert ("team-01", "team-02", 1.0, planted.rho) in flagged
    assert all(row[:2] in found and found[row[:2]].near_duplicate for row in flagged)


def test_an_identical_source_is_an_exact_duplicate(real) -> None:
    twins = {"team-01": real["results"]["team-01"], "team-05": real["results"]["team-01"]}
    (only,) = pairs(twins, reference(real))
    assert only.exact == "source" and only.near_duplicate


def test_an_exact_duplicate_is_flagged_even_without_a_cosine(real) -> None:
    cash = real["results"]["team-04"]  # cash every week: no valid Monday to compare
    (only,) = pairs({"team-04": cash, "team-07": cash}, reference(real))
    assert only.cosine is None and only.exact == "source"
    assert only.near_duplicate  # the same source is a duplicate whatever the rule's numbers


def test_a_cash_stream_has_no_cosine_and_an_explained_undefined_rho(real) -> None:
    found = {(p.a, p.b): p for p in pairs(real["results"], reference(real))}
    for (a, b), pair in found.items():
        if "team-04" in (a, b):
            assert pair.cosine is None and pair.rho is None
            assert pair.rho_undefined == uniqueness.UNDEFINED_RHO
            assert not pair.near_duplicate


def test_misaligned_day_labels_are_refused_never_silently_undefined(real) -> None:
    days = reference(real)
    with pytest.raises(UniquenessError, match="day label"):
        pairs(real["results"], days.iloc[1:])
    shifted = days.copy()
    shifted.index = shifted.index + pd.Timedelta(hours=1)
    with pytest.raises(UniquenessError, match="day label"):
        pairs(real["results"], shifted)
    with pytest.raises(UniquenessError, match="pd.Series"):
        pairs(real["results"], list(days))


def test_the_walk_skips_near_duplicates_of_chosen_finalists_on_real_runs(real) -> None:
    found = pairs(real["results"], reference(real))
    ranked, finalists = is_ranking(real["results"], near_dup_lookup(found))
    chosen = [item.team for item in finalists]
    assert "team-04" not in chosen  # a cash stream fails integrity: tier C
    assert next(item for item in ranked if item.team == "team-04").tier == "C"
    assert len({"team-01", "team-02", "team-06"} & set(chosen)) == 1
    lookup = near_dup_lookup(found)
    assert lookup("team-02", "team-01") and lookup("team-01", "team-02")
    assert not lookup("team-01", "team-04")


def test_the_diverge_directive_names_family_labels_only(real, tmp_path) -> None:
    found = pairs(real["results"], reference(real))
    ranked, _ = is_ranking(real["results"], near_dup_lookup(found))
    theses = {team: thesis_of(team) for team in real["results"]}
    directives = diverge_directives(ranked, found, theses)
    position = {item.team: n for n, item in enumerate(ranked)}
    partners: dict[str, set[str]] = {}
    for pair in found:
        if pair.near_duplicate:
            lower, higher = sorted((pair.a, pair.b), key=position.get, reverse=True)
            partners.setdefault(lower, set()).add(higher)
    assert {"team-01", "team-02", "team-06"} - set(partners) == {
        min(("team-01", "team-02", "team-06"), key=position.get)
    }  # of the planted group, all but the highest-ranked are told to diverge
    assert set(directives) == set(partners)  # the lower-ranked team of each pair, only
    labels = dict(POLICY.taxonomy.families)
    for team, text in directives.items():
        assert diverge_prompt_block(text) == text
        assert not any(name in text for name in POLICY.teams)
        tail = text.rsplit("resembled: ", 1)[1].removesuffix(".")
        by_label = {label: family for family, label in labels.items()}
        named = {by_label[label] for label in tail.split("; ")}
        assert named == {FAMILIES[partner] for partner in partners[team]}
    stages = {}
    for team in directives:
        token = sha(team)[:32]
        (tmp_path / token / "lane" / kit.FEEDBACK).mkdir(parents=True)
        stages[team] = TeamStage(team=team, token=token, root=tmp_path / token, mount_id="e" * 64)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    with pytest.raises(UniquenessError, match="final round"):
        issue_directives(ROUND, directives, stages, journal=path, final=True, for_round="r2")
    for bad in (ROUND, "Team 2", ""):
        with pytest.raises(UniquenessError, match="for_round"):
            issue_directives(ROUND, directives, stages, journal=path, final=False, for_round=bad)
    assert journal.read(path) == []
    status = issue_directives(ROUND, directives, stages, journal=path, final=False, for_round="r2")
    assert set(status.values()) == {"issued"}
    for team, stage in stages.items():
        body = json.loads(
            (stage.lane / kit.FEEDBACK / uniqueness.DIRECTIVE_FILE.format(round=ROUND)).read_text()
        )
        assert body == {
            "schema": uniqueness.DIRECTIVE_SCHEMA,
            "kind": "diverge",
            "round": ROUND,
            "for_round": "r2",
            "text": directives[team],
            "withdrawn": False,
        }
    issued = [r.payload for r in journal.read(path)]
    assert [p["team"] for p in issued] == sorted(directives)
    assert all(p["kind"] == "diverge" and p["for_round"] == "r2" for p in issued)
    # run again (a crash after the journal, say): nothing is journaled twice
    status = issue_directives(ROUND, directives, stages, journal=path, final=False, for_round="r2")
    assert set(status.values()) == {"already"} and len(journal.read(path)) == len(issued)
    with pytest.raises(UniquenessError, match="no thesis in force"):
        diverge_directives(ranked, found, {})


def test_a_lane_that_cannot_take_its_directive_is_an_incident(tmp_path) -> None:
    directives = {"team-02": diverge_text(["F02"]), "team-03": diverge_text(["F03"])}
    stages = {}
    for team in directives:
        token = sha(team)[:32]
        (tmp_path / token / "lane").mkdir(parents=True)
        stages[team] = TeamStage(team=team, token=token, root=tmp_path / token, mount_id="e" * 64)
    outside = tmp_path / "outside"
    outside.mkdir()
    (stages["team-02"].lane / kit.FEEDBACK).symlink_to(outside)  # a link the team planted
    (stages["team-03"].lane / kit.FEEDBACK).mkdir()
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    status = issue_directives(ROUND, directives, stages, journal=path, final=False, for_round="r2")
    assert status == {"team-02": "lane_artifact", "team-03": "issued"}
    assert not any(outside.iterdir())
    kinds = [(r.event_type, r.payload["team"]) for r in journal.read(path)]
    assert kinds == [
        ("directive_issued", "team-02"),  # journaled first: the runner's prompt still carries it
        ("directive_issued", "team-03"),
        (journal.INCIDENT, "team-02"),  # every directive is journaled before any file is written
    ]
    with pytest.raises(UniquenessError, match="no stage"):
        issue_directives(
            ROUND, {"team-09": diverge_text(["F01"])}, stages, journal=path, final=False,
            for_round="r2",
        )  # fmt: skip


def test_a_directive_the_ranking_no_longer_warrants_is_withdrawn(tmp_path) -> None:
    """Ruling R-DIVERGE-WITHDRAW: the directives in force are always the latest ranking's."""

    stages = {}
    for team in ("team-01", "team-02"):
        token = sha(team)[:32]
        (tmp_path / token / "lane" / kit.FEEDBACK).mkdir(parents=True)
        stages[team] = TeamStage(team=team, token=token, root=tmp_path / token, mount_id="e" * 64)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    first = {"team-01": diverge_text(["F03"])}
    second = {"team-02": diverge_text(["F02"])}

    def issue(directives: dict) -> dict:
        return issue_directives(
            ROUND, directives, stages, journal=path, final=False, for_round="r2"
        )

    def in_force() -> dict:
        found = uniqueness.directives_in_force(path, ROUND, for_round="r2")
        return {payload["team"]: payload["text"] for payload, _ in found}

    assert issue(first) == {"team-01": "issued"} and in_force() == first
    original = journal.read(path)[-1]
    assert issue(second) == {"team-01": "withdrawn", "team-02": "issued"}
    assert in_force() == second
    withdrawal = [r for r in journal.read(path) if "withdraws" in r.payload][0].payload
    assert withdrawal == {
        "round_id": ROUND,
        "team": "team-01",
        "kind": "diverge",
        "for_round": "r2",
        "withdraws": uniqueness.directive_digest(original.payload),
    }  # the record's exact shape: no text
    expected = hashlib.sha256(
        json.dumps(original.payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert withdrawal["withdraws"] == expected  # the payload's canonical JSON, as journaled
    notice = json.loads(
        (
            stages["team-01"].lane / kit.FEEDBACK / uniqueness.DIRECTIVE_FILE.format(round=ROUND)
        ).read_text()
    )
    assert notice["withdrawn"] is True and notice["text"] is None
    count = len(journal.read(path))
    assert issue(second) == {"team-02": "already"} and len(journal.read(path)) == count
    # warranted again after its withdrawal: issued anew; the other one withdrawn
    assert issue(first) == {"team-01": "issued", "team-02": "withdrawn"} and in_force() == first
    assert issue({}) == {"team-01": "withdrawn"} and in_force() == {}
    # a team's directive whose text changes: the old one withdrawn, the new one issued
    assert issue({"team-01": diverge_text(["F04"])}) == {"team-01": "issued"}
    assert issue({"team-01": diverge_text(["F05"])}) == {"team-01": "issued"}
    assert in_force() == {"team-01": diverge_text(["F05"])}
    other = uniqueness.directives_in_force(path, ROUND, for_round="r3")
    assert other == []  # another target round holds its own directives
    assert uniqueness.directives_in_force(path, "r0") == []  # another ranked round's, too
    count = len(journal.read(path))
    with pytest.raises(UniquenessError, match="no stage"):  # the standing one's team, too
        issue_directives(
            ROUND, {}, {"team-02": stages["team-02"]}, journal=path, final=False, for_round="r2"
        )
    assert len(journal.read(path)) == count
    # what the runner reads: journal order decides; a withdrawal is never itself in force
    records = journal.read(path)
    live = uniqueness.diverge_in_force(records)
    assert [records[i].payload["text"] for i in live] == [diverge_text(["F05"])]
    assert all(not uniqueness.is_withdrawal(records[i].payload) for i in live)
    first_issue = next(
        i for i, r in enumerate(records) if r.payload.get("text") == first["team-01"]
    )
    reissue = max(i for i, r in enumerate(records) if r.payload.get("text") == first["team-01"])
    assert reissue > first_issue
    assert records[first_issue].payload == records[reissue].payload  # the same digest, re-issued
    assert reissue not in live  # withdrawn again by issue({}) after it
    assert uniqueness.diverge_in_force(records[: reissue + 1])[-1] == reissue  # in force then


def test_a_directive_has_one_target_round_retargeted_only_explicitly(tmp_path) -> None:
    """Re-review N8: the directives in force all target one round; another target is refused
    (nothing journaled) unless re-targeted explicitly, which withdraws the old ones -- each
    withdrawal naming the round it targeted -- and issues the warranted ones for the new one. A
    target is a round after the ranked one."""

    stages = {}
    for team in ("team-01", "team-02"):
        token = sha(team)[:32]
        (tmp_path / token / "lane" / kit.FEEDBACK).mkdir(parents=True)
        stages[team] = TeamStage(team=team, token=token, root=tmp_path / token, mount_id="e" * 64)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    warranted = {"team-01": diverge_text(["F03"])}

    def issue(directives: dict, target: str, **kwargs) -> dict:
        return issue_directives(
            ROUND, directives, stages, journal=path, final=False, for_round=target, **kwargs
        )

    assert issue(warranted, "r2") == {"team-01": "issued"}
    count = len(journal.read(path))
    for directives in (warranted, {}):
        with pytest.raises(UniquenessError, match=r"target \['r2'\], not r3.*--retarget"):
            issue(directives, "r3")
        with pytest.raises(UniquenessError, match="--retarget"):
            uniqueness.check_target(path, ROUND, "r3")
    assert len(journal.read(path)) == count
    assert issue(warranted, "r3", retarget=True) == {"team-01": "issued"}  # withdrawn, re-issued
    in_force = uniqueness.directives_in_force(path, ROUND)
    assert [(p["team"], p["for_round"]) for p, _ in in_force] == [("team-01", "r3")]
    withdrawal = [r.payload for r in journal.read(path) if "withdraws" in r.payload]
    assert [w["for_round"] for w in withdrawal] == ["r2"]
    assert issue(warranted, "r3") == {"team-01": "already"}  # the one target now
    assert issue({}, "r4", retarget=True) == {"team-01": "withdrawn"}
    notice = json.loads(
        (
            stages["team-01"].lane / kit.FEEDBACK / uniqueness.DIRECTIVE_FILE.format(round=ROUND)
        ).read_text()
    )
    assert notice == {**notice, "for_round": "r3", "withdrawn": True, "text": None}
    assert uniqueness.directives_in_force(path, ROUND) == []
    # a target opened before the ranked round is refused; one opened after it is not
    for opened in ("r0", ROUND, "r2"):
        journal.append(path, "round_opened", {"round_id": opened})
    with pytest.raises(UniquenessError, match="opened before round"):
        issue(warranted, "r0")
    assert issue(warranted, "r2") == {"team-01": "issued"}


def test_a_crash_mid_retarget_is_healed_by_running_the_ranking_again(tmp_path, monkeypatch):
    """Re-review O3: a crash between a re-target's withdrawal and its new directive leaves no
    directive in force (never two targets); running the same ranking again -- with or without
    --retarget -- issues the warranted directive for the new round, once."""

    stages = {}
    for team in ("team-01", "team-02"):
        token = sha(team)[:32]
        (tmp_path / token / "lane" / kit.FEEDBACK).mkdir(parents=True)
        stages[team] = TeamStage(team=team, token=token, root=tmp_path / token, mount_id="e" * 64)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    warranted = {"team-01": diverge_text(["F03"]), "team-02": diverge_text(["F04"])}

    def issue(target: str, **kwargs) -> dict:
        return issue_directives(
            ROUND, warranted, stages, journal=path, final=False, for_round=target, **kwargs
        )

    assert issue("r2") == {"team-01": "issued", "team-02": "issued"}
    real = uniqueness.journal_module.append
    calls: list[dict] = []

    def crash_after_the_withdrawals(target, event, payload, *args, **kwargs):
        calls.append(payload)
        if "text" in payload and payload.get("for_round") == "r3":
            raise OSError(5, "the organizer crashed")
        return real(target, event, payload, *args, **kwargs)

    monkeypatch.setattr(uniqueness.journal_module, "append", crash_after_the_withdrawals)
    with pytest.raises(OSError, match="crashed"):
        issue("r3", retarget=True)
    monkeypatch.setattr(uniqueness.journal_module, "append", real)
    assert [c["for_round"] for c in calls if "withdraws" in c] == ["r2", "r2"]
    assert uniqueness.directives_in_force(path, ROUND) == []  # none in force, never two targets

    for retarget in (False, True):  # every withdrawal was journaled: the re-run heals it either way
        status = issue("r3", retarget=retarget)
        in_force = uniqueness.directives_in_force(path, ROUND)
        assert sorted((p["team"], p["for_round"], p["text"]) for p, _ in in_force) == [
            ("team-01", "r3", warranted["team-01"]),
            ("team-02", "r3", warranted["team-02"]),
        ]
        expected = "issued" if not retarget else "already"
        assert status == {"team-01": expected, "team-02": expected}


def test_a_crash_between_two_withdrawals_heals_only_with_retarget(tmp_path, monkeypatch):
    """Polish fix round 1 (M4): a crash after the first of two withdrawals leaves one directive in
    force for the old round. A re-run without --retarget is refused (never a second target) and
    says to re-target; the re-run with --retarget heals it."""

    stages = {}
    for team in ("team-01", "team-02"):
        token = sha(team)[:32]
        (tmp_path / token / "lane" / kit.FEEDBACK).mkdir(parents=True)
        stages[team] = TeamStage(team=team, token=token, root=tmp_path / token, mount_id="e" * 64)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    warranted = {"team-01": diverge_text(["F03"]), "team-02": diverge_text(["F04"])}

    def issue(target: str, **kwargs) -> dict:
        return issue_directives(
            ROUND, warranted, stages, journal=path, final=False, for_round=target, **kwargs
        )

    assert issue("r2") == {"team-01": "issued", "team-02": "issued"}
    real = uniqueness.journal_module.append
    withdrawals: list[dict] = []

    def crash_after_the_first_withdrawal(target, event, payload, *args, **kwargs):
        if "withdraws" in payload:
            withdrawals.append(payload)
            if len(withdrawals) == 2:
                raise OSError(5, "the organizer crashed")
        return real(target, event, payload, *args, **kwargs)

    monkeypatch.setattr(uniqueness.journal_module, "append", crash_after_the_first_withdrawal)
    with pytest.raises(OSError, match="crashed"):
        issue("r3", retarget=True)
    monkeypatch.setattr(uniqueness.journal_module, "append", real)
    left = uniqueness.directives_in_force(path, ROUND)
    assert [p["for_round"] for p, _ in left] == ["r2"]  # one still in force: never two targets
    count = len(journal.read(path))
    with pytest.raises(UniquenessError, match="--retarget"):
        issue("r3")
    assert len(journal.read(path)) == count  # refused: nothing journaled
    assert issue("r3", retarget=True) == {"team-01": "issued", "team-02": "issued"}
    in_force = uniqueness.directives_in_force(path, ROUND)
    assert sorted((p["team"], p["for_round"]) for p, _ in in_force) == [
        ("team-01", "r3"),
        ("team-02", "r3"),
    ]


def test_references_are_refused_from_another_mount(real) -> None:
    with pytest.raises(RankError, match="same mount"):
        rank.reference_rows(real["mount"], expected_store_id="0" * 64)


def test_the_journal_records_every_pair(real, tmp_path) -> None:
    found = pairs(real["results"], reference(real))
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    uniqueness.record_pairs(path, ROUND, found, reference="ref-long-top20")
    payload = journal.read(path)[0].payload
    assert len(payload["pairs"]) == len(found) == 10
    assert ["team-01", "team-02"] in payload["flagged"]
    assert payload["thresholds"]["cosine"] == POLICY.similarity.cosine_threshold


# --------------------------------------------------------------------------------------------------
# the diverge directive's guard


def test_the_diverge_text_names_official_labels_in_taxonomy_order() -> None:
    text = diverge_text(["F06", "F01"])
    labels = dict(POLICY.taxonomy.families)
    assert text.endswith(f"resembled: {labels['F01']}; {labels['F06']}.")
    assert diverge_prompt_block(text) == text


@pytest.mark.parametrize("families", [[], ["F01", "F01"], ["F99"], "F01", [1]])
def test_the_diverge_text_refuses_anything_but_distinct_family_ids(families) -> None:
    with pytest.raises(UniquenessError):
        diverge_text(families)


def test_a_label_outside_the_official_taxonomy_never_reaches_a_team() -> None:
    families = dict(POLICY.taxonomy.families)
    for label in ("cross-sectional momentum of team-03", "trend 2", "trend. Also", "a; b"):
        bent = dict(families, F01=label)
        policy = dataclasses.replace(POLICY, taxonomy=Taxonomy(families=tuple(bent.items())))
        with pytest.raises(UniquenessError, match="official taxonomy label"):
            diverge_text(["F01"], policy=policy)


@pytest.mark.parametrize(
    "tamper",
    [
        lambda t: t.replace("Diverge", "Team team-03: diverge"),
        lambda t: t.replace("resembled:", "resembled (team-03):"),
        lambda t: t + " Also look at team-07.",
        lambda t: t.replace("trend / breakout", "trend / breakout; open interest 7"),
        lambda t: t.replace("trend / breakout", "momentum"),
        lambda t: 42,
    ],
)
def test_the_prompt_block_refuses_a_tampered_directive(tamper) -> None:
    text = diverge_text(["F02"])
    with pytest.raises(UniquenessError):
        diverge_prompt_block(tamper(text))


# --------------------------------------------------------------------------------------------------
# R-REFERENCE-CLONE (Task 38, adversarial review Finding 1): the walk, the directive, the record


def test_a_reference_clone_is_ranked_and_never_a_finalist() -> None:
    """The flag changes no tier and no order -- only eligibility: the walk skips a reference clone
    as it skips tier C, and the next eligible team takes its slot."""

    results = {
        "team-01": synthetic("team-01", sharpe=3.0),  # flagged: the best Sharpe, never chosen
        "team-02": synthetic("team-02", sharpe=2.0),
        "team-03": synthetic("team-03", sharpe=1.0),
    }
    clones = {"team-01": ["ref-long-top10"]}
    ranked, finalists = is_ranking(results, lambda a, b: False, clones=clones)
    assert [item.team for item in ranked] == ["team-01", "team-02", "team-03"]
    assert ranked[0].tier == "A" and ranked[0].reason == ""
    assert [item.team for item in finalists] == ["team-02", "team-03"]
    one = dataclasses.replace(POLICY, scoring=dataclasses.replace(POLICY.scoring, finalists=1))
    _, finalists = is_ranking(results, lambda a, b: False, one, clones=clones)
    assert [item.team for item in finalists] == ["team-02"]
    with pytest.raises(RankError, match="have no result"):
        is_ranking(results, lambda a, b: False, clones={"team-09": ["probe-neutral"]})


def test_the_ranking_records_the_reference_pairs_and_the_clones(tmp_path) -> None:
    results = {"team-01": synthetic("team-01", sharpe=2.0), "team-02": synthetic("team-02")}
    clones = {"team-02": ["probe-min-tight", "ref-long-top20"]}
    ranked, finalists = is_ranking(results, lambda a, b: False, clones=clones)
    against = [{"team": "team-02", "reference": "ref-long-top20", "near_duplicate": True}]
    payload = rank.ranking_payload(
        ROUND, ranked, finalists, final=True, reference_pairs=against, clones=clones
    )
    assert payload[rank.REFERENCE_CLONES] == clones and payload["reference_pairs"] == against
    assert payload["finalists"] == ["team-01"]


def test_the_reference_clone_directive_names_no_reference() -> None:
    text = diverge_text([], reference=True)
    assert "reference books or degenerate probes" in text and "not eligible" in text
    assert not any(name in text for name in ("ref-long", "probe-", "team-"))
    assert diverge_prompt_block(text) == text
    both = diverge_text(["F06"], reference=True)
    labels = dict(POLICY.taxonomy.families)
    assert both.startswith(text) and both.endswith(f"resembled: {labels['F06']}.")
    assert diverge_prompt_block(both) == both
    for tampered in (
        text.replace("organizer's", "organizer's ref-long-top20"),
        text + " The family registered by the books yours resembled: momentum.",
        both.replace(labels["F06"], "open interest 7"),
        text[:-1],
    ):
        with pytest.raises(UniquenessError):
            diverge_prompt_block(tampered)
    with pytest.raises(UniquenessError, match="names a family, or a reference clone"):
        diverge_text([])


def test_diverge_directives_reach_every_reference_clone() -> None:
    results = {
        "team-01": synthetic("team-01", sharpe=3.0),
        "team-02": synthetic("team-02", sharpe=2.0),
        "team-03": synthetic("team-03", sharpe=1.0),
    }
    ranked, _ = is_ranking(results, lambda a, b: False)
    near = uniqueness.Pair("team-02", "team-03", 0.9, None, None, True)
    theses = {team: thesis_of(team) for team in ("team-01", "team-02", "team-03")}
    found = diverge_directives(ranked, [near], theses, clones={"team-01": ["ref-long-top10"]})
    assert found["team-01"] == diverge_text([], reference=True)  # the best ranked, still told
    assert found["team-03"] == diverge_text([FAMILIES["team-02"]])
    assert "team-02" not in found
    with pytest.raises(UniquenessError, match="not in the ranking"):
        diverge_directives(ranked, [near], theses, clones={"team-09": ["probe-neutral"]})
