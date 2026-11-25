"""Task 38, adversarial review Finding 1 (ruling R-REFERENCE-CLONE), on the real path.

The reviewer's do-nothing submission -- ``make_valid`` of one constant score, long the ten best
ranks, reading no market data -- goes through the real team kit (``t8 eval`` then ``t8 submit``:
quick integrity, the ledger, the receipt), is harvested from its lane as the runner harvests it,
evaluated officially by the evaluate CLI (the bwrap worker, full integrity) beside an honest
strategy and the verbatim reference ``ref-long-top20``, and ranked by the rank CLI. Both reference
copies come out flagged ``reference_clone`` -- in ``is_ranked``, the uniqueness record, the decision
packet, each one's own scorecard and its diverge directive -- and neither is a finalist, though
both are tier A or B and the finalist target leaves room for every team. Every CLI runs a
snapshot of the sources, so other work in the worktree cannot move the evaluator's fingerprint
mid-module.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.tournament.test_v8_kit import make_lane, run_kit
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    calibration,
    evaluate,
    journal,
    kit,
    ledger,
    rank,
    registry,
    uniqueness,
    workspace,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.ledger import Ledger
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.windows import Stage, stage_bounds
from crypto_trade.tournament.v8.workspace import TeamStage

ROOT = Path(__file__).resolve().parents[2]
EVALUATE = ROOT / "scripts" / "top40v8_evaluate.py"
DECIDE = ROOT / "scripts" / "top40v8_decide.py"
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
IS_END = stage_bounds(Stage.IS)[1]
ROUND, NEXT = "r1", "r2"
SALT = "5a" * 16
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")

# The adversarial review's null submission (probes/null_kit.py), byte for byte.
CONSTANT = """import t8sdk


class Const:
    def decide(self, ctx):
        scores = {m.symbol: 1.0 for m in ctx.universe}
        return t8sdk.make_valid(scores, ctx.universe, n=10, stops=0.30, weighting="equal")


def build_strategy():
    return Const()
"""
HONEST = (FIXTURES / "rank_volstop.py").read_text(encoding="utf-8")
VERBATIM = calibration.reference_source("ref-long-top20").decode("utf-8")
THESIS = {
    "primary_family": "F01",
    "secondary_families": [],
    "direction": "long-short",
    "mechanism": "Retail flow chases recent winners for weeks; the cross-section persists.",
    "signals": [{"inputs": ["close"], "horizon": "28d", "transform": "xs_rank"}],
    "data_used": ["bars"],
    "selection_rule": "long the top and short the bottom of the rank",
    "stop_logic": "stops at a multiple of the daily volatility",
    "regime_expectations": {"bull": "works", "bear": "works", "chop": "flat", "stress": "loses"},
    "falsifier": "a 1x Sharpe at or below zero in four of the six IS folds",
}
FAMILIES = {"team-01": "F09", "team-02": "F02", "team-03": "F14"}


def snapshot(root: Path) -> Path:
    """What the CLIs run: a copy of the sources, ``uv.lock``, the prompts and the notes."""

    shutil.copytree(ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(ROOT / "uv.lock", root / "uv.lock")
    shutil.copytree(ROOT / "tournament/top40-v8/prompts", root / "tournament/top40-v8/prompts")
    notes = root / "docs/superpowers/notes"
    notes.mkdir(parents=True)
    (notes / "2026-10-04-top40-v8-residuals.md").write_text(
        "Synthetic organizer fixture. No historical review evidence.\n"
    )
    return root


def cli(script: Path, *args: str, home: Path, mirror: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        **THREADS,
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": str(home),  # the stages live under HOME/.top40v8-stage (jail.STAGE_ROOT)
        "PYTHONPATH": str(mirror / "src"),
    }
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        check=False,
        timeout=3600,
    )


def stage_for(home: Path, team: str, index: int) -> TeamStage:
    token = f"{index:02x}" * 16
    root = home / ".top40v8-stage" / token
    (root / "lane" / kit.FEEDBACK).mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": workspace.STAGE_SCHEMA,
        "token": token,
        "kit": {},
        "mount": {"id": "e" * 64},
    }
    (root / workspace.STAGE_MANIFEST).write_text(json.dumps(manifest))
    return TeamStage(team=team, token=token, root=root, mount_id="e" * 64)


def counted(path: Path, team: str, candidate: str, receipt_sha: str) -> None:
    """The runner's record of a counted receipt (``submission_received``, confirmed, counts)."""

    journal.append(
        path,
        "submission_received",
        {
            "round_id": ROUND,
            "team": team,
            "receipt_sha256": receipt_sha,
            "candidate_sha": candidate,
            "valid": True,
            "harvested_at": 1.0,
            "harvested_utc": "2026-10-05T00:00:00Z",
            "confirmed": True,
            "counts": True,
        },
    )


