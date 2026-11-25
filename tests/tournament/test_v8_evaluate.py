"""Task 31: the official evaluation of a closed round.

The real path runs once per module: the evaluate CLI, as a subprocess, on two fixture candidates
(the rank/vol-stop book and a near copy of it) over the fixture IS mount, with the bwrap worker and
full integrity. Everything else -- which submission counts, the harvest, faults, ordering, the
lock, the sweep, the cost escalation -- runs in process with a fake evaluator, which is never a
substitute for a test of the real path: every gate tested with the fake has a sibling on the real
run where the real run reaches it.
"""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    broker,
    critic,
    datacheck,
    evaluate,
    jail,
    journal,
    kit,
    ledger,
    probes,
    publish,
    rank,
    registry,
    uniqueness,
    workspace,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.critic import CriticCase, review_round
from crypto_trade.tournament.v8.evaluate import (
    EvaluationError,
    EvaluationRefused,
    HarvestError,
    RoundFaulted,
    Submission,
    evaluate_round,
    harvest,
    round_submissions,
)
from crypto_trade.tournament.v8.integrity import IntegrityReport
from crypto_trade.tournament.v8.invariance import CheckReport
from crypto_trade.tournament.v8.official import ARTIFACTS, OfficialResult, OrganizerFault
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.rank import (
    RankError,
    check_ranked,
    is_ranking,
    ranking_payload,
    record_ranking,
)
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.source_review import Finding
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, stage_bounds
from crypto_trade.tournament.v8.workspace import TeamStage

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "top40v8_evaluate.py"
DECIDE = ROOT / "scripts" / "top40v8_decide.py"
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
IS_START, IS_END = stage_bounds(Stage.IS)
ROUND = "r1"
SALT = "5a" * 16
RANK_VOLSTOP = (FIXTURES / "rank_volstop.py").read_text(encoding="utf-8")
NEAR_COPY = RANK_VOLSTOP.replace("STOP_K = 2.5\n", "STOP_K = 2.6\n")
TEAMS = {"team-01": RANK_VOLSTOP, "team-02": NEAR_COPY}
TRIALS = {"team-01": 3, "team-02": 5}
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
_SPEC = importlib.util.spec_from_file_location("top40v8_evaluate_cli", SCRIPT)
CLI = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(CLI)  # the evaluate script's own helpers, for in-process checks
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")


def sha(text: str | bytes) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------------------------------
# a round on disk: the journal the runner left, its harvest copies and the witness copies


def open_round(path: Path, round_id: str, teams) -> None:
    if not path.exists():
        journal.initialize(path)
    names = sorted(teams)
    journal.append(
        path,
        "round_opened",
        {
            "round_id": round_id,
            "teams": names,
            "order": rounds.salted_order(names, SALT),
            "salt_hex": SALT,
        },
    )


def receipt(path: Path, round_id: str, team: str, candidate: str, **fields) -> str:
    digest = sha(f"{round_id}/{team}/{candidate}/{fields}")
    payload = {
        "round_id": round_id,
        "team": team,
        "receipt_sha256": digest,
        "candidate_sha": candidate,
        "valid": True,
        "harvested_at": 1.0,
        "harvested_utc": "2026-10-05T00:00:00Z",
        "confirmed": True,
        "counts": True,
        **fields,
    }
    journal.append(path, "submission_received", payload)
    return digest


def close(path: Path, round_id: str) -> None:
    journal.append(path, "round_closed", {"round_id": round_id})


def runner_copy(rounds_dir: Path, round_id: str, team: str, source: str) -> str:
    digest = sha(source)
    target = rounds_dir / round_id / "harvest" / team / "candidates" / digest / kit.STRATEGY
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    return digest


def witness(witness_out: Path, team: str, evaluations: int, *, orphans: int = 1) -> Path:
    copy = rounds.witness_copy(witness_out, team)
    copy.parent.mkdir(parents=True, exist_ok=True)
    book = ledger.Ledger(copy)
    for number in range(evaluations):
        ticket = book.begin(
            candidate_sha=sha(f"trial-{number}"),
            strategy_relpath="strategy/strategy.py",
            window="IS",
            kit_sha="ab" * 32,
            policy_sha="cd" * 32,
            mount_id="ef" * 32,
            label=None,
        )
        if number >= orphans:
            book.end(ticket, status="ok", metrics={"sharpe_2x": 0.5})
    status_path = witness_out / "status.json"
    status = (
        json.loads(status_path.read_text())
        if status_path.exists()
        else {
            "schema": ledger.WITNESS_STATUS_SCHEMA,
            "source_authority": ledger.WITNESS_AUTHORITY,
            "teams": {},
            "errors": {},
            "tampered": [],
            "broken": [],
            "oversized": [],
        }
    )
    status["teams"][team] = {"summary": book.verify().as_dict()}
    status_path.write_text(json.dumps(status))
    return copy


def closed_round(tmp: Path, sources: dict[str, str], *, trials=None) -> dict[str, Path]:
    paths = {
        "journal": tmp / "journal.jsonl",
        "rounds": tmp / "rounds",
        "witness": tmp / "witness",
        "out": tmp / "official",
        "harvest": tmp / "harvest",
    }
    open_round(paths["journal"], ROUND, sources)
    for team, source in sources.items():
        digest = runner_copy(paths["rounds"], ROUND, team, source)
        receipt(paths["journal"], ROUND, team, digest)
        witness(paths["witness"], team, (trials or TRIALS).get(team, 2))
    close(paths["journal"], ROUND)
    return paths


def events(path: Path, kind: str, round_id: str = ROUND) -> list[dict]:
    return [
        dict(r.payload)
        for r in journal.read(path)
        if r.event_type == kind and r.payload.get("round_id") == round_id
    ]


SNAPSHOT: dict[str, Path] = {}  # set by the ``evaluated`` fixture: the sources the CLIs run


def run_cli(
    *args: str, script: Path = SCRIPT, home: Path | None = None, mirror: Path | None = None
):
    env = {**os.environ, **THREADS, "PYTHONDONTWRITEBYTECODE": "1"}
    if home is not None:  # the stages live under HOME/.top40v8-stage (jail.STAGE_ROOT)
        env["HOME"] = str(home)
    mirror = mirror if mirror is not None else SNAPSHOT.get("root")
    if mirror is not None:  # an isolated copy of the sources runs instead of the worktree's
        env["PYTHONPATH"] = str(mirror / "src")
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        check=False,
        timeout=1800,
    )


def paths_args(paths: dict[str, Path], journal_path: Path | None = None) -> list[str]:
    return [
        "--journal", str(journal_path or paths["journal"]),
        "--rounds-dir", str(paths["rounds"]),
        "--witness-out", str(paths["witness"]),
        "--harvest-dir", str(paths["harvest"]),
        "--stage-map", str(paths.get("stage_map") or paths["journal"].parent / "no-map.json"),
    ]  # fmt: skip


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
THESES = {
    "team-01": {**THESIS, "primary_family": "F02"},
    "team-02": {**THESIS, "primary_family": "F03", "data_used": ["bars", "funding"]},
}


def freeze_theses(path: Path, theses: dict, *, round_id: str = "r1-thesis") -> None:
    """A ``registry_frozen`` record exactly as the round runner journals it: the theses in force
    (``registry.Registry.of``) beside the runner's own ``round_id`` (the live rehearsal of
    2026-10-13 found the CLI could not read that shape when the fixture left the key out)."""

    payload = {"round_id": round_id, **registry.Registry.of(theses).payload()}
    journal.append(path, "registry_frozen", payload)


def provision(tmp: Path, teams) -> dict[str, Path]:
    """Stages under a private HOME (``HOME/.top40v8-stage/<token>``) and their 0600 stage map,
    shaped as ``workspace.load_stages`` reads them: what the publish and rank CLIs open."""

    home = tmp / "home"
    root = home / ".top40v8-stage"
    mapping = {}
    for index, team in enumerate(sorted(teams), start=1):
        token = f"{index:02x}" * 16
        stage = root / token
        (stage / "lane" / kit.FEEDBACK).mkdir(parents=True)
        manifest = {"schema": workspace.STAGE_SCHEMA, "token": token, "kit": {}, "mount": {
            "id": "e" * 64}}  # fmt: skip
        (stage / workspace.STAGE_MANIFEST).write_text(json.dumps(manifest))
        mapping[token] = team
    stage_map = tmp / "stage-map.json"
    stage_map.write_text(json.dumps(mapping))
    stage_map.chmod(0o600)
    return {"home": home, "stage_map": stage_map, "stage_root": root, "tokens": mapping}


def lane_of(paths: dict, team: str) -> Path:
    token = next(t for t, name in paths["tokens"].items() if name == team)
    return paths["stage_root"] / token / "lane" / kit.FEEDBACK


