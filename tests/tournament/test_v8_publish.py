"""Task 31: publishing a round -- each team's own scorecard and the anonymous leaderboard.

The results are real: the official evaluator on the fixture IS mount (bwrap worker), integrity in
``quick`` mode to keep the module cheap -- the full mode is the evaluate step's, tested there.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    docs,
    evaluate,
    jail,
    journal,
    kit,
    probes,
    publish,
    statistics,
)
from crypto_trade.tournament.v8.official import official_evaluate
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.publish import (
    BOARD_KEYS,
    LEADERBOARD_KEYS,
    RANKED_KEYS,
    REFERENCE_KEYS,
    ROW_KEYS,
    SCORECARD_KEYS,
    UNSCORED_KEYS,
    PublishError,
    TeamContext,
    board_row,
    leaderboard,
    sharpe_ci,
)
from crypto_trade.tournament.v8.rank import round_scores
from crypto_trade.tournament.v8.reported import REPORTED_FIELDS, reported_labels
from crypto_trade.tournament.v8.source_review import Finding
from crypto_trade.tournament.v8.windows import Stage, stage_bounds
from crypto_trade.tournament.v8.workspace import TeamStage

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
RULES = ROOT / "tournament" / "top40-v8" / "team-kit" / "docs" / "RULES.md"
IS_START, IS_END = stage_bounds(Stage.IS)
ROUND = "r1"
CANDIDATES = {"team-01": "rank_volstop.py", "team-02": "honest_rank.py"}
TOKENS = {"team-01": "1a" * 16, "team-02": "2b" * 16, "team-03": "3c" * 16}
TEAM_WORD = re.compile(r"(team|canary)[-_ ]?[0-9]", re.IGNORECASE)
REFERENCES = [  # as rank.reference_rows journals them in is_ranked: more keys than published
    {"name": "ref-long-top10", "kind": "reference", "tier": "B", "sharpe_2x": 0.1,
     "worst_fold_2x": -1.0, "max_dd_2x": 0.4, "positive_folds": 3, "sharpe_1x": 0.2,
     "cagr_1x": 0.05, "max_dd_1x": 0.35, "fold_sharpes_1x": [0.1], "regime_cells": {}},
    {"name": "btc-buy-and-hold", "kind": "benchmark", "tier": None, "sharpe_1x": 0.9,
     "cagr_1x": 0.4, "max_dd_1x": 0.6, "fold_sharpes_1x": [0.5], "filled_midnights": 0},
]  # fmt: skip


@pytest.fixture(scope="module")
def results(tmp_path_factory) -> dict:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    gen = make_fixture_store(tmp_path_factory.mktemp("pub-gen"), weeks=222, start="2020-01-06")
    mount = make_fixture_mount(gen, IS_END)
    found = {}
    for team, name in CANDIDATES.items():
        directory = tmp_path_factory.mktemp(f"cand-{team}")
        shutil.copyfile(FIXTURES / name, directory / kit.STRATEGY)
        found[team] = official_evaluate(
            directory,
            stage=Stage.IS,
            store_root=mount,
            out_dir=tmp_path_factory.mktemp(f"out-{team}") / "run",
            freeze_record=None,
            team=team,
            trial_count=4,
            integrity_mode="quick",
        )
    return found


def stages_of(tmp_path: Path, teams) -> dict[str, TeamStage]:
    stages = {}
    for team in teams:
        token = TOKENS[team]
        (tmp_path / "stages" / token / "lane" / kit.FEEDBACK).mkdir(parents=True)
        stages[team] = TeamStage(
            team=team, token=token, root=tmp_path / "stages" / token, mount_id="e" * 64
        )
    return stages


def read(stage: TeamStage, name: str) -> dict:
    return json.loads((stage.lane / kit.FEEDBACK / name).read_text(encoding="utf-8"))


def board_of(stage: TeamStage) -> dict:
    return read(stage, publish.LEADERBOARD_FILE.format(round=ROUND))


def card_of(stage: TeamStage) -> dict:
    return read(stage, publish.SCORECARD_FILE.format(round=ROUND))


def published(tmp_path: Path, results, *, teams=None, **kwargs) -> dict:
    stages = stages_of(tmp_path, teams or sorted(results))
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    kwargs.setdefault("references", REFERENCES)
    digests = publish.publish(ROUND, results, stages, journal=path, final=False, **kwargs)
    return {"stages": stages, "journal": path, "digests": digests}


# --------------------------------------------------------------------------------------------------
# the anonymous leaderboard


def test_leaderboard_key_allowlist(results, tmp_path) -> None:
    run = published(tmp_path, results)
    for stage in run["stages"].values():
        board = board_of(stage)
        assert set(board) == set(BOARD_KEYS)
        assert len(board["rows"]) == len(results)
        for row in board["rows"]:
            assert set(row) <= set(ROW_KEYS)  # the allowlist, and nothing else
            assert set(row) == set(LEADERBOARD_KEYS) | {publish.YOU}
        for row in board["references"]:
            assert set(row) == set(REFERENCE_KEYS)


def test_references_are_scored_beside_the_teams_under_public_names(results, tmp_path) -> None:
    run = published(tmp_path, results)
    expected = [
        {"name": "ref-long-top10", "tier": "B", "sharpe_2x": 0.1, "worst_fold_2x": -1.0,
         "max_dd_2x": 0.4, "positive_folds": 3, "sharpe_1x": 0.2, "cagr_1x": 0.05},
        {"name": "btc-buy-and-hold", "tier": None, "sharpe_2x": None, "worst_fold_2x": None,
         "max_dd_2x": None, "positive_folds": None, "sharpe_1x": 0.9, "cagr_1x": 0.4},
    ]  # fmt: skip
    for stage in run["stages"].values():
        assert board_of(stage)["references"] == expected  # RULES: "scored beside you"
        assert card_of(stage)["references"] == expected
    record = [r.payload for r in journal.read(run["journal"])][-1]
    assert record["references"] == ["ref-long-top10", "btc-buy-and-hold"]
    with pytest.raises(PublishError, match="public name"):
        publish.reference_rows([{"sharpe_1x": 1.0}])


def test_no_team_ids_or_stage_tokens_in_anonymous_outputs(results, tmp_path) -> None:
    run = published(tmp_path, results, teams=["team-01", "team-02", "team-03"], unscored={
        "team-03": "no counted submission in this round"
    })  # fmt: skip
    every_token = list(TOKENS.values())
    for stage in run["stages"].values():
        for path in (stage.lane / kit.FEEDBACK).iterdir():
            text = path.read_text(encoding="utf-8")
            assert not TEAM_WORD.search(text), path.name
            assert not TEAM_WORD.search(path.name)
            for token in every_token:  # never keyed by, nor holding, a stage token
                assert token not in text and token not in path.name
            assert str(tmp_path) not in text  # no organizer path


def test_the_own_row_is_marked_and_only_it(results, tmp_path) -> None:
    run = published(tmp_path, results)
    scores = round_scores(results)
    for team, stage in run["stages"].items():
        rows = board_of(stage)["rows"]
        mine = [row for row in rows if row[publish.YOU]]
        assert len(mine) == 1
        expected = json.loads(json.dumps(board_row(scores[team])))
        assert {k: v for k, v in mine[0].items() if k != publish.YOU} == expected
        others = [row for row in rows if not row[publish.YOU]]
        assert len(others) == len(results) - 1


def test_rows_are_shuffled_for_every_reader() -> None:
    rows = [(f"team-{i:02d}", {key: i for key in LEADERBOARD_KEYS}) for i in range(1, 7)]
    orders = {
        tuple(row["tier"] for row in leaderboard(ROUND, rows, "team-01", final=False)["rows"])
        for _ in range(40)
    }
    assert len(orders) > 1 and tuple(range(1, 7)) in orders or len(orders) > 5
    seeded = leaderboard(ROUND, rows, "team-02", final=False, shuffle=random.Random(3))["rows"]
    assert [row["tier"] for row in seeded] != list(range(1, 7))
    assert [row[publish.YOU] for row in seeded].count(True) == 1


def test_an_unscored_team_gets_the_board_and_a_scorecard_saying_why(results, tmp_path) -> None:
    run = published(
        tmp_path,
        results,
        teams=["team-01", "team-02", "team-03"],
        unscored={"team-03": "no counted submission in this round"},
    )
    stage = run["stages"]["team-03"]
    card = card_of(stage)
    assert set(card) == set(UNSCORED_KEYS)
    assert card["scored"] is False and card["reason"] == "no counted submission in this round"
    assert not any(row[publish.YOU] for row in board_of(stage)["rows"])
    payload = [r.payload for r in journal.read(run["journal"])]
    assert payload[0]["unscored"] == {"team-03": "no counted submission in this round"}


# --------------------------------------------------------------------------------------------------
# the team's own scorecard


def test_the_scorecard_holds_every_ranked_and_reported_section(results, tmp_path) -> None:
    witness = {"evaluations": 4, "completed": 3, "orphaned": 1, "tampered": False}
    run = published(
        tmp_path,
        results,
        contexts={"team-01": TeamContext(ledger=witness, carried=True)},
    )
    card = card_of(run["stages"]["team-01"])
    result = results["team-01"]
    assert set(card) == set(SCORECARD_KEYS)
    assert set(card["ranked"]) == set(RANKED_KEYS)
    assert set(card["reported"]) == {key for key, _ in REPORTED_FIELDS}
    reported, s1 = card["reported"], json.loads(json.dumps(result.summary_1x))
    assert card["ranked"]["tier"] == result.score.tier
    assert card["ranked"]["sharpe_2x"] == result.score.sharpe_rank
    assert reported["cagr"]["1x"] == s1["cagr"]  # CAGR beside the Sharpe
    assert reported["sharpe_fold"] == s1["sharpe"]
    assert reported["dsr"] == s1["dsr"] and reported["dsr"]["trial_count"] == 4
    assert reported["stops"] == s1["stops"]
    assert "counterfactual_no_stop_pnl" in reported["stops"]
    assert reported["cash_drag"] == s1["stops"]["cash_drag"]
    assert reported["breadth"] == s1["breadth"] and reported["turnover"] == s1["turnover"]
    assert reported["regime_cells"] == s1["regime_cells"]
    assert reported["events"] == {
        "delisting": s1["delisting_events"],
        "no_notice": s1["no_notice_events"],
        "residual": s1["residual_events"],
    }
    ladder = reported["cost_ladder"]
    assert [rung["cost_multiplier"] for rung in ladder] == list(POLICY.costs.cost_multipliers)
    assert ladder[0]["sharpe"] == pytest.approx(s1["sharpe"], abs=1e-12)
    assert ladder[-1]["max_dd"] == pytest.approx(result.summary_2x["max_dd"], abs=1e-12)
    ci = reported["sharpe_ci"]
    assert ci["level"] == POLICY.scoring.bootstrap_ci and ci["1x"][0] <= ci["1x"][1]
    assert ci["2x"][0] <= ci["2x"][1]
    for key, multiplier in (
        ("1x", POLICY.scoring.fold_cost_multiplier),
        ("2x", POLICY.scoring.rank_cost_multiplier),
    ):  # each interval is of the run's own returns at its multiplier
        assert ci[key] == sharpe_ci(evaluate.daily_returns(result, multiplier))
    assert card["carried"] is True and card["ledger"] == witness
    assert card["integrity"]["passed"] is True
    assert card["window"] == {"start": IS_START.isoformat(), "end": IS_END.isoformat()}


def test_rules_section_6_renders_the_reported_fields() -> None:
    labels = reported_labels()
    assert len(labels) == len(REPORTED_FIELDS)
    line = "- Reported, never ranked: " + ", ".join(labels)
    assert line in docs.render_rules()
    assert line in RULES.read_text(encoding="utf-8")  # the committed RULES are rendered so
    assert "bootstrap Sharpe CI" in labels


def test_sharpe_ci_is_the_seeded_stationary_bootstrap() -> None:
    rng = np.random.default_rng(1)
    days = pd.date_range("2021-04-05", periods=400, freq="D", tz="UTC")
    daily = pd.Series(rng.normal(0.001, 0.02, len(days)), index=days)
    scoring = POLICY.scoring
    indices = statistics.stationary_bootstrap_indices(
        len(daily),
        samples=scoring.bootstrap_samples,
        expected_block=scoring.bootstrap_block_days,
        seed=scoring.bootstrap_seed,
    )
    values = daily.to_numpy()
    draws = [statistics.sharpe_ratio(values[row], annualised=True) for row in indices]
    tail = (1 - scoring.bootstrap_ci) / 2
    assert sharpe_ci(daily) == pytest.approx(list(np.quantile(draws, [tail, 1 - tail])))
    assert sharpe_ci(daily) == sharpe_ci(daily)  # seeded
    low, high = sharpe_ci(daily)
    assert low < statistics.sharpe_ratio(values, annualised=True) < high
    assert sharpe_ci(daily.iloc[:1]) is None


def test_a_tier_c_reason_is_shown_and_a_demotion_too(results, tmp_path) -> None:
    run = published(tmp_path, results, demotions={"team-02": "a counter threshold at line 40"})
    card = card_of(run["stages"]["team-02"])
    assert card["ranked"]["tier"] == "C"
    assert "confirmed critic finding" in card["ranked"]["reason"]
    assert "a counter threshold at line 40" in card["ranked"]["reason"]
    tiers = [row["tier"] for row in board_of(run["stages"]["team-01"])["rows"]]
    assert "C" in tiers


def test_the_scores_as_ranked_are_published_never_recomputed(results, tmp_path) -> None:
    """Re-review N6: the CLI publishes ``is_ranked``'s scores. Given, they are published as they
    are -- a reason the ranking journaled, never one this code would compute now -- and the
    ``demotions`` argument is then ignored."""

    ranked = round_scores(results, demotions={"team-02": "as ranked"})
    as_ranked = {team: dataclasses.replace(item) for team, item in ranked.items()}
    shown = dataclasses.replace(as_ranked["team-02"], reason="the reason the ranking journaled")
    as_ranked["team-02"] = shown
    run = published(tmp_path, results, scores=as_ranked, demotions={"team-01": "ignored"})
    assert card_of(run["stages"]["team-02"])["ranked"]["reason"] == shown.reason
    assert card_of(run["stages"]["team-01"])["ranked"]["tier"] == ranked["team-01"].tier
    with pytest.raises(publish.PublishError, match="are not the results given"):
        published(tmp_path / "other", results, scores={"team-01": ranked["team-01"]})


# --------------------------------------------------------------------------------------------------
# refusals and the lane


def test_a_team_id_or_a_token_anywhere_refuses_everything(results, tmp_path) -> None:
    for leak in ("team-02", TOKENS["team-01"], "Canary_07"):
        directory = tmp_path / leak
        stages = stages_of(directory, sorted(results))
        path = directory / "journal.jsonl"
        journal.initialize(path)
        with pytest.raises(PublishError, match="nothing is published"):
            publish.publish(
                ROUND,
                results,
                stages,
                journal=path,
                final=False,
                contexts={"team-01": TeamContext(ledger={"note": f"seen {leak}"})},
            )
        for stage in stages.values():
            assert not any((stage.lane / kit.FEEDBACK).iterdir())
        assert len(journal.read(path)) == 0


def test_a_team_cannot_stop_publication_through_its_own_code(results, tmp_path) -> None:
    quoted = Finding("path-literal", 7, f"'/home/team-02/{TOKENS['team-01']}/x' is a path")
    integrity = dataclasses.replace(
        results["team-01"].integrity, source_findings=(quoted,), detail="see team-02"
    )
    tampered = {**results, "team-01": dataclasses.replace(results["team-01"], integrity=integrity)}
    run = published(tmp_path, tampered)
    card = card_of(run["stages"]["team-01"])
    text = json.dumps(card)
    assert not TEAM_WORD.search(text) and TOKENS["team-01"] not in text
    assert card["integrity"]["source_findings"][0]["detail"] == "'/home/[team]/[token]/x' is a path"
    assert card["integrity"]["detail"] == "see [team]"
    assert sorted(run["digests"]) == ["team-01", "team-02"]


def test_organizer_paths_quoted_by_team_code_are_scrubbed(results, tmp_path) -> None:
    private = str(probes.PRIVATE_DIR)
    quoted = Finding("path-literal", 9, f"'{private}/journal.jsonl' and '{Path.home()}/x'")
    integrity = dataclasses.replace(results["team-02"].integrity, source_findings=(quoted,))
    tampered = {**results, "team-02": dataclasses.replace(results["team-02"], integrity=integrity)}
    run = published(tmp_path, tampered)
    detail = card_of(run["stages"]["team-02"])["integrity"]["source_findings"][0]["detail"]
    assert detail == "'[path]/journal.jsonl' and '[path]/x'"


@pytest.mark.parametrize(
    ("context", "forbidden"),
    [
        ({"note": f"see {probes.PRIVATE_DIR}/witness"}, ()),  # an organizer path outside them
        ({"note": f"under {jail.REPO_ROOT}"}, ()),
        ({"note": "salt 9f8e7d"}, ("9f8e7d",)),  # a string the organizer forbids
    ],
)
def test_the_gate_refuses_paths_and_forbidden_strings_outside_the_scrubbed_texts(
    results, tmp_path, context, forbidden
) -> None:
    stages = stages_of(tmp_path, sorted(results))
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    with pytest.raises(PublishError, match="nothing is published"):
        publish.publish(
            ROUND,
            results,
            stages,
            journal=path,
            final=False,
            contexts={"team-01": TeamContext(ledger=context)},
            forbidden=forbidden,
        )
    for stage in stages.values():
        assert not any((stage.lane / kit.FEEDBACK).iterdir())


def test_the_docs_renderer_never_imports_the_organizer_runtime() -> None:
    code = (
        "import sys; import crypto_trade.tournament.v8.docs; "
        "print(sorted(m for m in sys.modules if m.split('.')[-1] in "
        "('publish', 'evaluate', 'round', 'official', 'critic')))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    assert done.stdout.strip() == "[]"


def test_an_unsafe_round_or_a_missing_lane_is_refused(results, tmp_path) -> None:
    stages = stages_of(tmp_path, sorted(results))
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    with pytest.raises(PublishError, match="unsafe"):
        publish.publish("team-01", results, stages, journal=path, final=False)
    with pytest.raises(PublishError, match="neither a result"):
        publish.publish(ROUND, {"team-01": results["team-01"]}, stages, journal=path, final=False)
    with pytest.raises(PublishError, match="no stage"):
        publish.publish(ROUND, results, {"team-01": stages["team-01"]}, journal=path, final=False)


def test_a_linked_feedback_directory_is_a_lane_artifact(results, tmp_path) -> None:
    stages = stages_of(tmp_path, sorted(results))
    outside = tmp_path / "organizer-files"
    outside.mkdir()
    feedback = stages["team-01"].lane / kit.FEEDBACK
    feedback.rmdir()
    feedback.symlink_to(outside)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    digests = publish.publish(ROUND, results, stages, journal=path, final=False)
    assert not any(outside.iterdir())  # nothing written through the link
    assert sorted(digests) == ["team-02"]
    incidents = [r.payload for r in journal.read(path) if r.event_type == journal.INCIDENT]
    assert incidents[0]["kind"] == "lane_artifact" and incidents[0]["team"] == "team-01"


def test_a_planted_link_at_a_file_name_is_replaced_never_followed(results, tmp_path) -> None:
    stages = stages_of(tmp_path, sorted(results))
    victim = tmp_path / "victim.txt"
    victim.write_text("organizer data")
    name = publish.LEADERBOARD_FILE.format(round=ROUND)
    planted = stages["team-01"].lane / kit.FEEDBACK / name
    planted.symlink_to(victim)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    publish.publish(ROUND, results, stages, journal=path, final=False)
    assert victim.read_text() == "organizer data"
    assert planted.is_file() and not planted.is_symlink()
    assert board_of(stages["team-01"])["rows"]


def test_the_journal_records_every_file_by_its_digest(results, tmp_path) -> None:
    run = published(tmp_path, results)
    records = journal.read(run["journal"])
    kinds = [r.event_type for r in records]
    assert kinds == [publish.SCORECARDS_PUBLISHED, publish.LEADERBOARD_PUBLISHED]
    cards, board = records[0].payload, records[1].payload
    for team, stage in run["stages"].items():
        for payload, name in (
            (cards, publish.SCORECARD_FILE.format(round=ROUND)),
            (board, publish.LEADERBOARD_FILE.format(round=ROUND)),
        ):
            data = (stage.lane / kit.FEEDBACK / name).read_bytes()
            assert payload["files"][team] == hashlib.sha256(data).hexdigest()
    scores = round_scores(results)
    ranked = sorted(scores.values(), key=lambda s: (s.tier, -s.sharpe_rank))
    assert board["rows"] == [json.loads(json.dumps(board_row(item))) for item in ranked]
    assert all(publish.YOU not in row for row in board["rows"])