def runner_copy(rounds_dir: Path, team: str, source: bytes) -> str:
    digest = evaluate._sha256(source)
    target = rounds_dir / ROUND / "harvest" / team / "candidates" / digest / kit.STRATEGY
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source)
    return digest


@pytest.fixture(scope="module")
def field(tmp_path_factory) -> dict:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    tmp = tmp_path_factory.mktemp("reference-clone")
    gen = make_fixture_store(tmp / "gen", weeks=222, start="2020-01-06")
    mount = make_fixture_mount(gen, IS_END)
    home = tmp / "home"
    paths = {
        "journal": tmp / "journal.jsonl",
        "rounds": tmp / "rounds",
        "witness": tmp / "witness",
        "out": tmp / "official",
        "harvest": tmp / "harvest",
        "stage_map": tmp / "stage-map.json",
    }
    teams = sorted(FAMILIES)
    stages = {team: stage_for(home, team, n) for n, team in enumerate(teams, start=1)}
    paths["stage_map"].write_text(json.dumps({s.token: t for t, s in stages.items()}))
    paths["stage_map"].chmod(0o600)

    # team-01: the null submission through the real kit, in its own lane
    lane = make_lane(stages["team-01"].root, mount)
    strategy = lane.root / "strategy" / kit.STRATEGY
    strategy.parent.mkdir(parents=True, exist_ok=True)
    strategy.write_text(CONSTANT, encoding="utf-8")
    kit_eval = run_kit(lane, "eval", str(strategy), "--label", "do nothing clever")
    kit_submit = run_kit(lane, "submit", "0001")

    journal.initialize(paths["journal"])
    journal.append(
        paths["journal"],
        "round_opened",
        {"round_id": ROUND, "teams": teams, "order": rounds.salted_order(teams, SALT),
         "salt_hex": SALT},
    )  # fmt: skip
    # the runner's harvest of team-01's lane, its witnessed ledger, its counted receipt
    taken = evaluate.harvest(stages["team-01"], paths["harvest"])
    assert taken is not None
    runner_copy(paths["rounds"], "team-01", (taken.candidate_dir / kit.STRATEGY).read_bytes())
    witness = rounds.witness_copy(paths["witness"], "team-01")
    witness.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(lane.root / "ledger.jsonl", witness)
    counted(paths["journal"], "team-01", taken.candidate_sha, taken.receipt_sha256)
    # team-02 (honest) and team-03 (the reference, verbatim), counted as the runner counts them
    for team, source in (("team-02", HONEST), ("team-03", VERBATIM)):
        digest = runner_copy(paths["rounds"], team, source.encode("utf-8"))
        book = Ledger(rounds.witness_copy(paths["witness"], team))
        ticket = book.begin(
            candidate_sha=digest,
            strategy_relpath="strategy/strategy.py",
            window="IS",
            kit_sha="ab" * 32,
            policy_sha="cd" * 32,
            mount_id="ef" * 32,
            label=None,
        )
        book.end(ticket, status="ok", metrics={"sharpe_2x": 0.5})
        counted(paths["journal"], team, digest, evaluate._sha256(f"receipt-{team}".encode()))
    # These temporary ledgers are constructed by this organizer fixture. Supply its
    # complete witness status, binding every accepted count to the exact copied head.
    # Host relay authentication is exercised separately; downstream CLI gates stay active.
    status = {
        "schema": ledger.WITNESS_STATUS_SCHEMA,
        "source_authority": ledger.WITNESS_AUTHORITY,
        "teams": {
            team: {
                "summary": Ledger(rounds.witness_copy(paths["witness"], team)).verify().as_dict()
            }
            for team in teams
        },
        "errors": {},
        "tampered": [],
        "broken": [],
        "oversized": [],
    }
    (paths["witness"] / "status.json").write_text(json.dumps(status))
    journal.append(paths["journal"], "round_closed", {"round_id": ROUND})
    theses = {team: {**THESIS, "primary_family": family} for team, family in FAMILIES.items()}
    journal.append(paths["journal"], "registry_frozen", registry.Registry.of(theses).payload())

    mirror = snapshot(tmp / "snapshot")
    common = [
        "--round", ROUND,
        "--journal", str(paths["journal"]),
        "--rounds-dir", str(paths["rounds"]),
        "--witness-out", str(paths["witness"]),
        "--harvest-dir", str(paths["harvest"]),
        "--stage-map", str(paths["stage_map"]),
    ]  # fmt: skip
    steps = {
        "evaluate": cli(
            EVALUATE,
            "evaluate",
            *common,
            "--store-root",
            str(mount),
            "--out-root",
            str(paths["out"]),
            home=home,
            mirror=mirror,
        ),  # fmt: skip
    }
    steps["rank"] = cli(
        EVALUATE, "rank", *common, "--store-root", str(mount), "--for-round", NEXT,
        home=home, mirror=mirror,
    )  # fmt: skip
    steps["publish"] = cli(EVALUATE, "publish", *common, home=home, mirror=mirror)
    packet = tmp / "packet.json"
    steps["packet"] = cli(
        DECIDE, "packet", "--round", ROUND, "--journal", str(paths["journal"]),
        "--witness-out", str(paths["witness"]), "--out", str(packet), home=home, mirror=mirror,
    )  # fmt: skip
    return {
        **paths,
        "kit_eval": kit_eval,
        "kit_submit": kit_submit,
        "steps": steps,
        "stages": stages,
        "packet": packet,
        "candidate": taken.candidate_sha,
    }