def make_mirror(root: Path, *, edit: str | None = None, source: Path = ROOT) -> Path:
    """An isolated copy at ``root`` of what the CLIs run and read: the sources, ``uv.lock``, the
    prompts and the residuals record, from ``source`` (the worktree, or a snapshot of it).
    ``edit`` appends a comment to that v8 module, as a fix would change it. The copy's
    ``probes.JOURNAL`` is its own."""

    shutil.copytree(source / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(source / "uv.lock", root / "uv.lock")
    shutil.copytree(source / "tournament/top40-v8/prompts", root / "tournament/top40-v8/prompts")
    notes = Path("docs/superpowers/notes")
    if (source / notes).is_dir():
        shutil.copytree(source / notes, root / notes)
    else:
        (root / notes).mkdir(parents=True)
        (root / notes / "2026-10-04-top40-v8-residuals.md").write_text(
            "Synthetic organizer fixture. No historical review evidence.\n"
        )
    if edit is not None:
        target = root / "src" / "crypto_trade" / "tournament" / "v8" / edit
        target.write_text(target.read_text() + "\n# an engine fix, never re-evaluated\n")
    return root


def journal_copy(evaluated: dict, tmp_path: Path) -> Path:
    """A private copy of the evaluated round's journal (its artifacts are shared, read-only)."""

    copy = tmp_path / "journal.jsonl"
    shutil.copyfile(evaluated["paths"]["journal"], copy)
    return copy


# --------------------------------------------------------------------------------------------------
# the real path: the evaluate CLI on two fixture candidates, full integrity, bwrap


@pytest.fixture(scope="module")
def generation(tmp_path_factory) -> Path:
    return make_fixture_store(tmp_path_factory.mktemp("eval-gen"), weeks=222, start="2020-01-06")


@pytest.fixture(scope="module")
def mount_root(generation) -> Path:
    return make_fixture_mount(generation, IS_END)


@pytest.fixture(scope="module")
def evaluated(tmp_path_factory, mount_root) -> dict:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    tmp = tmp_path_factory.mktemp("eval-round")
    paths = closed_round(tmp, TEAMS)
    freeze_theses(paths["journal"], THESES)
    paths.update(provision(tmp, TEAMS))
    # Every CLI of the real path runs this snapshot of the sources: the evaluator's fingerprint is
    # live (R-FINGERPRINT-LIVE), and other work in the worktree must not move it mid-module.
    snapshot = make_mirror(tmp / "snapshot")
    SNAPSHOT["root"] = snapshot
    done = run_cli(
        "evaluate",
        "--round", ROUND,
        *paths_args(paths),
        "--store-root", str(mount_root),
        "--out-root", str(paths["out"]),
        home=paths["home"],
        mirror=snapshot,
    )  # fmt: skip
    return {"paths": paths, "done": done, "mount": mount_root, "snapshot": snapshot}


@needs_bwrap
def test_the_cli_evaluates_every_counted_submission_and_journals_it(evaluated) -> None:
    done, paths = evaluated["done"], evaluated["paths"]
    assert done.returncode == 0, done.stderr
    evaluated_events = events(paths["journal"], evaluate.OFFICIAL_EVALUATED)
    checked = events(paths["journal"], evaluate.INTEGRITY_CHECKED)
    order = rounds.salted_order(sorted(TEAMS), SALT)
    assert [e["team"] for e in evaluated_events] == order  # serially, in the salted order
    assert [e["team"] for e in checked] == order
    for team in TEAMS:
        assert f"{team}: tier" in done.stdout
    assert "per decision" in done.stdout and "projects to" in done.stdout


@needs_bwrap
def test_the_journal_records_where_what_and_how_much(evaluated) -> None:
    paths = evaluated["paths"]
    for payload in events(paths["journal"], evaluate.OFFICIAL_EVALUATED):
        team = payload["team"]
        out_dir = Path(payload["out_dir"])
        assert out_dir == paths["out"] / ROUND / team / "attempt-01"
        assert payload["attempt"] == 1 and payload["stage"] == "is"
        assert payload["candidate_sha"] == sha(TEAMS[team])
        assert payload["scorecard_sha256"] == sha((out_dir / "scorecard.json").read_bytes())
        card = json.loads((out_dir / "scorecard.json").read_text())
        assert card["dsr_inputs"]["trial_count"] == TRIALS[team]  # the witnessed evaluations
        assert payload["submission"] == {
            "round_id": ROUND,
            "receipt_sha256": payload["submission"]["receipt_sha256"],
            "carried": False,
            "trial_count": TRIALS[team],
        }
        assert payload["submission"]["receipt_sha256"] is not None
        assert payload["score"] == card["score"]
        # full integrity, the official pass being its first IS pass: kit.integrity_cost("full")
        assert payload["decisions"] == kit.integrity_cost("full")[1]
        assert payload["seconds_per_decision"] == pytest.approx(
            payload["seconds"] / payload["decisions"]
        )
        # the rank/vol-stop book reads bars only: the broker's own record of the run
        assert set(payload["data_read"]["answered"]) == {"bars"}
        assert payload["data_read"]["decisions"] == payload["decisions"]
        assert payload["durability_warning"] is None and payload["rerun_reason"] is None
        assert payload["final"] is False
        evaluator = payload["evaluator"]  # R-EVALUATOR-FINGERPRINT
        assert evaluator["code_sha256"] == evaluate.code_fingerprint(evaluated["snapshot"] / "src")
        assert evaluator["policy_sha256"] == card["policy_sha256"]
        assert evaluator["uv_lock_sha256"] == sha((ROOT / "uv.lock").read_bytes())
        assert evaluator["python"] == sys.version and evaluator["changed_during_run"] is False
        assert evaluator["store_id"] == CausalStore.open(evaluated["mount"]).id
        keys = ("code_sha256", "uv_lock_sha256", "python", "policy_sha256", "store_id")
        body = {k: evaluator[k] for k in keys} | {"changed_during_run": False}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        assert evaluator["fingerprint"] == sha(canonical)


@needs_bwrap
def test_integrity_is_full_and_its_verdict_journaled(evaluated) -> None:
    for payload in events(evaluated["paths"]["journal"], evaluate.INTEGRITY_CHECKED):
        assert payload["mode"] == "full" and payload["source"] == "official"
        assert payload["passed"] is True and payload["attribution"] is None
        assert payload["failed"] == []


@needs_bwrap
def test_the_cost_is_measured_and_projected_for_the_field(evaluated) -> None:
    paths = evaluated["paths"]
    cost = json.loads((paths["out"] / ROUND / evaluate.COST).read_text())
    runs = events(paths["journal"], evaluate.OFFICIAL_EVALUATED)
    per = {e["team"]: e["seconds"] / e["decisions"] for e in runs}
    assert cost["seconds_per_decision"] == pytest.approx(per)
    median = sorted(per.values())[0] / 2 + sorted(per.values())[1] / 2
    assert cost["median_seconds_per_decision"] == pytest.approx(median)
    decisions = sum(e["decisions"] for e in runs) / 2
    assert cost["projected_field_seconds"] == pytest.approx(median * decisions * len(POLICY.teams))
    assert cost["escalate"] is (median > POLICY.official.max_median_decision_seconds)
    assert (
        not [e for e in events(paths["journal"], journal.INCIDENT) if e["kind"] == "integrity_cost"]
        or cost["escalate"]
    )


@needs_bwrap
def test_round_results_rebuild_the_results_from_verified_artifacts(evaluated, tmp_path) -> None:
    paths = evaluated["paths"]
    found = evaluate.round_results(paths["journal"], ROUND)
    assert sorted(found) == sorted(TEAMS)
    for team, item in found.items():
        assert item.result.candidate_sha == sha(TEAMS[team])
        assert item.result.score is not None and item.result.score.team == team
        assert item.result.integrity.passed
        daily = evaluate.daily_returns(item.result, 1.0)
        assert daily.index.min() >= IS_START and daily.index.max() < IS_END
        assert len(evaluate.book_stream(item.result).weeks) == item.result.summary_1x["weeks"]
    # an artifact that is not the one the scorecard recorded is refused
    team = sorted(TEAMS)[0]
    copy = tmp_path / "copy"
    shutil.copytree(Path(found[team].payload["out_dir"]), copy)
    (copy / "daily_1x.csv").chmod(0o644)
    with (copy / "daily_1x.csv").open("a") as handle:
        handle.write("\n")
    with pytest.raises(EvaluationError, match="not the artifact"):
        evaluate.load_result(copy)
    with pytest.raises(EvaluationError, match="not the scorecard"):
        evaluate.load_result(Path(found[team].payload["out_dir"]), scorecard_sha256="0" * 64)


@needs_bwrap
def test_declared_versus_read_data_on_the_real_record(evaluated) -> None:
    payload = events(evaluated["paths"]["journal"], evaluate.OFFICIAL_EVALUATED)[0]
    check = datacheck.data_check(["bars", "funding", "universe"], payload["data_read"])
    assert check.read == ("bars",)
    assert check.declared_unread == ("funding",)  # universe is never observable: never judged
    assert check.read_undeclared == ()
    assert datacheck.data_check(["funding"], payload["data_read"]).read_undeclared == ("bars",)


@needs_bwrap
def test_a_round_already_evaluated_needs_a_rerun_reason(evaluated) -> None:
    paths = evaluated["paths"]
    done = run_cli(
        "evaluate",
        "--round", ROUND,
        *paths_args(paths),
        "--store-root", str(evaluated["mount"]),
        "--out-root", str(paths["out"]),
        home=paths["home"],
    )  # fmt: skip
    assert done.returncode == 3 and "--rerun-reason" in done.stderr
    assert len(events(paths["journal"], evaluate.OFFICIAL_EVALUATED)) == len(TEAMS)


@needs_bwrap
def test_a_step_told_another_final_than_the_evaluation_refuses(evaluated, tmp_path) -> None:
    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    before = len(journal.read(path))
    for command in (["rank", "--store-root", str(evaluated["mount"])], ["publish"], ["critic"]):
        done = run_cli(
            command[0], "--round", ROUND, "--final", *paths_args(paths, path), *command[1:],
            home=paths["home"],
        )  # fmt: skip
        assert done.returncode == 3 and "final=False" in done.stderr, command  # review M1
    assert len(journal.read(path)) == before


@needs_bwrap
def test_a_faulted_team_is_never_ranked_around(evaluated, tmp_path) -> None:
    """Ruling R-RANK-COMPLETE (review I1): a re-run that faulted leaves the team without a
    current result; rank, publish and the packet refuse, naming it, and journal nothing."""

    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    common = [*paths_args(paths, path), "--store-root", str(evaluated["mount"])]
    ranked = run_cli("rank", "--round", ROUND, *common, "--for-round", "r2", home=paths["home"])
    assert ranked.returncode == 0, ranked.stderr
    journal.append(
        path,
        journal.INCIDENT,
        {"round_id": ROUND, "team": "team-02", "kind": "organizer_fault", "detail": "bwrap died"},
    )
    before = len(journal.read(path))
    again = run_cli("rank", "--round", ROUND, *common, "--for-round", "r2", home=paths["home"])
    assert again.returncode == 3 and "team-02" in again.stderr and "repair" in again.stderr
    published = run_cli("publish", "--round", ROUND, *paths_args(paths, path), home=paths["home"])
    assert published.returncode == 3 and "team-02" in published.stderr
    packet = run_cli(
        "packet", "--round", ROUND, "--journal", str(path), "--out", str(tmp_path / "p.json"),
        "--witness-out", str(paths["witness"]), script=DECIDE,
    )  # fmt: skip
    assert packet.returncode == 3 and "team-02" in packet.stderr
    assert len(journal.read(path)) == before
    assert not (tmp_path / "p.json").exists()


@needs_bwrap
def test_references_from_another_mount_are_refused(evaluated, generation, tmp_path) -> None:
    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    other = make_fixture_mount(generation, "2023-04-03")  # another mount of the generation
    before = len(journal.read(path))
    done = run_cli(
        "rank", "--round", ROUND, *paths_args(paths, path), "--store-root", str(other),
        "--for-round", "r2", home=paths["home"],
    )  # fmt: skip
    assert done.returncode == 3 and "same mount" in done.stderr  # review M9
    assert len(journal.read(path)) == before


@needs_bwrap
def test_a_round_evaluated_again_after_ranking_must_be_ranked_again(evaluated, tmp_path):
    """The packet and the publication pin to the evaluations ``is_ranked`` ranked: a newer
    evaluation (same evaluator, legal) refuses both until the round is ranked again."""

    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    common = paths_args(paths, path)
    mount = ["--store-root", str(evaluated["mount"]), "--for-round", "r2"]
    assert run_cli("rank", "--round", ROUND, *common, *mount, home=paths["home"]).returncode == 0
    latest = events(path, evaluate.OFFICIAL_EVALUATED)[-1]
    rerun = tmp_path / "attempt-99"
    shutil.copytree(latest["out_dir"], rerun)
    card = rerun / "scorecard.json"
    card.chmod(0o644)
    card.write_bytes(card.read_bytes() + b"\n")  # the same run, another scorecard sha256
    journal.append(
        path,
        evaluate.OFFICIAL_EVALUATED,
        {
            **latest,
            "attempt": 99,
            "out_dir": str(rerun),
            "scorecard_sha256": sha(card.read_bytes()),
        },
    )
    packet = run_cli(
        "packet", "--round", ROUND, "--journal", str(path), "--out", str(tmp_path / "p.json"),
        "--witness-out", str(paths["witness"]), script=DECIDE,
    )  # fmt: skip
    assert packet.returncode == 3 and "rank it again" in packet.stderr
    published = run_cli("publish", "--round", ROUND, *common, home=paths["home"])
    assert published.returncode == 3 and "rank it again" in published.stderr
    assert run_cli("rank", "--round", ROUND, *common, *mount, home=paths["home"]).returncode == 0
    packet = run_cli(
        "packet", "--round", ROUND, "--journal", str(path), "--out", str(tmp_path / "p.json"),
        "--witness-out", str(paths["witness"]), script=DECIDE,
    )  # fmt: skip
    assert packet.returncode == 0, packet.stderr


@needs_bwrap
def test_diverge_directives_need_their_target_round(evaluated, tmp_path) -> None:
    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    before = len(journal.read(path))
    done = run_cli(
        "rank", "--round", ROUND, *paths_args(paths, path), "--store-root",
        str(evaluated["mount"]), home=paths["home"],
    )  # fmt: skip
    assert done.returncode == 3 and "--for-round" in done.stderr
    assert len(journal.read(path)) == before  # nothing journaled before every directive can go
    common = [*paths_args(paths, path), "--store-root", str(evaluated["mount"])]
    done = run_cli("rank", "--round", ROUND, *common, "--for-round", "r2", home=paths["home"])
    assert done.returncode == 0, done.stderr
    first = uniqueness.directives_in_force(path, ROUND)
    assert {payload["for_round"] for payload, _ in first} == {"r2"}
    # re-review N8: another target is refused while r2's stand -- before anything is journaled
    before = len(journal.read(path))
    done = run_cli("rank", "--round", ROUND, *common, "--for-round", "r3", home=paths["home"])
    assert done.returncode == 3 and "--retarget" in done.stderr and "['r2']" in done.stderr
    assert len(journal.read(path)) == before
    done = run_cli("rank", "--round", ROUND, *common, "--for-round", ROUND, home=paths["home"])
    assert done.returncode == 3 and len(journal.read(path)) == before  # never the ranked round
    # a round never ranked whose directives stand (say a ranking lost to a crash): the target is
    # checked before the ranking itself is journaled, not after
    (tmp_path / "fresh").mkdir()
    fresh = journal_copy(evaluated, tmp_path / "fresh")
    for payload, _ in first:
        journal.append(fresh, uniqueness.DIRECTIVE_ISSUED, payload)
    standing = len(journal.read(fresh))
    fresh_common = [*paths_args(paths, fresh), "--store-root", str(evaluated["mount"])]
    done = run_cli("rank", "--round", ROUND, *fresh_common, "--for-round", "r3",
                   home=paths["home"])  # fmt: skip
    assert done.returncode == 3 and "--retarget" in done.stderr, done.stderr
    assert len(journal.read(fresh)) == standing and not events(fresh, "is_ranked")
    done = run_cli(
        "rank", "--round", ROUND, *common, "--for-round", "r3", "--retarget", home=paths["home"]
    )
    assert done.returncode == 0, done.stderr
    moved = uniqueness.directives_in_force(path, ROUND)
    assert {payload["for_round"] for payload, _ in moved} == {"r3"}  # never two targets
    assert [p["text"] for p, _ in moved] == [p["text"] for p, _ in first]
    withdrawn = [p for p in events(path, uniqueness.DIRECTIVE_ISSUED) if "withdraws" in p]
    assert sorted(p["withdraws"] for p in withdrawn) == sorted(d for _, d in first)
    assert {p["for_round"] for p in withdrawn} == {"r2"}  # each names the round it targeted


@needs_bwrap
def test_ranking_code_changed_refuses_publish_and_reranks_with_another_state(
    evaluated, tmp_path
) -> None:
    """Ruling R-PIPELINE-FINGERPRINT (re-review N6), the reviewer's two scenarios on isolated
    copies of the sources: ``rank.py`` edited after the ranking, then ``publish`` and ``packet``;
    ``similarity.py`` edited, then ``rank`` again."""

    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    common = paths_args(paths, path)
    rank_args = ["rank", "--round", ROUND, *common, "--store-root", str(evaluated["mount"]),
                 "--for-round", "r2"]  # fmt: skip
    packet = ["packet", "--round", ROUND, "--journal", str(path), "--out", str(tmp_path / "p.json"),
              "--witness-out", str(paths["witness"])]  # fmt: skip
    home = paths["home"]
    assert run_cli(*rank_args, home=home).returncode == 0
    ranked = events(path, "is_ranked")[-1]
    edited = make_mirror(tmp_path / "rank-edited", edit="rank.py", source=evaluated["snapshot"])
    before = len(journal.read(path))
    for args, script in ((["publish", "--round", ROUND, *common], SCRIPT), (packet, DECIDE)):
        done = run_cli(*args, script=script, home=home, mirror=edited)
        assert done.returncode == 3, (args[0], done.stderr)
        assert "ranking code changed: rank again" in done.stderr, done.stderr
    assert len(journal.read(path)) == before  # nothing published, nothing decided
    assert run_cli("publish", "--round", ROUND, *common, home=home).returncode == 0
    # the near-duplicate rule's code edited, then ranked again: another state, never the same
    similar = make_mirror(
        tmp_path / "sim-edited", edit="similarity.py", source=evaluated["snapshot"]
    )
    done = run_cli(*rank_args, home=home, mirror=similar)
    assert done.returncode == 0, done.stderr
    again = events(path, "is_ranked")[-1]
    assert again["state"]["pipeline"]["code_sha256"] != ranked["state"]["pipeline"]["code_sha256"]
    assert again["state_digest"] != ranked["state_digest"]
    assert again["state"]["evaluations"] == ranked["state"]["evaluations"]  # only the code moved
    done = run_cli("publish", "--round", ROUND, *common, home=home)  # the snapshot's code
    assert done.returncode == 3 and "ranking code changed: rank again" in done.stderr
    done = run_cli("publish", "--round", ROUND, *common, home=home, mirror=similar)
    assert done.returncode == 0, done.stderr


def test_a_ranking_that_warrants_none_withdraws_the_standing_directives(
    evaluated, tmp_path, monkeypatch
) -> None:
    """Ruling R-DIVERGE-WITHDRAW through the rank subcommand: a re-rank that warrants no
    directive still needs ``--for-round`` while one stands, and withdraws each (in process: the
    real round's near copy always warrants one, so the warrant is taken away here)."""

    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    common = paths_args(paths, path)
    mount = ["--store-root", str(evaluated["mount"])]
    done = run_cli("rank", "--round", ROUND, *common, *mount, "--for-round", "r2",
                   home=paths["home"])  # fmt: skip
    assert done.returncode == 0, done.stderr
    standing = uniqueness.directives_in_force(path, ROUND, for_round="r2")
    assert standing
    recorded = events(path, evaluate.OFFICIAL_EVALUATED)[-1]["evaluator"]
    use_code(monkeypatch, recorded["code_sha256"])  # this process is the evaluator that ran
    monkeypatch.setattr(evaluate, "policy_sha256", lambda: recorded["policy_sha256"])
    monkeypatch.setattr(jail, "STAGE_ROOT", paths["home"] / ".top40v8-stage")
    monkeypatch.setattr(uniqueness, "diverge_directives", lambda *args, **kwargs: {})
    monkeypatch.setattr(CLI.loadguard, "check", lambda: None)  # pytest imported v8 first
    use_pipeline(monkeypatch, "in-process")  # its own ranking: the worktree's code may move
    before = len(journal.read(path))
    assert CLI.main(["rank", "--round", ROUND, *common, *mount]) == 3
    assert len(journal.read(path)) == before  # refused before anything is journaled
    assert CLI.main(["rank", "--round", ROUND, *common, *mount, "--for-round", "r2"]) == 0
    assert uniqueness.directives_in_force(path, ROUND, for_round="r2") == []
    withdrawals = [p for p in events(path, uniqueness.DIRECTIVE_ISSUED) if "withdraws" in p]
    assert sorted(p["withdraws"] for p in withdrawals) == sorted(d for _, d in standing)
    assert events(path, "is_ranked")[-1]["directives"] == {}
    for payload, _ in standing:
        notice = json.loads(
            (lane_of(paths, payload["team"]) / f"DIRECTIVE-diverge-{ROUND}.json").read_text()
        )
        assert notice["withdrawn"] is True and notice["text"] is None


def test_fake_review_is_refused_on_the_tournament_journal_through_any_alias(tmp_path) -> None:
    """Re-review N3: run from an isolated mirror, whose tournament journal is its own, so a
    regression of the guard can never write into the real one."""

    mirror = make_mirror(tmp_path / "mirror")
    real = mirror / "tournament" / "top40-v8" / "private" / "journal.jsonl"
    real.parent.mkdir(parents=True)
    journal.initialize(real)
    hard = tmp_path / "hard.jsonl"
    os.link(real, hard)
    soft = tmp_path / "soft.jsonl"
    soft.symlink_to(real)
    reply = tmp_path / "reply.json"
    reply.write_text('{"findings": []}')
    relative = os.path.relpath(real, ROOT)  # the CLI runs with cwd=ROOT
    for alias in (str(real), str(hard), str(soft), relative):
        done = run_cli(
            "critic", "--round", ROUND, "--journal", alias, "--fake-review", str(reply),
            mirror=mirror,
        )  # fmt: skip
        assert done.returncode == 3 and "never the tournament journal" in done.stderr, alias
    assert real.read_bytes() == b""  # nothing written, nothing even read
    other = tmp_path / "other.jsonl"
    journal.initialize(other)
    done = run_cli(
        "critic", "--round", ROUND, "--journal", str(other), "--fake-review", str(reply),
        mirror=mirror,
    )  # fmt: skip
    assert "never the tournament journal" not in done.stderr  # another journal is let through


@needs_bwrap
def test_code_changed_since_evaluation_refuses_rank_publish_and_packet(evaluated, tmp_path):
    """Ruling R-FINGERPRINT-LIVE (re-review N2): every team evaluated, then an engine source
    edited (an isolated mirror) and nothing re-run -- rank, publish and the packet refuse."""

    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    common = paths_args(paths, path)
    mount = ["--store-root", str(evaluated["mount"]), "--for-round", "r2"]
    ranked = run_cli("rank", "--round", ROUND, *common, *mount, home=paths["home"])
    assert ranked.returncode == 0, ranked.stderr
    mirror = make_mirror(tmp_path / "mirror", edit="engine.py", source=evaluated["snapshot"])
    before = len(journal.read(path))
    message = "code changed since evaluation: re-evaluate every team"
    for args, script in (
        (["rank", "--round", ROUND, *common, *mount], SCRIPT),
        (["publish", "--round", ROUND, *common], SCRIPT),
        (["packet", "--round", ROUND, "--journal", str(path), "--out", str(tmp_path / "p.json"),
          "--witness-out", str(paths["witness"])], DECIDE),
    ):  # fmt: skip
        done = run_cli(*args, script=script, home=paths["home"], mirror=mirror)
        assert done.returncode == 3 and message in done.stderr, (args[0], done.stderr)
    assert len(journal.read(path)) == before
    assert not (tmp_path / "p.json").exists()
    clean = evaluated["snapshot"]  # the very sources the round was evaluated with: all is well
    done = run_cli("publish", "--round", ROUND, *common, home=paths["home"], mirror=clean)
    assert done.returncode == 0, done.stderr


@needs_bwrap
def test_the_operators_chain_critic_confirm_rank_publish_packet_rescind(evaluated, tmp_path):
    """Review M4, re-review N1 and N4: every subcommand the operator runs after evaluate, as
    subprocesses, on the real round (the critic on a scripted reply: claude is never launched).
    A ruling after ``rank`` forces a re-rank before anything is published or decided; the
    directives in force are always exactly the latest ranking's."""

    paths = evaluated["paths"]
    path = journal_copy(evaluated, tmp_path)
    common = paths_args(paths, path)
    mount = ["--store-root", str(evaluated["mount"])]
    reply = tmp_path / "reply.json"
    reply.write_text(json.dumps({"findings": [{
        "kind": "counter_threshold", "severity": "violation", "attribution": "strategy",
        "evidence": "line 1 counts calls", "lines": [1]}]}))  # fmt: skip
    home = paths["home"]
    packet_path = tmp_path / "packet.json"
    packet_args = ["packet", "--round", ROUND, "--journal", str(path), "--out", str(packet_path),
                   "--witness-out", str(paths["witness"])]  # fmt: skip

    def cli(*args: str, script: Path = SCRIPT):
        done = run_cli(*args, script=script, home=home)
        assert done.returncode == 0, (args, done.stderr)
        return done

    def refused_until_ranked() -> None:  # R-RANK-STATE
        for args, script in (
            (["publish", "--round", ROUND, *common], SCRIPT),
            (packet_args, DECIDE),
        ):
            done = run_cli(*args, script=script, home=home)
            assert done.returncode == 3 and "rank it again" in done.stderr, (args[0], done.stderr)

    def rank_and_check() -> dict:
        cli("rank", "--round", ROUND, *common, *mount, "--for-round", "r2")
        ranking = events(path, "is_ranked")[-1]
        in_force = {
            payload["team"]: payload["text"]
            for payload, _ in uniqueness.directives_in_force(path, ROUND, for_round="r2")
        }
        assert in_force == ranking["directives"]  # R-DIVERGE-WITHDRAW
        return ranking

    cli("critic", "--round", ROUND, *common, "--fake-review", str(reply))
    reviews = {e["team"]: e for e in events(path, critic.CRITIC_REVIEWED)}
    assert sorted(reviews) == sorted(TEAMS)
    assert reviews["team-01"]["argv"] == ["fake-review", str(reply)]
    assert reviews["team-01"]["data_findings"] == []  # it reads the bars it declares
    assert [f["kind"] for f in reviews["team-02"]["data_findings"]] == ["declared_unread_source"]
    first = rank_and_check()
    tiers = {item["team"]: item for item in first["ranked"]}
    cli("publish", "--round", ROUND, *common)
    # N6: published exactly as ranked -- the organizer's canonical board in the ranking's order,
    # and each team's own row (lanes see the rows shuffled) at its ranked position
    canonical = events(path, publish.LEADERBOARD_PUBLISHED)[-1]["rows"]
    assert [row["tier"] for row in canonical] == [item["tier"] for item in first["ranked"]]
    for position, item in enumerate(first["ranked"]):
        board = json.loads((lane_of(paths, item["team"]) / f"LEADERBOARD-{ROUND}.json").read_text())
        (own,) = [row for row in board["rows"] if row["you"]]
        assert {k: v for k, v in own.items() if k != "you"} == canonical[position]
        card = json.loads((lane_of(paths, item["team"]) / f"SCORECARD-{ROUND}.json").read_text())
        assert card["ranked"]["tier"] == item["tier"] and card["ranked"]["reason"] == item["reason"]
    cli(*packet_args, script=DECIDE)
    wrong = run_cli(
        "confirm", "--round", ROUND, *common, "--team", "team-01", "--finding", "9",
        "--attribution", "strategy", "--reason", "x", home=home,
    )  # fmt: skip
    assert wrong.returncode == 3 and "finding must be 1 to" in wrong.stderr  # never a traceback
    confirmed = cli(
        "confirm", "--round", ROUND, *common, "--team", "team-01", "--finding", "1",
        "--attribution", "strategy", "--reason", "Line 1 counts calls past the window.",
    )  # fmt: skip
    confirmation = confirmed.stdout.strip().rsplit(" ", 1)[-1]
    refused_until_ranked()  # the confirmation changes a tier: rank again first
    ranking = rank_and_check()
    tiers = {item["team"]: item for item in ranking["ranked"]}
    assert tiers["team-01"]["tier"] == "C"
    assert "Line 1 counts calls past the window." in tiers["team-01"]["reason"]
    assert ranking["finalists"] == ["team-02"] and ranking["unscored"] == {}
    assert sorted(ranking["evaluations"]) == sorted(TEAMS) and ranking["fingerprint"]
    assert (
        ranking["state"]["confirmations"] == [confirmation] and ranking["state"]["rescinds"] == []
    )
    # the near copy ranks below its partner now: it is told to diverge, for round r2
    assert ranking["directives"] == {"team-01": ranking["directives"]["team-01"]}
    assert dict(POLICY.taxonomy.families)["F03"] in ranking["directives"]["team-01"]
    directive = json.loads(
        (lane_of(paths, "team-01") / f"DIRECTIVE-diverge-{ROUND}.json").read_text()
    )
    assert directive["for_round"] == "r2" and not directive["withdrawn"]
    # run again (after a crash, say): nothing journaled twice
    before = len(journal.read(path))
    again = cli("rank", "--round", ROUND, *common, *mount, "--for-round", "r2")
    assert "ranked already" in again.stdout and len(journal.read(path)) == before
    cli("publish", "--round", ROUND, *common)
    card = json.loads((lane_of(paths, "team-01") / f"SCORECARD-{ROUND}.json").read_text())
    assert card["ranked"]["tier"] == "C" and "confirmed critic finding" in card["ranked"]["reason"]
    board = json.loads((lane_of(paths, "team-02") / f"LEADERBOARD-{ROUND}.json").read_text())
    assert [row["name"] for row in board["references"]] == [
        "ref-long-top10", "ref-long-top20", "btc-buy-and-hold"]  # fmt: skip
    cli(*packet_args, script=DECIDE)
    packet = json.loads(packet_path.read_text())
    assert packet["unscored"] == {} and packet["faults"] == {}
    assert packet["demotions"]["team-01"][0]["record_sha256"] == confirmation
    assert packet["demotions"]["team-01"][0]["reason"] == "Line 1 counts calls past the window."
    rows = {row["team"]: row for row in packet["teams"]}
    assert rows["team-01"]["tier"] == "C"  # the packet's tier and its rulings agree
    assert rows["team-02"]["critic"]["unconfirmed_violations"][0]["finding"]["lines"] == [1]
    assert rows["team-01"]["scorecard_sha256"] == ranking["evaluations"]["team-01"][
        "scorecard_sha256"]  # fmt: skip
    # R-RESCIND: withdrawn, verbatim -- and nothing published or decided until ranked again
    rescinded = cli("rescind", "--round", ROUND, *common, "--confirmation", confirmation,
                    "--reason", "The counter is a 4-week cadence: allowed.")  # fmt: skip
    rescind = rescinded.stdout.strip().rsplit(" ", 1)[-1]
    refused_until_ranked()
    restored_ranking = rank_and_check()
    # the state records the rulings it was ranked on: no confirmation in force, the rescind
    assert restored_ranking["state"]["confirmations"] == []
    assert restored_ranking["state"]["rescinds"] == [rescind]
    restored = {i["team"]: i for i in restored_ranking["ranked"]}["team-01"]
    assert restored["tier"] == {i["team"]: i for i in first["ranked"]}["team-01"]["tier"]
    assert restored_ranking["directives"] == first["directives"]  # back to the first ranking's
    cli("publish", "--round", ROUND, *common)
    card = json.loads((lane_of(paths, "team-01") / f"SCORECARD-{ROUND}.json").read_text())
    assert card["ranked"]["tier"] != "C"
    cli(*packet_args, script=DECIDE)
    packet = json.loads(packet_path.read_text())
    assert packet["demotions"] == {} and packet["rescinds"][0]["record_sha256"] == confirmation


# --------------------------------------------------------------------------------------------------
# which submission: the runner's counted receipt, the witness's count


def test_an_open_round_is_refused_by_the_cli_before_anything_runs(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "x = 1\n"})
    open_round(paths["journal"], "r2", ["team-01"])
    done = run_cli(
        "evaluate", "--round", "r2", *paths_args(paths),
        "--store-root", str(tmp_path / "nowhere"), "--out-root", str(paths["out"]),
    )  # fmt: skip
    assert done.returncode == 3 and "not closed" in done.stderr
    assert not events(paths["journal"], evaluate.OFFICIAL_EVALUATED, "r2")