def ranking(field: dict) -> dict:
    return dict(rank.latest_ranking(field["journal"], ROUND) or {})


@needs_bwrap
def test_the_null_submission_passes_the_kit_and_the_official_evaluation(field) -> None:
    """Nothing before the ranking stops it -- by design: a reference copy is a valid strategy;
    what it is not is a finalist."""

    (code, out), (submitted, said) = field["kit_eval"], field["kit_submit"]
    assert code == 0, out
    assert submitted == 0 and "submitted candidate" in said, said
    for name, step in field["steps"].items():
        assert step.returncode == 0, f"{name}: {step.stdout}\n{step.stderr}"
    evaluated = {
        r.payload["team"]: r.payload
        for r in journal.read(field["journal"])
        if r.event_type == evaluate.OFFICIAL_EVALUATED
    }
    assert sorted(evaluated) == sorted(FAMILIES)
    assert evaluated["team-01"]["candidate_sha"] == field["candidate"]
    for item in evaluated.values():  # full integrity, as every official run
        card = json.loads((Path(item["out_dir"]) / "scorecard.json").read_text())
        assert card["integrity_mode"] == "full"


@needs_bwrap
def test_the_reference_clones_are_flagged_and_never_finalists(field) -> None:
    body = ranking(field)
    clones = body[rank.REFERENCE_CLONES]
    assert sorted(clones) == ["team-01", "team-03"]
    assert "ref-long-top10" in clones["team-01"]  # the same weights, other stops
    assert "ref-long-top20" in clones["team-03"]  # the very same book stream
    exact = [
        p
        for p in body["reference_pairs"]
        if p["team"] == "team-03" and p["reference"] == "ref-long-top20"
    ]
    assert exact[0]["exact"] == "stream" and exact[0]["near_duplicate"]
    # every team is tier A or B and the target is six finalists: without the flag all three
    # would be finalists; with it the quorum is what is left
    assert all(item["tier"] in ("A", "B") for item in body["ranked"])
    assert POLICY.scoring.finalists > len(FAMILIES)
    assert body["finalists"] == ["team-02"]
    record = next(
        r.payload
        for r in journal.read(field["journal"])
        if r.event_type == uniqueness.NEAR_DUPLICATE
    )
    assert record[uniqueness.REFERENCE_CLONE] == clones
    assert len(record["reference_pairs"]) == len(FAMILIES) * 5  # every team x every book
    assert "REFERENCE CLONE of" in field["steps"]["rank"].stdout


@needs_bwrap
def test_the_flag_reaches_the_packet_the_own_scorecard_and_the_directive(field) -> None:
    packet = json.loads(field["packet"].read_text())
    rows = {row["team"]: row for row in packet["teams"]}
    assert rows["team-01"]["reference_clone"] and rows["team-03"]["reference_clone"]
    assert rows["team-02"]["reference_clone"] == [] and rows["team-02"]["finalist"]
    assert packet["reference_clones"] == ranking(field)[rank.REFERENCE_CLONES]
    for team, stage in field["stages"].items():
        feedback = stage.lane / kit.FEEDBACK
        card = json.loads((feedback / f"SCORECARD-{ROUND}.json").read_text())
        assert card["reference_clone"] == ranking(field)[rank.REFERENCE_CLONES].get(team, [])
        board = (feedback / f"LEADERBOARD-{ROUND}.json").read_text()
        assert "reference_clone" not in board  # the flag is the team's own, never the board's
        directive = feedback / uniqueness.DIRECTIVE_FILE.format(round=ROUND)
        if team == "team-02":
            assert not directive.exists()
            continue
        text = json.loads(directive.read_text())["text"]
        assert "reference books or degenerate probes" in text
        assert uniqueness.diverge_prompt_block(text) == text  # family labels only, guarded
        assert "ref-long" not in text and "probe-" not in text