def test_the_counted_candidate_and_the_witnessed_trial_count(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n", "team-02": "b = 2\n"})
    found, unscored = round_submissions(
        paths["journal"], ROUND, rounds_dir=paths["rounds"], witness_out=paths["witness"]
    )
    assert unscored == {}
    first = found["team-01"]
    assert first.candidate_sha == sha("a = 1\n")
    assert (first.candidate_dir / kit.STRATEGY).read_text() == "a = 1\n"
    assert first.trial_count == TRIALS["team-01"] and found["team-02"].trial_count == 5
    assert first.round_id == ROUND and not first.carried and first.receipt_sha256


def test_a_refuted_or_pending_receipt_never_counts(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n"})
    path = paths["journal"]
    open_round(path, "r2", ["team-01", "team-02"])
    late = runner_copy(paths["rounds"], "r2", "team-01", "late = 1\n")
    receipt(path, "r2", "team-01", late, counts=False, confirmed=None)  # late: never counts
    pending = runner_copy(paths["rounds"], "r2", "team-02", "p = 1\n")
    first = receipt(path, "r2", "team-02", pending, counts=None, confirmed=None)
    receipt(path, "r2", "team-02", pending, rejudged_of=first, counts=False, confirmed=False)
    witness(paths["witness"], "team-02", 1)
    close(path, "r2")
    found, unscored = round_submissions(
        path, "r2", rounds_dir=paths["rounds"], witness_out=paths["witness"]
    )
    assert found == {}
    assert set(unscored) == {"team-01", "team-02"}


def test_a_rejudged_receipt_counts_by_its_final_verdict(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n"})
    path = paths["journal"]
    open_round(path, "r2", ["team-01"])
    digest = runner_copy(paths["rounds"], "r2", "team-01", "c = 3\n")
    first = receipt(path, "r2", "team-01", digest, counts=None, confirmed=None)
    receipt(path, "r2", "team-01", digest, rejudged_of=first, counts=True, confirmed=True)
    close(path, "r2")
    found, _ = round_submissions(
        path, "r2", rounds_dir=paths["rounds"], witness_out=paths["witness"]
    )
    assert found["team-01"].candidate_sha == digest


def test_a_pending_receipt_in_a_closed_round_is_refused(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    open_round(path, ROUND, ["team-01"])
    receipt(path, ROUND, "team-01", sha("x"), counts=None, confirmed=None)
    close(path, ROUND)
    with pytest.raises(EvaluationRefused, match="pending"):
        round_submissions(path, ROUND, rounds_dir=tmp_path, witness_out=tmp_path)


def test_the_final_round_lets_an_earlier_submission_stand(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n", "team-02": "b = 2\n"})
    path = paths["journal"]
    open_round(path, "r2", ["team-01", "team-02"])
    newer = runner_copy(paths["rounds"], "r2", "team-02", "b = 3\n")
    receipt(path, "r2", "team-02", newer)
    close(path, "r2")
    kwargs = {"rounds_dir": paths["rounds"], "witness_out": paths["witness"]}
    found, unscored = round_submissions(path, "r2", **kwargs)
    assert set(found) == {"team-02"} and set(unscored) == {"team-01"}
    found, unscored = round_submissions(path, "r2", final=True, **kwargs)
    assert unscored == {}
    assert found["team-01"].carried and found["team-01"].round_id == ROUND
    assert found["team-01"].candidate_sha == sha("a = 1\n")
    assert not found["team-02"].carried and found["team-02"].candidate_sha == newer


def test_an_unwitnessed_or_broken_ledger_is_refused(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n"})
    copy = rounds.witness_copy(paths["witness"], "team-01")
    kwargs = {"rounds_dir": paths["rounds"], "witness_out": paths["witness"]}
    copy.write_text(copy.read_text().replace('"IS"', '"XX"', 1))
    with pytest.raises(EvaluationRefused, match="does not verify"):
        round_submissions(paths["journal"], ROUND, **kwargs)
    copy.unlink()
    with pytest.raises(EvaluationRefused, match="unknown, not zero"):
        round_submissions(paths["journal"], ROUND, **kwargs)


def test_a_candidate_copy_that_is_not_the_submission_is_refused(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n"})
    target = paths["rounds"] / ROUND / "harvest" / "team-01" / "candidates" / sha("a = 1\n")
    (target / kit.STRATEGY).write_text("a = 2\n")
    with pytest.raises(EvaluationRefused, match="does not hash"):
        round_submissions(
            paths["journal"], ROUND, rounds_dir=paths["rounds"], witness_out=paths["witness"]
        )


# --------------------------------------------------------------------------------------------------
# the harvest: the runner's lane reads


def stage_of(tmp_path: Path, team: str = "team-01", token: str = "a" * 32) -> TeamStage:
    root = tmp_path / token
    (root / "lane" / kit.OUTBOX).mkdir(parents=True)
    (root / "lane" / kit.CANDIDATES).mkdir(parents=True)
    return TeamStage(team=team, token=token, root=root, mount_id="b" * 64)


def plant(stage: TeamStage, source: str, *, named: str | None = None) -> str:
    digest = sha(source)
    directory = stage.lane / kit.CANDIDATES / (named or digest)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / kit.STRATEGY).write_text(source)
    ref = {"sequence": 1, "digest": "c" * 64}
    body = {
        "schema": kit.SUBMISSION_SCHEMA,
        "candidate_sha": named or digest,
        "ledger_begin": ref,
        "ledger_end": {"sequence": 2, "digest": "d" * 64},
        "metrics": {"sharpe_2x": 99.0},
    }
    (stage.lane / kit.OUTBOX / kit.SUBMISSION).write_text(json.dumps(body))
    return named or digest


def test_harvest_copies_the_receipt_and_its_candidate(tmp_path) -> None:
    stage = stage_of(tmp_path)
    assert harvest(stage, tmp_path / "org") is None  # no receipt yet
    digest = plant(stage, "print(1)\n")
    taken = harvest(stage, tmp_path / "org")
    assert taken is not None and taken.team == "team-01" and taken.candidate_sha == digest
    assert taken.candidate_dir == tmp_path / "org" / "team-01" / digest
    assert sorted(p.name for p in taken.candidate_dir.iterdir()) == [kit.STRATEGY]
    data = (stage.lane / kit.OUTBOX / kit.SUBMISSION).read_bytes()
    assert taken.receipt_sha256 == sha(data)
    assert (tmp_path / "org" / "team-01" / "receipts" / f"{sha(data)}.json").read_bytes() == data
    assert taken.trial_count is None and taken.round_id is None


def test_harvest_refuses_a_linked_receipt_or_candidate(tmp_path) -> None:
    stage = stage_of(tmp_path)
    digest = plant(stage, "print(1)\n")
    outside = tmp_path / "outside.json"
    receipt_path = stage.lane / kit.OUTBOX / kit.SUBMISSION
    outside.write_bytes(receipt_path.read_bytes())
    receipt_path.unlink()
    receipt_path.symlink_to(outside)
    with pytest.raises(HarvestError, match="invalid team artifact"):
        harvest(stage, tmp_path / "org")
    receipt_path.unlink()
    plant(stage, "print(1)\n")
    candidate = stage.lane / kit.CANDIDATES / digest / kit.STRATEGY
    (tmp_path / "real.py").write_text("print(1)\n")
    candidate.unlink()
    candidate.symlink_to(tmp_path / "real.py")
    with pytest.raises(HarvestError, match="invalid team artifact"):
        harvest(stage, tmp_path / "org")
    assert not (tmp_path / "org" / "team-01" / digest).exists()


def test_harvest_refuses_a_candidate_that_is_not_its_name(tmp_path) -> None:
    stage = stage_of(tmp_path)
    plant(stage, "print(1)\n", named="e" * 64)
    with pytest.raises(HarvestError, match="does not hash"):
        harvest(stage, tmp_path / "org")
    (stage.lane / kit.OUTBOX / kit.SUBMISSION).write_text("{not json")
    with pytest.raises(HarvestError, match="refused"):
        harvest(stage, tmp_path / "org")


def test_harvest_takes_the_counted_candidate_not_the_latest_receipt(tmp_path) -> None:
    stage = stage_of(tmp_path)
    counted = plant(stage, "counted = 1\n")
    plant(stage, "later = 1\n")  # a later receipt names another candidate
    taken = harvest(stage, tmp_path / "org", candidate_sha=counted)
    assert taken is not None and taken.candidate_sha == counted
    with pytest.raises(HarvestError, match="holds no"):
        harvest(stage, tmp_path / "org", candidate_sha="f" * 64)


def test_a_missing_runner_copy_is_harvested_from_the_lane(tmp_path) -> None:
    stage = stage_of(tmp_path)
    digest = plant(stage, "lane = 1\n")
    path = tmp_path / "journal.jsonl"
    open_round(path, ROUND, ["team-01"])
    receipt(path, ROUND, "team-01", digest)
    close(path, ROUND)
    witness(tmp_path / "witness", "team-01", 1)
    kwargs = {"rounds_dir": tmp_path / "rounds", "witness_out": tmp_path / "witness"}
    with pytest.raises(EvaluationRefused, match="no stage was given"):
        round_submissions(path, ROUND, **kwargs)
    found, _ = round_submissions(
        path, ROUND, stages={"team-01": stage}, organizer_dir=tmp_path / "org", **kwargs
    )
    assert found["team-01"].candidate_dir == tmp_path / "org" / "team-01" / digest


# --------------------------------------------------------------------------------------------------
# evaluate_round's own logic, with a fake evaluator


def fake_result(out_dir: Path, team: str, candidate: str, **kwargs) -> OfficialResult:
    """A result as the official evaluator publishes one, with stand-in artifacts: every file of
    ``official.ARTIFACTS``, the scorecard recording each one's sha256, so the journal's view
    (``load_result``) reads it through its real, verifying path."""

    assert out_dir.is_dir() and not any(out_dir.iterdir())  # fresh and empty, as official needs
    score = Score(team, candidate, "A", 1.0, 0.5, 0.1, 5, 1.2, 0.3, 0.9, "")
    integrity = kwargs.pop(
        "integrity", IntegrityReport(True, (), (), (), 0.1, "integrity full: passed")
    )
    artifacts = {}
    for name in ARTIFACTS:
        if name != "scorecard.json":
            (out_dir / name).write_bytes(f"{team} {name}".encode())
            artifacts[name] = {"path": name, "sha256": sha((out_dir / name).read_bytes())}
    card = {
        "team": team,
        "out_dir": str(out_dir),  # each attempt's scorecard is its own
        "policy_sha256": policy_sha256(),
        "stage": "is",
        "candidate_sha": candidate,
        "stream_sha": "ef" * 32,
        "summary_1x": {},
        "summary_2x": {},
        "score": score.as_dict(),
        "integrity": integrity.as_dict(),
        "artifacts": artifacts,
    }
    (out_dir / "scorecard.json").write_text(json.dumps(card))
    paths = {name: str(out_dir / name) for name in ARTIFACTS}
    return OfficialResult(Stage.IS, candidate, "ef" * 32, {}, {}, score, integrity, paths, **kwargs)


class FakeEvaluator:
    def __init__(self, *, faults=(), decisions=4, warning=None, integrity=None, seen=None):
        self.calls: list[dict] = []
        self.faults = set(faults)
        self.decisions = decisions
        self.warning = warning
        self.integrity = integrity
        self.seen = seen

    def __call__(self, candidate_dir, **kwargs) -> OfficialResult:
        self.calls.append({"candidate_dir": candidate_dir, **kwargs})
        if self.seen is not None:
            self.seen.append(tempfile.gettempdir())
        team = kwargs["team"]
        for _ in range(self.decisions):
            broker._note_decision()
        broker._note_request("funding", True)
        if team in self.faults:
            raise OrganizerFault("the launcher failed", stage=Stage.IS, team=team, stderr="bwrap")
        extra = {} if self.integrity is None else {"integrity": self.integrity}
        sha_ = sha((candidate_dir / kit.STRATEGY).read_bytes())
        return fake_result(kwargs["out_dir"], team, sha_, durability_warning=self.warning, **extra)


def stand_in_store(tmp_path: Path) -> Path:
    """A frozen store whose manifest reads, for a run with a stand-in evaluator (which reads no
    data): ``evaluate_round`` always reads the store root's manifest (gaps fix round 4, R3)."""

    return make_fixture_store(tmp_path / "stand-in-store")


def submissions_for(tmp_path: Path, teams=("team-01", "team-02", "team-03")) -> dict:
    paths = closed_round(tmp_path, {team: f"name = {team!r}\n" for team in teams})
    found, _ = round_submissions(
        paths["journal"], ROUND, rounds_dir=paths["rounds"], witness_out=paths["witness"]
    )
    return {"paths": paths, "submissions": found, "store": stand_in_store(tmp_path)}


def run_fake(setup: dict, fake, **kwargs) -> dict:
    return evaluate_round(
        ROUND,
        submissions=setup["submissions"],
        store_root=setup["store"],
        out_root=setup["paths"]["out"],
        journal=setup["paths"]["journal"],
        evaluator=fake,
        **kwargs,
    )


def test_evaluations_run_one_at_a_time_in_the_salted_order(tmp_path) -> None:
    setup = submissions_for(tmp_path)
    fake = FakeEvaluator()
    results = run_fake(setup, fake)
    order = rounds.salted_order(["team-01", "team-02", "team-03"], SALT)
    assert [call["team"] for call in fake.calls] == order
    assert sorted(results) == sorted(order)
    for call in fake.calls:
        assert call["stage"] is Stage.IS and call["integrity_mode"] == "full"
        assert call["freeze_record"] is None
        assert call["cpus"] == tuple(POLICY.host.organizer_cpus)
        assert call["trial_count"] == setup["submissions"][call["team"]].trial_count
        assert call["out_dir"].name == "attempt-01"
    payloads = events(setup["paths"]["journal"], evaluate.OFFICIAL_EVALUATED)
    assert [p["team"] for p in payloads] == order
    assert all(p["data_read"]["answered"] == {"funding": 1} for p in payloads)


def test_an_organizer_fault_is_an_incident_never_a_score(tmp_path) -> None:
    setup = submissions_for(tmp_path)
    with pytest.raises(RoundFaulted) as raised:
        run_fake(setup, FakeEvaluator(faults={"team-02"}))
    assert set(raised.value.faults) == {"team-02"}
    assert sorted(raised.value.results) == ["team-01", "team-03"]  # the others still ran
    path = setup["paths"]["journal"]
    assert "team-02" not in {p["team"] for p in events(path, evaluate.OFFICIAL_EVALUATED)}
    assert "team-02" not in {p["team"] for p in events(path, evaluate.INTEGRITY_CHECKED)}
    incidents = [p for p in events(path, journal.INCIDENT) if p["kind"] == "organizer_fault"]
    assert len(incidents) == 1 and incidents[0]["team"] == "team-02"
    assert incidents[0]["stderr"] == "bwrap" and incidents[0]["attempt"] == 1
    # repaired: the team runs again into a fresh attempt directory
    again = {"team-02": setup["submissions"]["team-02"]}
    fake = FakeEvaluator()
    run_fake({**setup, "submissions": again}, fake, rerun_reason="launcher repaired")
    assert fake.calls[0]["out_dir"].name == "attempt-02"
    last = events(path, evaluate.OFFICIAL_EVALUATED)[-1]
    assert last["team"] == "team-02" and last["rerun_reason"] == "launcher repaired"


def test_a_strategy_linked_failure_is_journaled_with_its_attribution(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    failing = IntegrityReport(
        False,
        (Finding("clock-read", 3, "time.time()"),),
        ("2021-04-05T00:00:00+00:00",),
        (CheckReport("calendar_shift", False, 26, "books differ"), CheckReport("x", True, 1, "")),
        0.2,
        "integrity full: FAILED",
    )
    run_fake(setup, FakeEvaluator(integrity=failing))
    checked = events(setup["paths"]["journal"], evaluate.INTEGRITY_CHECKED)[0]
    assert checked["passed"] is False and checked["attribution"] == "strategy"
    assert checked["failed"] == ["source_review", "invalid_weeks", "calendar_shift"]


def test_a_durability_warning_is_an_incident(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    run_fake(setup, FakeEvaluator(warning="the rename was not flushed"))
    found = [
        p
        for p in events(setup["paths"]["journal"], journal.INCIDENT)
        if p["kind"] == "durability_warning"
    ]
    assert len(found) == 1 and found[0]["team"] == "team-01"
    payload = events(setup["paths"]["journal"], evaluate.OFFICIAL_EVALUATED)[0]
    assert payload["durability_warning"] == "the rename was not flushed"


def test_temporary_directories_are_the_organizers_and_leftovers_are_swept(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    out = setup["paths"]["out"]
    private = out / evaluate.TMP
    private.mkdir(parents=True, mode=0o700)
    left = private / "t8-official-killed"
    (left / "frozen").mkdir(parents=True)
    (left / "frozen").chmod(0o555)
    staging = out / ROUND / "team-01" / ".attempt-01.staging-xyz"
    staging.mkdir(parents=True)
    keep = out / ROUND / "team-01" / "notes.txt"
    keep.write_text("kept")
    seen: list[str] = []
    before = tempfile.gettempdir()
    run_fake(setup, FakeEvaluator(seen=seen))
    assert seen == [str(private)]  # every temporary directory of the run lands in .tmp
    assert tempfile.gettempdir() == before  # and the default is restored
    assert not left.exists() and not staging.exists() and keep.exists()
    swept = [
        p
        for p in events(setup["paths"]["journal"], journal.INCIDENT)
        if p["kind"] == "evaluation_leftovers"
    ]
    assert sorted(swept[0]["swept"]) == [
        f"{evaluate.TMP}/t8-official-killed",
        "team-01/.attempt-01.staging-xyz",
    ]


def test_a_second_evaluation_at_once_is_refused(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    out = setup["paths"]["out"]
    out.mkdir(parents=True)
    fd = os.open(out / evaluate.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fake = FakeEvaluator()
        with pytest.raises(EvaluationRefused, match="another official evaluation"):
            run_fake(setup, fake)
        assert fake.calls == []
    finally:
        os.close(fd)


def test_a_slow_median_decision_is_raised_at_c1_and_no_check_is_cut(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    threshold = POLICY.official.max_median_decision_seconds
    ticks = iter([0.0, 4 * (threshold + 1.0), 100.0, 100.0 + 4 * (threshold + 1.0)])
    fake = FakeEvaluator(decisions=4)
    run_fake(setup, fake, clock=lambda: next(ticks))
    assert all(call["integrity_mode"] == "full" for call in fake.calls)
    found = [
        p
        for p in events(setup["paths"]["journal"], journal.INCIDENT)
        if p["kind"] == "integrity_cost"
    ]
    assert len(found) == 1 and found[0]["cost"]["escalate"] is True
    assert found[0]["cost"]["median_seconds_per_decision"] == pytest.approx(threshold + 1.0)
    assert "C1" in found[0]["detail"]


def test_a_fast_round_raises_nothing(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    ticks = iter([0.0, 1.0])
    run_fake(setup, FakeEvaluator(decisions=4), clock=lambda: next(ticks))
    assert not [
        p
        for p in events(setup["paths"]["journal"], journal.INCIDENT)
        if p["kind"] == "integrity_cost"
    ]
    cost = json.loads((setup["paths"]["out"] / ROUND / evaluate.COST).read_text())
    assert cost["median_seconds_per_decision"] == 0.25
    assert cost["projected_field_seconds"] == pytest.approx(0.25 * 4 * len(POLICY.teams))


def test_the_cost_is_the_median_team_projected_for_the_whole_field() -> None:
    cost = evaluate.cost_report(
        {"team-01": (30.0, 10), "team-02": (10.0, 10), "team-03": (2000.0, 1000)}
    )
    assert cost.seconds_per_decision == {"team-01": 3.0, "team-02": 1.0, "team-03": 2.0}
    assert cost.median_seconds_per_decision == 2.0  # the middle team: not the mean, not the max
    assert cost.decisions_per_team == 10.0
    assert (
        cost.projected_field_seconds
        == 2.0 * 10 * len(POLICY.teams)
        == cost.as_dict()["projected_field_seconds"]
    )
    assert cost.field_teams == len(POLICY.teams) and not cost.escalate


def test_cost_report_at_the_threshold_does_not_escalate() -> None:
    threshold = POLICY.official.max_median_decision_seconds
    at = evaluate.cost_report({"team-01": (threshold * 10, 10)})
    assert not at.escalate
    above = evaluate.cost_report({"team-01": (threshold * 10 + 0.01, 10)})
    assert above.escalate
    assert evaluate.cost_report({}).median_seconds_per_decision is None
    assert evaluate.cost_report({"team-01": (5.0, 0)}).escalate is False


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"trial_count": None}, "trial count"),
        ({"team": "team-09"}, "is team-09's"),
    ],
)
def test_evaluate_round_refuses_a_submission_it_cannot_price(tmp_path, change, match) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    original = setup["submissions"]["team-01"]
    fields = {**original.__dict__, **change}
    broken = {"team-01": Submission(**fields)}
    fake = FakeEvaluator()
    with pytest.raises(EvaluationRefused, match=match):
        run_fake({**setup, "submissions": broken}, fake)
    assert fake.calls == []


def test_evaluate_round_refuses_a_store_root_with_no_readable_manifest(tmp_path) -> None:
    """Gaps fix round 4, R3: the store root's manifest is always read, before A1 too and with a
    stand-in evaluator: a root without one is refused before anything runs or is journaled."""

    setup = submissions_for(tmp_path, teams=("team-01",))
    path = setup["paths"]["journal"]
    before = len(journal.read(path))
    fake = FakeEvaluator()
    with pytest.raises(EvaluationRefused, match="holds no readable store manifest"):
        run_fake({**setup, "store": tmp_path}, fake)
    assert fake.calls == [] and len(journal.read(path)) == before
    run_fake(setup, fake)  # the stand-in store's manifest reads
    assert len(fake.calls) == 1


def test_evaluate_round_refuses_strangers_and_unknown_rounds(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    stranger = Submission("team-04", sha("x"), tmp_path, trial_count=1)
    with pytest.raises(EvaluationRefused, match="not teams of round"):
        run_fake({**setup, "submissions": {"team-04": stranger}}, FakeEvaluator())
    with pytest.raises(EvaluationRefused, match="never opened"):
        evaluate_round(
            "r9",
            submissions={},
            store_root=setup["store"],
            out_root=tmp_path / "o",
            journal=setup["paths"]["journal"],
            evaluator=FakeEvaluator(),
        )
    with pytest.raises(EvaluationRefused, match="reason"):
        run_fake(setup, FakeEvaluator(), rerun_reason="  ")


def test_a_candidate_copy_changed_after_the_harvest_is_refused(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    directory = setup["submissions"]["team-01"].candidate_dir
    (directory / kit.STRATEGY).write_text("changed = True\n")
    fake = FakeEvaluator()
    with pytest.raises(EvaluationRefused, match="does not hash"):
        run_fake(setup, fake)
    assert fake.calls == []


REAL_CODE = {
    "test_the_code_fingerprint_is_the_official_evaluators_sources",
    "test_the_pipeline_is_what_was_loaded_and_is_on_disk",
    "test_the_pipeline_fingerprint_covers_the_decision_modules",
    "test_the_evaluator_record_covers_libraries_and_the_interpreter",
}


@pytest.fixture(autouse=True)
def stable_code(request, monkeypatch) -> None:
    """In-process evaluations run on a pinned code fingerprint (``use_code``): the live one moves
    whenever anything edits the evaluator's sources, other work in this worktree included."""

    if "evaluated" not in request.fixturenames and request.node.name not in REAL_CODE:
        use_code(monkeypatch, "pinned-code")
        use_pipeline(monkeypatch, "pinned-pipeline")


def use_pipeline(monkeypatch, code: str) -> dict:
    """Pretend the decision pipeline is ``code`` (R-PIPELINE-FINGERPRINT), loaded and on disk."""

    record = {"code_sha256": code, "uv_lock_sha256": "lock", "python": sys.version}
    record = {**record, "fingerprint": sha(json.dumps(record, sort_keys=True).encode())}
    monkeypatch.setattr(rank, "pipeline", lambda src=None: dict(record))
    return record


def use_code(monkeypatch, code: str) -> None:
    """Pretend the evaluator's code is ``code``: on disk and as this process loaded it."""

    monkeypatch.setattr(evaluate, "code_fingerprint", lambda src=None: code)
    loaded = {**evaluate.LOADED_ENVIRONMENT, "code_sha256": code}
    monkeypatch.setattr(evaluate, "LOADED_ENVIRONMENT", loaded)


def current_results_unchecked(setup: dict) -> evaluate.CurrentRound:
    return evaluate.current_results(setup["paths"]["journal"], ROUND, final=False, live=False)


def current(setup: dict, final: bool = False) -> evaluate.CurrentRound:
    return evaluate.current_results(setup["paths"]["journal"], ROUND, final=final)


def test_after_a_code_change_every_team_runs_again(tmp_path, monkeypatch) -> None:
    """Ruling R-EVALUATOR-FINGERPRINT (review I2): the round is current only when every team's
    latest evaluation is by one evaluator and newer than its latest organizer fault."""

    setup = submissions_for(tmp_path)
    use_code(monkeypatch, "code-1")
    run_fake(setup, FakeEvaluator())
    first = current(setup)
    assert sorted(first.results) == ["team-01", "team-02", "team-03"] and first.fingerprint
    # scenario A: an engine fix re-runs every team, and team-02's re-run faults
    use_code(monkeypatch, "code-2")
    with pytest.raises(RoundFaulted):
        run_fake(setup, FakeEvaluator(faults={"team-02"}), rerun_reason="engine fix")
    with pytest.raises(EvaluationRefused) as refused:
        current(setup)
    assert "team-02's latest evaluation faulted" in str(refused.value)
    assert "different evaluators" in str(refused.value)  # its stale pre-fix result is not kept
    # repaired: the same code runs team-02 again, a legal partial re-run
    only = {"team-02": setup["submissions"]["team-02"]}
    run_fake({**setup, "submissions": only}, FakeEvaluator(), rerun_reason="launcher repaired")
    repaired = current(setup)
    assert repaired.fingerprint != first.fingerprint
    assert [p["kind"] for p in repaired.faults["team-02"]] == ["organizer_fault"]  # history kept
    # scenario B: a kit fix re-runs one team only: the round fails closed until all run again
    use_code(monkeypatch, "code-3")
    run_fake({**setup, "submissions": only}, FakeEvaluator(), rerun_reason="kit fix")
    with pytest.raises(EvaluationRefused, match="different evaluators"):
        current(setup)
    run_fake(setup, FakeEvaluator(), rerun_reason="kit fix: every team")
    assert current(setup).fingerprint not in (first.fingerprint, repaired.fingerprint)


def test_code_changed_since_evaluation_refuses_every_step(tmp_path, monkeypatch) -> None:
    """Ruling R-FINGERPRINT-LIVE (re-review N2): a uniformly stale round -- every team
    evaluated, then the evaluator changed, nothing re-run -- is not current."""

    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    loaded = dict(evaluate.LOADED_ENVIRONMENT)

    def as_evaluated(**changes: str) -> None:
        use_code(monkeypatch, "code-1")
        monkeypatch.setattr(
            evaluate, "LOADED_ENVIRONMENT", {**loaded, "code_sha256": "code-1", **changes}
        )

    as_evaluated()
    run_fake(setup, FakeEvaluator())
    assert current(setup).fingerprint
    use_code(monkeypatch, "code-2")  # an engine fix on disk and loaded, no re-run
    with pytest.raises(
        EvaluationRefused, match="code changed since evaluation: re-evaluate every team"
    ):
        current(setup)
    assert current_results_unchecked(setup).fingerprint  # it is the live comparison that refuses
    old_loaded = {**evaluate.LOADED_ENVIRONMENT, "code_sha256": "code-1"}
    monkeypatch.setattr(evaluate, "LOADED_ENVIRONMENT", old_loaded)
    with pytest.raises(EvaluationRefused, match="code changed since evaluation"):
        current(setup)  # on disk alone is enough
    as_evaluated(uv_lock_sha256="another lock")
    with pytest.raises(EvaluationRefused, match=r"\(uv_lock_sha256\)"):
        current(setup)  # a library change in this process, too
    as_evaluated(python="3.99.0 (another interpreter)")
    with pytest.raises(EvaluationRefused, match=r"\(python\)"):
        current(setup)
    as_evaluated()
    assert current(setup).fingerprint  # the evaluator it was evaluated with, again
    monkeypatch.setattr(evaluate, "policy_sha256", lambda: "another policy")
    with pytest.raises(EvaluationRefused, match=r"\(policy_sha256\)"):
        current(setup)


def test_an_evaluator_that_changes_during_a_run_is_never_current(tmp_path, monkeypatch) -> None:
    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    use_code(monkeypatch, "code-1")
    calls = iter(["code-1", "code-1", "code-1", "code-2"])  # team 2's run sees a commit land
    monkeypatch.setattr(evaluate, "code_fingerprint", lambda src=None: next(calls))
    run_fake(setup, FakeEvaluator())
    path = setup["paths"]["journal"]
    changed = [p for p in events(path, journal.INCIDENT) if p["kind"] == "evaluator_changed"]
    order = rounds.salted_order(["team-01", "team-02"], SALT)
    assert [p["team"] for p in changed] == [order[1]] and "code_sha256" in changed[0]["detail"]
    flagged = {p["team"]: p["evaluator"]["changed_during_run"]
               for p in events(path, evaluate.OFFICIAL_EVALUATED)}  # fmt: skip
    assert flagged == {order[0]: False, order[1]: True}
    use_code(monkeypatch, "code-2")
    with pytest.raises(EvaluationRefused, match=f"{order[1]}'s evaluator changed during its run"):
        current(setup)
    # on disk before the run, but not what this process loaded: a worker would run other code
    for name, seen in (("loaded-old", ["code-2", "code-2"]), ("reverted", ["code-2", "code-1"])):
        alone = submissions_for(tmp_path / name, teams=("team-01",))
        use_code(monkeypatch, "code-1")
        calls = iter(seen)
        monkeypatch.setattr(evaluate, "code_fingerprint", lambda src=None, c=calls: next(c))
        run_fake(alone, FakeEvaluator())
        (record,) = events(alone["paths"]["journal"], evaluate.OFFICIAL_EVALUATED)
        assert record["evaluator"]["changed_during_run"] is True, name


def test_the_evaluator_record_covers_libraries_and_the_interpreter(tmp_path) -> None:
    env = evaluate.environment()
    lock = (ROOT / "uv.lock").read_bytes()
    assert env["uv_lock_sha256"] == sha(lock) and env["python"] == sys.version
    assert set(env) == set(evaluate.LOADED_ENVIRONMENT)
    src = tmp_path / "src"
    shutil.copytree(ROOT / "src", src, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "uv.lock").write_bytes(lock + b"\n# another lock\n")
    other = evaluate.environment(src)
    assert other["code_sha256"] == env["code_sha256"]
    assert other["uv_lock_sha256"] != env["uv_lock_sha256"]
    v8 = src / "crypto_trade" / "tournament" / "v8"
    (v8 / "evaluate.py").write_text((v8 / "evaluate.py").read_text() + "\n# set up otherwise\n")
    assert evaluate.code_fingerprint(src) != env["code_sha256"]  # evaluate.py is part of it
    out = tmp_path / "out" / "attempt-01"
    out.mkdir(parents=True)
    result = fake_result(out, "team-01", "a" * 64)
    record = evaluate.evaluator_record(env, result)
    assert record["policy_sha256"] == policy_sha256() and record["changed_during_run"] is False
    assert record["python"] == sys.version and record["uv_lock_sha256"] == env["uv_lock_sha256"]
    assert evaluate.evaluator_record(env, result, changed=True)["fingerprint"] != record[
        "fingerprint"]  # fmt: skip


def test_the_tournament_journal_is_known_through_any_alias(tmp_path, monkeypatch) -> None:
    """Re-review N3: (st_dev, st_ino), as round.py decides it -- never a path string."""

    real = tmp_path / "private" / "journal.jsonl"
    real.parent.mkdir()
    journal.initialize(real)
    monkeypatch.setattr(probes, "JOURNAL", real)
    hard = tmp_path / "hard.jsonl"
    os.link(real, hard)
    soft = tmp_path / "soft.jsonl"
    soft.symlink_to(real)
    monkeypatch.chdir(real.parent)
    for alias in (real, hard, soft, Path("journal.jsonl"), Path("../private/journal.jsonl")):
        assert evaluate.is_tournament_journal(alias), alias
    other = tmp_path / "other.jsonl"
    journal.initialize(other)
    assert not evaluate.is_tournament_journal(other)
    assert not evaluate.is_tournament_journal(tmp_path / "absent.jsonl")
    setup = submissions_for(tmp_path / "round", teams=("team-01",))
    for alias in (hard, soft, Path("journal.jsonl")):
        fake = FakeEvaluator()
        with pytest.raises(EvaluationRefused, match="never the tournament journal"):
            evaluate_round(
                ROUND, submissions=setup["submissions"], store_root=tmp_path,
                out_root=tmp_path / "out", journal=alias, evaluator=fake,
            )  # fmt: skip
        assert fake.calls == []
    assert len(journal.read(real)) == 0


def test_a_round_is_ready_only_with_every_counted_team_evaluated(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    path = setup["paths"]["journal"]
    with pytest.raises(EvaluationRefused, match="team-01 has no official evaluation"):
        current(setup)
    journal.append(
        path,
        journal.INCIDENT,
        {"round_id": ROUND, "team": "team-02", "kind": "organizer_fault", "detail": "x"},
    )
    only = {"team-01": setup["submissions"]["team-01"]}
    run_fake({**setup, "submissions": only}, FakeEvaluator())
    with pytest.raises(EvaluationRefused) as refused:
        current(setup)
    assert "team-02 has no official evaluation after an organizer fault" in str(refused.value)
    assert "team-01" not in str(refused.value)


def test_a_ready_round_names_every_team(tmp_path) -> None:
    paths = closed_round(tmp_path, {"team-01": "a = 1\n", "team-02": "b = 2\n"})
    path = paths["journal"]
    open_round(path, "r2", ["team-01", "team-02", "team-03"])
    newer = runner_copy(paths["rounds"], "r2", "team-02", "b = 3\n")
    receipt(path, "r2", "team-02", newer)
    close(path, "r2")
    witness(paths["witness"], "team-03", 1)
    found, _ = round_submissions(
        path, "r2", rounds_dir=paths["rounds"], witness_out=paths["witness"], final=True
    )
    evaluate_round(
        "r2", submissions=found, store_root=stand_in_store(tmp_path), out_root=paths["out"],
        journal=path, final=True, evaluator=FakeEvaluator(),
    )  # fmt: skip
    ready = evaluate.current_results(path, "r2", final=True)
    assert sorted(ready.results) == ["team-01", "team-02"]
    assert ready.unscored == {"team-03": "no counted submission in this round or an earlier one"}
    assert ready.results["team-01"].payload["submission"]["carried"] is True
    with pytest.raises(EvaluationRefused) as refused:  # the same round told it is not final
        evaluate.current_results(path, "r2", final=False)
    assert "final=True, not final=False" in str(refused.value)
    assert "team-01 has an evaluation but no counted submission" in str(refused.value)
    ranked, finalists = is_ranking(ready.official(), lambda a, b: False)
    payload = ranking_payload("r2", ranked, finalists, final=True, current=ready)
    assert payload["unscored"] == ready.unscored  # is_ranked names every team (R-RANK-COMPLETE)
    assert payload["evaluations"]["team-01"] == {
        "scorecard_sha256": ready.results["team-01"].payload["scorecard_sha256"],
        "attempt": 1,
        "candidate_sha": ready.results["team-01"].result.candidate_sha,
        "carried": True,
    }
    assert payload["fingerprint"] == ready.fingerprint
    with pytest.raises(RankError, match="not of the round's current results"):
        ranking_payload("r2", ranked[:1], finalists[:1], final=True, current=ready)


def test_publishing_pins_to_the_state_that_was_ranked(tmp_path) -> None:
    """Ruling R-RANK-STATE: the ranking records a digest of everything that decides the tiers;
    any change since -- an evaluation, a critic ruling, a team unscored -- refuses."""

    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    run_fake(setup, FakeEvaluator())
    path = setup["paths"]["journal"]
    ready = current(setup)
    with pytest.raises(RankError, match="not ranked"):
        check_ranked(path, ready)

    def ranked_now() -> None:
        state = current(setup)
        scores, chosen = is_ranking(state.official(), lambda a, b: False)
        record_ranking(
            path, ranking_payload(ROUND, scores, chosen, final=False, current=state, journal=path)
        )

    ranked_now()
    assert check_ranked(path, current(setup))["state_digest"]
    # an evaluation since the ranking
    only = {"team-01": setup["submissions"]["team-01"]}
    run_fake({**setup, "submissions": only}, FakeEvaluator(), rerun_reason="launcher repaired")
    with pytest.raises(RankError, match="rank it again"):
        check_ranked(path, current(setup))
    ranked_now()
    # a critic confirmation since the ranking, then a rescind
    review_round(
        ROUND,
        [CriticCase("team-01", current(setup).results["team-01"].result.candidate_sha, "p", 3)],
        review=lambda prompt: '{"findings": []}',
        journal=path,
    )
    journal.append(
        path,
        evaluate.INTEGRITY_CHECKED,
        {
            "round_id": ROUND,
            "team": "team-01",
            "candidate_sha": current(setup).results["team-01"].result.candidate_sha,
            "source": "critic",
            "ruling": "confirm",
            "confirmed": True,
            "attribution": "strategy",
            "reason": "r",
        },
    )
    with pytest.raises(RankError, match="a critic ruling"):
        check_ranked(path, current(setup))
    ranked_now()
    now = current(setup)
    assert check_ranked(path, now)["state"]["confirmations"]
    # every input of the state is pinned, whatever else would or would not catch it
    fault = ({"kind": "organizer_fault", "team": "team-03"},)
    for changed in (
        dataclasses.replace(now, unscored={**now.unscored, "team-03": "no submission"}),
        dataclasses.replace(now, faults={**now.faults, "team-03": fault}),
        dataclasses.replace(now, final=not now.final),
    ):
        with pytest.raises(RankError, match="rank it again"):
            check_ranked(path, changed)


def test_an_evaluation_of_another_candidate_is_not_current(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    run_fake(setup, FakeEvaluator())
    path = setup["paths"]["journal"]
    newer = runner_copy(setup["paths"]["rounds"], ROUND, "team-01", "changed = 1\n")
    receipt(path, ROUND, "team-01", newer, harvested_at=2.0)
    with pytest.raises(EvaluationRefused, match="not of its counted candidate"):
        current(setup)


def test_the_decision_pipeline_is_part_of_the_ranking_state(tmp_path, monkeypatch) -> None:
    """Ruling R-PIPELINE-FINGERPRINT (re-review N6): a ranking records the pipeline that made it
    in its state; another pipeline refuses to publish or decide on it, and ranks to another
    state digest."""

    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    run_fake(setup, FakeEvaluator())
    path = setup["paths"]["journal"]

    def ranked_now() -> dict:
        state = current(setup)
        scores, chosen = is_ranking(state.official(), lambda a, b: False)
        payload = ranking_payload(ROUND, scores, chosen, final=False, current=state, journal=path)
        record_ranking(path, payload)
        return payload

    first_code = use_pipeline(monkeypatch, "pipeline-1")
    first = ranked_now()
    assert first["state"]["pipeline"] == first_code
    assert check_ranked(path, current(setup))["state_digest"] == first["state_digest"]
    use_pipeline(monkeypatch, "pipeline-2")  # a ranking-code change, nothing re-ranked
    with pytest.raises(RankError, match=r"ranking code changed: rank again \(.*code_sha256"):
        check_ranked(path, current(setup))
    second = ranked_now()
    assert second["state_digest"] != first["state_digest"]
    assert {k: v for k, v in second["state"].items() if k != "pipeline"} == {
        k: v for k, v in first["state"].items() if k != "pipeline"}  # fmt: skip
    assert check_ranked(path, current(setup))["state_digest"] == second["state_digest"]
    use_pipeline(monkeypatch, "pipeline-1")
    with pytest.raises(RankError, match="ranking code changed: rank again"):
        check_ranked(path, current(setup))  # nor back to the first: the latest ranking's code
    unpinned = {**first["state"]}
    unpinned.pop("pipeline")
    old = {**first, "state": unpinned}  # a ranking from before the ruling
    record_ranking(path, old)
    with pytest.raises(RankError, match="ranking code changed: rank again"):
        check_ranked(path, current(setup))


def test_the_pipeline_is_what_was_loaded_and_is_on_disk(tmp_path, monkeypatch) -> None:
    record = rank.pipeline()  # the real one
    assert set(record) == {"code_sha256", "uv_lock_sha256", "python", "fingerprint"}
    assert record["python"] == sys.version and record["uv_lock_sha256"] == sha(
        (ROOT / "uv.lock").read_bytes())  # fmt: skip
    monkeypatch.setattr(evaluate, "closure_fingerprints", lambda *a, **k: ("disk", "loaded"))
    with pytest.raises(RankError, match="ranking code changed: rank again"):
        rank.pipeline()  # this process loaded other code than is on disk


def test_the_pipeline_fingerprint_covers_the_decision_modules(tmp_path) -> None:
    src = tmp_path / "src"
    shutil.copytree(
        ROOT / "src" / "crypto_trade", src / "crypto_trade",
        ignore=shutil.ignore_patterns("__pycache__"),
    )  # fmt: skip
    base = evaluate.closure_fingerprint(rank.PIPELINE, src)
    v8 = src / "crypto_trade" / "tournament" / "v8"
    (v8 / "decide.py").write_text((v8 / "decide.py").read_text() + "\n# the packet only\n")
    assert evaluate.closure_fingerprint(rank.PIPELINE, src) == base
    for module in (*(name.rsplit(".", 1)[1] + ".py" for name in rank.PIPELINE), "store.py"):
        copy = tmp_path / "copy"
        if copy.exists():
            shutil.rmtree(copy)
        shutil.copytree(src / "crypto_trade", copy / "crypto_trade")
        target = copy / "crypto_trade" / "tournament" / "v8" / module
        target.write_text(target.read_text() + "\n# changed\n")
        assert evaluate.closure_fingerprint(rank.PIPELINE, copy) != base, module


def test_the_code_fingerprint_is_the_official_evaluators_sources(tmp_path) -> None:
    src = tmp_path / "src"
    shutil.copytree(
        ROOT / "src" / "crypto_trade", src / "crypto_trade",
        ignore=shutil.ignore_patterns("__pycache__"),
    )  # fmt: skip
    v8 = src / "crypto_trade" / "tournament" / "v8"
    assert evaluate.code_fingerprint(src) == evaluate.code_fingerprint()
    (v8 / "decide.py").write_text((v8 / "decide.py").read_text() + "\n# not evaluated code\n")
    assert evaluate.code_fingerprint(src) == evaluate.code_fingerprint()
    for module in ("engine.py", "sdk/api.py", "official.py"):
        copy = src / "copy"
        if copy.exists():
            shutil.rmtree(copy)
        shutil.copytree(src / "crypto_trade", copy / "crypto_trade")
        target = copy / "crypto_trade" / "tournament" / "v8" / module
        target.write_text(target.read_text() + "\n# changed\n")
        assert evaluate.code_fingerprint(copy) != evaluate.code_fingerprint(), module


@pytest.mark.parametrize("shape", ["open", "link", "dangling"])
def test_a_tmp_that_is_not_the_organizers_own_is_refused(tmp_path, shape) -> None:
    setup = submissions_for(tmp_path, teams=("team-01",))
    out = setup["paths"]["out"]
    out.mkdir(parents=True)
    private = out / evaluate.TMP
    if shape == "open":
        private.mkdir(mode=0o755)
        private.chmod(0o755)
    elif shape == "link":
        (tmp_path / "elsewhere").mkdir(mode=0o700)
        private.symlink_to(tmp_path / "elsewhere")
    else:
        private.symlink_to(tmp_path / "nowhere")
    fake = FakeEvaluator()
    with pytest.raises(EvaluationRefused, match="organizer's own directory"):
        run_fake(setup, fake)
    assert fake.calls == []


def test_the_cost_covers_every_teams_latest_evaluation(tmp_path) -> None:
    setup = submissions_for(tmp_path, teams=("team-01", "team-02"))
    ticks = iter([0.0, 4.0, 10.0, 18.0])
    run_fake(setup, FakeEvaluator(decisions=4), clock=lambda: next(ticks))
    only = {"team-01": setup["submissions"]["team-01"]}
    again = iter([0.0, 40.0])
    run_fake({**setup, "submissions": only}, FakeEvaluator(decisions=4), clock=lambda: next(again),
             rerun_reason="launcher repaired")  # fmt: skip
    cost = json.loads((setup["paths"]["out"] / ROUND / evaluate.COST).read_text())
    order = rounds.salted_order(["team-01", "team-02"], SALT)
    first = {order[0]: 1.0, order[1]: 2.0}
    assert cost["seconds_per_decision"] == {"team-01": 10.0, "team-02": first["team-02"]}


# --------------------------------------------------------------------------------------------------
# the data check and the broker's record


def test_the_data_check_counts_only_what_the_broker_answered() -> None:
    record = {
        "answered": {"bars": 4, "oi": 2},
        "refused": {"notices": 1, "funding": 2, "<unknown>": 3},
    }
    check = datacheck.data_check(["bars", "funding", "universe", "membership_history"], record)
    assert check.read == ("bars", "open_interest")  # a refused request reads nothing (M11)
    assert check.declared_unread == ("funding", "membership_history")  # one bad request: unread
    assert check.read_undeclared == ("open_interest",)
    assert check.requests == {
        "bars": {"answered": 4, "refused": 0},
        "funding": {"answered": 0, "refused": 2},
        "open_interest": {"answered": 2, "refused": 0},
        "notices": {"answered": 0, "refused": 1},
    }  # the refused stay visible
    assert check.as_dict()["unobserved"] == ["universe"]
    with pytest.raises(ValueError, match="not thesis data sources"):
        datacheck.data_check(["prices"], record)
    assert datacheck.data_check(["bars"], {}).declared_unread == ("bars",)


def test_the_broker_record_counts_only_inside_its_block() -> None:
    broker._note_request("bars", True)  # outside any block: counted nowhere
    with broker.record_requests() as record:
        broker._note_request("bars", True)
        broker._note_request("bars", False)
        broker._note_request("../etc/passwd" * 50, False)
        broker._note_decision()
        with broker.record_requests() as inner:
            broker._note_request("oi", True)
        broker._note_decision()
    assert record.as_dict() == {
        "answered": {"bars": 1},
        "refused": {"<unknown>": 1, "bars": 1},
        "decisions": 2,
    }
    assert inner.answered == {"oi": 1}
    assert record.kinds == {"bars", "<unknown>"}


def test_daily_returns_round_trip_exactly(tmp_path) -> None:
    """Polish item 25: the daily CSV is read back bit for bit as the run's series -- pandas'
    default float reader moves the last bit of most of these values."""

    days = pd.date_range("2021-04-05", periods=2000, freq="D", tz="UTC", unit="us")
    rng = np.random.default_rng(25)
    series = pd.Series(rng.normal(0.0, 0.02, len(days)), index=days.rename("day"), name="return")
    path = tmp_path / "daily_2x.csv"
    series.to_csv(path, index_label="day")  # as the official run writes it
    result = OfficialResult(
        Stage.IS, "a" * 64, "b" * 64, {}, {}, None, IntegrityReport(True, (), (), (), 0.0, ""),
        {"daily_2x.csv": str(path)},
    )  # fmt: skip
    read = evaluate.daily_returns(result, 2.0)
    assert (pd.read_csv(path)["return"].to_numpy() != series.to_numpy()).any()  # the trap
    pd.testing.assert_series_equal(read, series, check_exact=True, check_freq=False)
    assert read.to_numpy().tobytes() == series.to_numpy().tobytes()


def test_daily_returns_are_read_as_utc_days(tmp_path) -> None:
    path = tmp_path / "daily_1x.csv"
    days = pd.date_range("2021-04-05", periods=3, freq="D", tz="UTC")
    pd.Series([0.01, -0.02, 0.0], index=days).rename("return").to_csv(path, index_label="day")
    result = OfficialResult(
        Stage.IS, "a" * 64, "b" * 64, {}, {}, None, IntegrityReport(True, (), (), (), 0.0, ""),
        {"daily_1x.csv": str(path)},
    )  # fmt: skip
    daily = evaluate.daily_returns(result, 1.0)
    assert list(daily) == [0.01, -0.02, 0.0]
    assert daily.index.tz is not None and daily.index.equals(days)


@pytest.mark.parametrize(
    "fault", ["missing-status", "source", "error", "head", "count", "absent-team"]
)
def test_trial_count_refuses_unaccepted_or_outdated_host_witness_status(tmp_path, fault):
    from crypto_trade.tournament.v8.evaluate import witnessed_trials

    out = tmp_path / "witness"
    witness(out, "team-01", 3)
    assert witnessed_trials(out, "team-01") == 3
    path = out / "status.json"
    status = json.loads(path.read_text())
    if fault == "missing-status":
        path.unlink()
    else:
        if fault == "source":
            status["source_authority"] = "legacy-lane"
        elif fault == "error":
            status["errors"]["team-01"] = "host source unavailable"
        elif fault == "head":
            status["teams"]["team-01"]["summary"]["head"] = "0" * 64
        elif fault == "count":
            status["teams"]["team-01"]["summary"]["evaluations"] = 0
        else:
            del status["teams"]["team-01"]
        path.write_text(json.dumps(status))
    with pytest.raises(EvaluationRefused, match="complete host witness status"):
        witnessed_trials(out, "team-01")
