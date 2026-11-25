"""Task 32: the field freeze, the sealed holdout batch, its atomic release and the decision table.

The freeze and the batch run in process on the fixture generation: a final round ranked from
stand-in IS evaluations (``finals.FakeIS``), frozen, and its holdout run by
``finals.InProcessOfficial`` -- the official evaluator's contract in this process, on trusted
fixture strategies. The real path runs the ``top40v8_freeze.py`` and ``top40v8_holdout.py`` CLIs
as subprocesses: the freeze on a ranked round, and the batch with the real official evaluator
(bwrap worker, quick integrity), then the release and the table, each refusal with its exit code.
The tournament journal's refusals run on a mirror of the sources, whose ``probes.JOURNAL`` is its
own.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    activation,
    calibration,
    critic,
    decide,
    evaluate,
    freeze,
    journal,
    probes,
    rank,
    references,
    sealed,
)
from crypto_trade.tournament.v8.freeze_record import verify_freeze_record, write_freeze_record
from crypto_trade.tournament.v8.official import secret_start, twin_shift_weeks
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.windows import Stage, stage_bounds

ROOT = Path(__file__).resolve().parents[2]
FREEZE_CLI = ROOT / "scripts" / "top40v8_freeze.py"
HOLDOUT_CLI = ROOT / "scripts" / "top40v8_holdout.py"
IS_END = stage_bounds(Stage.IS)[1]
KEY = finals.KEY
TEAMS = {"team-01": finals.CHEAP, "team-02": finals.ANTI, "team-03": finals.NULL_BOOK}
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")
CHECKOUT: dict[str, Path] = {}


@pytest.fixture(scope="module", autouse=True)
def checkout(tmp_path_factory) -> Iterator[Path]:
    """The checkout every activation of this module is made in and checked against
    (R-ACTIVATION-BINDS-CONTEXT): a mirror of the sources, so the CLIs -- and the subprocesses a
    test kills -- run that very checkout."""

    mirror = finals.make_mirror(tmp_path_factory.mktemp("checkout") / "repo")
    with finals.running_checkout(mirror, mirror=True) as root:
        CHECKOUT["root"] = root
        yield root


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> dict:
    gen = make_fixture_store(tmp_path_factory.mktemp("sealed-gen"), weeks=331, start="2020-01-06")
    mount = make_fixture_mount(gen, IS_END)
    return {"gen": gen, "mount": mount, "gen_id": gen.name, "mount_id": mount.name[3:]}


def ranked(tmp: Path, data: dict, sources=None, **kwargs) -> dict:
    return finals.ranked_round(
        tmp,
        TEAMS if sources is None else sources,
        mount_id=data["mount_id"],
        generation_id=data["gen_id"],
        store_root=data["mount"],
        **kwargs,
    )


def events(path: Path, kind: str) -> list[dict]:
    return [dict(r.payload) for r in journal.read(path) if r.event_type == kind]


def run_batch(world: dict, data: dict, evaluator, **kwargs) -> None:
    salt = {"salt": world["salt"]} if "salt" in world else {"salt_dir": world["salts"]}
    sealed.run_sealed_batch(
        world["record"],
        store_root=data["gen"],
        out_root=world["holdout"],
        journal=world["journal"],
        key=KEY,
        evaluator=evaluator,
        **salt,
        **kwargs,
    )


def stored_salt(world: dict) -> bytes:
    """The freeze salt of ``world``'s journal (keyed by its slot: ``finals.keep``)."""

    return freeze.load_salt(world.get("slot") or world["journal"], salt_dir=world["salts"])


def frozen_world(tmp: Path, data: dict, sources=None) -> dict:
    world = ranked(tmp, data, sources)
    world["record"] = finals.freeze_round(world)
    world["holdout"] = tmp / "holdout"
    return world


def copy_journal(world: dict, tmp: Path) -> Path:
    """``world``'s journal to act on: a kept world's bytes back on its slot (``finals.check_out``;
    an activation binds its journal's path, so a copy elsewhere would be another journal)."""

    return finals.check_out(world)["journal"]


# --------------------------------------------------------------------------------------------------
# the field freeze


def test_freeze_refuses_an_empty_finalist_list(tmp_path, data) -> None:
    world = ranked(tmp_path, data)
    before = world["journal"].read_bytes()
    with pytest.raises(freeze.FreezeError, match="at least one finalist"):
        freeze.freeze_field(
            [],
            {},
            journal=world["journal"],
            out=world["freeze"],
            key=KEY,
            generation_id=data["gen_id"],
            mount_id=data["mount_id"],
            salt_hex="ab" * 32,
            candidates={},
        )
    assert world["journal"].read_bytes() == before and not world["freeze"].exists()


def test_freeze_accepts_a_quorum_below_six_and_binds_the_field(tmp_path, data) -> None:
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP, "team-02": finals.ANTI})
    head = journal.head(world["journal"])
    path = finals.freeze_round(world)
    record = verify_freeze_record(path, KEY)
    assert [entry["team"] for entry in record.finalists] == [s.team for s in world["finalists"]]
    assert len(record.finalists) == 2 < POLICY.scoring.finalists
    salt = freeze.load_salt(world["journal"], salt_dir=world["salts"])
    assert record.salt_sha256 == hashlib.sha256(salt).hexdigest()
    assert salt.hex() not in path.read_text() and salt.hex() not in world["journal"].read_text()
    assert len(salt) == freeze.SALT_BYTES
    assert (record.generation_id, record.mount_id) == (data["gen_id"], data["mount_id"])
    assert record.journal_head == head
    (a1,) = events(world["journal"], "activated_a1")
    (a2,) = events(world["journal"], "activated_a2")
    assert (record.a1_sha256, record.a2_sha256) == (a1["record_sha256"], a2["record_sha256"])
    critic = {
        r.payload["team"]: r.record_sha256
        for r in journal.read(world["journal"])
        if r.event_type == "critic_reviewed"
    }
    for entry in record.finalists:
        team = entry["team"]
        assert entry["candidate_sha"] == entry["source_sha256"]
        assert entry["critic_sha256"] == critic[team]
        payload = world["current"].results[team].payload
        assert entry["scorecard_sha256"] == payload["scorecard_sha256"]
        assert entry["evaluator_fingerprint"] == payload["evaluator"]["fingerprint"]
        assert entry["pipeline_fingerprint"]
    (frozen,) = events(world["journal"], "field_frozen")
    assert frozen["quorum"] == 2 and frozen["finalist_target"] == POLICY.scoring.finalists
    assert frozen["record_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(freeze.FreezeError, match="frozen already"):
        finals.freeze_round(world)


def _freeze_kwargs(world: dict, data: dict, **overrides) -> dict:
    kwargs = {
        "journal": world["journal"],
        "out": world["freeze"],
        "key": KEY,
        "generation_id": data["gen_id"],
        "mount_id": data["mount_id"],
        "salt_hex": "cd" * 32,
        "candidates": world["candidates"],
    }
    kwargs.update(overrides)
    return kwargs


@pytest.mark.parametrize(
    "case, match",
    [
        ("not_the_walk", "not the walk"),
        ("a_subset", "not the walk"),
        ("another_mount", "but A1 bound"),
        ("another_policy", "not the one A1 bound"),
        ("round_salt", "not fresh"),
        ("short_salt", "at least 16 bytes"),
        ("edited_copy", "does not hash to its candidate"),
        ("no_copy", "no candidate copy"),
    ],
)
def test_freeze_refuses_what_is_not_the_ranked_field(tmp_path, data, case, match) -> None:
    world = ranked(tmp_path, data)
    finalists = list(world["finalists"])
    results = world["current"].official()
    overrides: dict = {}
    if case == "not_the_walk":
        finalists = finalists[::-1]
    elif case == "a_subset":
        finalists = finalists[:1]
    elif case == "another_mount":
        overrides["mount_id"] = "ee" * 32
    elif case == "another_policy":
        overrides["policy"] = dataclasses.replace(
            POLICY, scoring=dataclasses.replace(POLICY.scoring, divergence_sharpe=3.0)
        )
    elif case == "round_salt":
        overrides["salt_hex"] = finals.ROUND_SALT
    elif case == "short_salt":
        overrides["salt_hex"] = "ab" * 8
    elif case == "edited_copy":
        target = world["candidates"][finalists[0].team] / "strategy.py"
        target.write_text(target.read_text() + "\n# edited after the ranking\n")
    elif case == "no_copy":
        overrides["candidates"] = {}
    before = world["journal"].read_bytes()
    with pytest.raises(freeze.FreezeError, match=match):
        freeze.freeze_field(finalists, results, **_freeze_kwargs(world, data, **overrides))
    assert world["journal"].read_bytes() == before and not world["freeze"].exists()


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"approve": False}, "not approved the freeze"),
        ({"activate": False}, "activated_a1: the journal holds 0"),
        ({"critic": False}, "no critic review"),
    ],
)
def test_freeze_needs_the_users_go_ahead_a1_a2_and_the_critic(tmp_path, data, kwargs, match):
    world = ranked(tmp_path, data, **kwargs)
    with pytest.raises(freeze.FreezeError, match=match):
        finals.freeze_round(world)
    assert not events(world["journal"], "field_frozen")


def test_a_later_decision_revokes_the_go_ahead(tmp_path, data) -> None:
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    journal.append(
        world["journal"],
        journal.USER_DECISION,
        {"quote": "Hold on, not yet.", "decision": {"action": "hold"}},
    )
    with pytest.raises(freeze.FreezeError, match="not approved the freeze"):
        finals.freeze_round(world)
    journal.append(
        world["journal"],
        journal.USER_DECISION,
        {"quote": "Now freeze it.", "decision": {"action": "freeze"}},
    )
    assert finals.freeze_round(world).exists()


def test_the_freeze_salt_is_minted_once_and_kept_private(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    salt = freeze.ensure_salt(path, salt_dir=tmp_path / "salts")
    assert freeze.ensure_salt(path, salt_dir=tmp_path / "salts") == salt
    stored = freeze.salt_path(path, tmp_path / "salts")
    assert oct(stored.stat().st_mode & 0o777) == "0o600"
    stored.chmod(0o644)
    with pytest.raises(freeze.FreezeError, match="organizer-private"):
        freeze.load_salt(path, salt_dir=tmp_path / "salts")


def test_the_tournament_freeze_salt_lives_in_the_fixed_store(tmp_path, monkeypatch) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    monkeypatch.setattr(probes, "JOURNAL", path)
    with pytest.raises(freeze.FreezeError, match="fixed private store"):
        freeze.ensure_salt(path, salt_dir=tmp_path / "salts")


# --------------------------------------------------------------------------------------------------
# the freeze's real path


def run(script: Path, *args: str, root: Path | None = None, env: dict | None = None):
    """``script`` -- by name, the copy in ``root`` (default: this module's checkout) -- run there
    with its sources first on the path."""

    root = CHECKOUT["root"] if root is None else root
    environment = {
        **os.environ,
        **finals.THREADS,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(root / "src"),
        **(env or {}),
    }
    return subprocess.run(
        [sys.executable, str(root / "scripts" / Path(script).name), *args],
        capture_output=True,
        text=True,
        env=environment,
        cwd=root,
        check=False,
        timeout=1800,
    )


def freeze_args(world: dict) -> list[str]:
    return [
        "--round", finals.ROUND,
        "--journal", str(world["journal"]),
        "--out", str(world["freeze"]),
        "--key-file", str(world["key"]),
        "--rounds-dir", str(world["rounds"]),
        "--salt-dir", str(world["salts"]),
    ]  # fmt: skip


def test_the_freeze_cli_freezes_once_and_refuses_an_empty_walk(tmp_path, data) -> None:
    world = ranked(tmp_path / "two", data, {"team-01": finals.CHEAP, "team-02": finals.ANTI})
    done = run(FREEZE_CLI, *freeze_args(world))
    assert done.returncode == 0, done.stderr
    record = verify_freeze_record(world["freeze"], KEY)
    assert len(record.finalists) == 2 and "2 finalists" in done.stdout
    again = run(FREEZE_CLI, *freeze_args(world))
    assert again.returncode == 3 and "frozen already" in again.stderr

    empty = ranked(
        tmp_path / "empty",
        data,
        {"team-01": finals.CHEAP, "team-02": finals.ANTI},
        tiers={"team-01": "C", "team-02": "C"},
    )
    assert empty["finalists"] == []
    done = run(FREEZE_CLI, *freeze_args(empty))
    assert done.returncode == 3 and "at least one finalist" in done.stderr
    assert not empty["freeze"].exists() and not events(empty["journal"], "field_frozen")

    unapproved = ranked(tmp_path / "unapproved", data, {"team-01": finals.CHEAP}, approve=False)
    done = run(FREEZE_CLI, *freeze_args(unapproved))
    assert done.returncode == 3 and "not approved" in done.stderr
    assert run(FREEZE_CLI, "--journal", str(world["journal"])).returncode == 2


# --------------------------------------------------------------------------------------------------
# the sealed batch, in process


@pytest.fixture(scope="module")
def batched(tmp_path_factory, data) -> dict:
    """Three finalists frozen and their sealed batch run, not released; every call of the
    evaluator records what the journal held at that moment."""

    tmp = tmp_path_factory.mktemp("batched")
    world = frozen_world(tmp, data)
    seen: list[dict] = []

    def observe(team: str, stage: Stage) -> None:
        batch = sealed.open_batch(world["record"], world["journal"], key=KEY)
        records = journal.read(world["journal"])
        seen.append(
            {
                "team": team,
                "sealed": [r.event_type for r in records].count(journal.SEALED_OBSERVED),
                "points": sum(
                    1
                    for r in records
                    if r.event_type == evaluate.OFFICIAL_EVALUATED
                    and r.payload.get("batch") == batch.id
                ),
            }
        )

    fake = finals.InProcessOfficial(on_call=observe)
    run_batch(world, data, fake)
    world.update(seen=seen, calls=list(fake.calls))
    return finals.keep(world, tmp)


@pytest.fixture(scope="module")
def released(batched, tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("released")
    path = copy_journal(batched, tmp)
    target = sealed.release(
        batched["record"], tmp / "out", path, key=KEY, salt=stored_salt(batched)
    )
    world = {**batched, "journal": path, "release": target, "salt": stored_salt(batched)}
    return finals.keep(world, tmp)


def test_the_batch_refuses_without_a_freeze_record(tmp_path, data) -> None:
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    fake = finals.InProcessOfficial()
    salt = freeze.ensure_salt(world["journal"], salt_dir=world["salts"])
    kwargs = {
        "store_root": data["gen"],
        "out_root": tmp_path / "out",
        "journal": world["journal"],
        "salt": bytes.fromhex(salt),
        "evaluator": fake,
    }
    with pytest.raises(sealed.SealedRefused, match="no verified freeze record"):
        sealed.run_sealed_batch(tmp_path / "absent.json", key=KEY, **kwargs)
    record = finals.freeze_round(world)
    edited = tmp_path / "edited.json"
    edited.write_bytes(record.read_bytes().replace(b'"team-01"', b'"team-09"'))
    with pytest.raises(sealed.SealedRefused, match="no verified freeze record"):
        sealed.run_sealed_batch(edited, key=KEY, **kwargs)
    with pytest.raises(sealed.SealedRefused, match="does not verify under this key"):
        sealed.run_sealed_batch(record, key=hashlib.sha256(b"another key").digest(), **kwargs)
    # signed, valid and binding the same generation and salt -- but never frozen in the journal
    unjournaled = tmp_path / "unjournaled.json"
    write_freeze_record(
        dataclasses.replace(verify_freeze_record(record, KEY), created_at="2026-10-06T00:00:00Z"),
        unjournaled,
        KEY,
    )
    with pytest.raises(
        sealed.SealedRefused, match="not the freeze record the journal's field_frozen"
    ):
        sealed.run_sealed_batch(unjournaled, key=KEY, **kwargs)
    assert fake.calls == []
    assert not events(world["journal"], journal.SEALED_OBSERVED)


def test_sealed_observed_is_journaled_before_the_first_result(batched) -> None:
    # the salted order may put the references first: they are a point too, journaled after it
    order = sealed.sealed_order([*TEAMS, sealed.REFERENCE_POINT], stored_salt(batched))
    teams = [point for point in order if point in TEAMS]
    expected = [{"team": team, "sealed": 1, "points": order.index(team)} for team in teams]
    assert batched["seen"] == expected
    records = journal.read(batched["journal"])
    kinds = [r.event_type for r in records]
    observed = kinds.index(journal.SEALED_OBSERVED)
    points = [i for i, r in enumerate(records) if r.payload.get("stage") == "holdout"]
    assert points and min(points) > observed
    (payload,) = events(batched["journal"], journal.SEALED_OBSERVED)
    assert payload["points"] == 4 and payload["generation_id"] == batched["generation_id"]


def test_the_points_run_serially_in_the_salted_order(batched) -> None:
    salt = stored_salt(batched)
    order = sealed.sealed_order([*TEAMS, sealed.REFERENCE_POINT], salt)
    journaled = [
        p["point"]
        for p in events(batched["journal"], evaluate.OFFICIAL_EVALUATED)
        if p.get("batch")
    ]
    assert journaled == order
    assert [team for team, _ in batched["calls"]] == [p for p in order if p in TEAMS]
    assert all(stage is Stage.HOLDOUT for _, stage in batched["calls"])
    other = sealed.sealed_order([*TEAMS, sealed.REFERENCE_POINT], b"another salt")
    assert sorted(other) == sorted(order)


def test_points_stay_private_until_the_release(batched) -> None:
    private = batched["holdout"] / sealed.PRIVATE
    assert oct(private.stat().st_mode & 0o777) == "0o700"
    numbers = {"score", "summary_1x", "summary_2x", "sharpe", "sharpe_1x", "sharpe_2x", "cagr"}

    def keys(value) -> set[str]:
        if isinstance(value, dict):
            return set(value) | {k for item in value.values() for k in keys(item)}
        if isinstance(value, list):
            return {k for item in value for k in keys(item)}
        return set()

    batch = [p for p in events(batched["journal"], evaluate.OFFICIAL_EVALUATED) if p.get("batch")]
    assert len(batch) == 4 and not any(keys(payload) & numbers for payload in batch)
    assert not events(batched["journal"], sealed.RELEASE_PUBLISHED)
    assert not (batched["holdout"] / sealed.RELEASE).exists()


def test_no_amendment_is_accepted_after_sealed_observed(batched, tmp_path) -> None:
    path = copy_journal(batched, tmp_path)
    with pytest.raises(journal.JournalError, match="no amendment after the first sealed read"):
        journal.append(path, journal.AMENDMENT, {"what": "re-open the field"})
    before = tmp_path / "before.jsonl"
    journal.initialize(before)
    journal.append(before, journal.AMENDMENT, {"what": "allowed before any sealed read"})


def test_a_second_run_of_a_complete_batch_runs_nothing(batched, data, tmp_path) -> None:
    world = {**batched, "salt": stored_salt(batched), "journal": copy_journal(batched, tmp_path)}
    fake = finals.InProcessOfficial()
    run_batch(world, data, fake)
    assert fake.calls == []
    assert events(world["journal"], journal.SEALED_OBSERVED) == events(
        batched["journal"], journal.SEALED_OBSERVED
    )


def test_a_substitute_or_a_quick_integrity_is_refused_on_the_tournament_journal(
    batched, data, tmp_path, monkeypatch
) -> None:
    world = {**batched, "salt": stored_salt(batched), "journal": copy_journal(batched, tmp_path)}
    monkeypatch.setattr(probes, "JOURNAL", world["journal"])
    with pytest.raises(sealed.SealedRefused, match="never the tournament journal"):
        run_batch(world, data, finals.InProcessOfficial())
    with pytest.raises(sealed.SealedRefused, match="never the tournament journal"):
        run_batch(world, data, sealed.official_evaluate, integrity_mode="quick")


def test_one_finals_writer_at_a_time(batched, data, tmp_path) -> None:
    world = {**batched, "salt": stored_salt(batched), "journal": copy_journal(batched, tmp_path)}
    fake = finals.InProcessOfficial()
    with activation.finals_lock(world["journal"]):
        with pytest.raises(sealed.SealedRefused, match="another finals step"):
            run_batch(world, data, fake)
        with pytest.raises(sealed.SealedRefused, match="another finals step"):
            sealed.release(
                world["record"], tmp_path / "out", world["journal"], key=KEY, salt=world["salt"]
            )
    assert fake.calls == [] and not (tmp_path / "out" / sealed.RELEASE).exists()


def test_the_salt_must_be_the_freezes(batched, data, tmp_path) -> None:
    world = {**batched, "salt": stored_salt(batched), "journal": copy_journal(batched, tmp_path)}
    with pytest.raises(sealed.SealedRefused, match="salt"):
        sealed.run_sealed_batch(
            world["record"],
            store_root=data["gen"],
            out_root=tmp_path / "out",
            journal=world["journal"],
            key=KEY,
            salt=b"s" * 32,
            evaluator=finals.InProcessOfficial(),
        )


# --------------------------------------------------------------------------------------------------
# organizer faults, resumption, mixed evaluators


def test_an_organizer_fault_is_repaired_and_rerun_before_any_release(tmp_path, data) -> None:
    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP, "team-03": finals.NULL_BOOK})
    with pytest.raises(sealed.BatchFaulted, match="team-03"):
        run_batch(world, data, finals.InProcessOfficial(faults={"team-03"}))
    (incident,) = [p for p in events(world["journal"], journal.INCIDENT) if p.get("batch")]
    assert incident["kind"] == "organizer_fault" and incident["team"] == "team-03"
    with pytest.raises(sealed.SealedRefused, match=r"team-03 \(faulted\)"):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )
    assert not (world["holdout"] / sealed.RELEASE).exists()
    repaired = finals.InProcessOfficial()
    run_batch(world, data, repaired)  # resumes: only the faulted point runs again
    assert repaired.calls == [("team-03", Stage.HOLDOUT)]
    assert len(events(world["journal"], journal.SEALED_OBSERVED)) == 1
    target = sealed.release(
        world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
    )
    body = json.loads(target.read_text())
    assert {item["team"] for item in body["finalists"]} == {"team-01", "team-03"}
    attempts = {
        p["team"]: p["attempt"]
        for p in events(world["journal"], evaluate.OFFICIAL_EVALUATED)
        if p.get("team")
    }
    assert attempts["team-03"] == 2


def test_mixed_evaluator_fingerprints_are_refused(tmp_path, data, monkeypatch) -> None:
    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP, "team-03": finals.NULL_BOOK})
    real = evaluate.evaluator_record

    def other(env, result, *, changed=False):
        record = real(env, result, changed=changed)
        if result.candidate_sha == finals.sha(finals.NULL_BOOK):
            record = {**record, "fingerprint": "f" * 64}
        return record

    monkeypatch.setattr(evaluate, "evaluator_record", other)
    run_batch(world, data, finals.InProcessOfficial())
    monkeypatch.setattr(evaluate, "evaluator_record", real)
    with pytest.raises(sealed.SealedRefused, match="mixed evaluator fingerprints"):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )
    assert not (world["holdout"] / sealed.RELEASE).exists()


def test_a_batch_resumed_under_another_evaluator_is_refused(tmp_path, data, monkeypatch) -> None:
    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP, "team-03": finals.NULL_BOOK})
    with pytest.raises(sealed.BatchFaulted):
        run_batch(world, data, finals.InProcessOfficial(faults={"team-03"}))
    real = evaluate.environment
    monkeypatch.setattr(evaluate, "environment", lambda *a: {**real(*a), "python": "another"})
    fake = finals.InProcessOfficial()
    # A1 binds the evaluator: R-ACTIVE-CHECK refuses before anything else
    with pytest.raises(sealed.SealedRefused, match="evaluator fingerprint moved since A1"):
        run_batch(world, data, fake)
    # the batch's own check stands behind it (A1's check stubbed out to show it alone)
    monkeypatch.setattr(sealed.activation, "check_active", lambda *a, **k: {})
    with pytest.raises(sealed.SealedRefused, match="mixed evaluators"):
        run_batch(world, data, fake)
    assert fake.calls == []


def test_the_earlier_points_evaluator_is_checked_on_resume(tmp_path, data, monkeypatch) -> None:
    """The second line of defense alone: earlier points recorded under another evaluator than the
    one now (A1's check and the freeze's evaluator stubbed out to show it)."""

    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP, "team-03": finals.NULL_BOOK})
    with pytest.raises(sealed.BatchFaulted):
        run_batch(world, data, finals.InProcessOfficial(faults={"team-03"}))
    monkeypatch.setattr(sealed.activation, "check_active", lambda *a, **k: {})
    real = sealed.check_evaluator

    def only_points(env, recorded, what):
        if what == "earlier points ran under":
            real(env, {**recorded, "python": "another"}, what)

    monkeypatch.setattr(sealed, "check_evaluator", only_points)
    fake = finals.InProcessOfficial()
    with pytest.raises(sealed.SealedRefused, match="mixed evaluators.*earlier points"):
        run_batch(world, data, fake)
    assert fake.calls == []


def test_a_batch_under_another_policy_than_the_freeze_is_refused(
    batched, data, tmp_path, monkeypatch
):
    world = {**batched, "salt": stored_salt(batched), "journal": copy_journal(batched, tmp_path)}
    monkeypatch.setattr(sealed, "policy_sha256", lambda *a: "9" * 64)  # an amended policy
    fake = finals.InProcessOfficial()
    with pytest.raises(sealed.SealedRefused, match="mixed evaluators.*policy_sha256"):
        run_batch(world, data, fake)
    assert fake.calls == []


def test_a_point_whose_dsr_is_not_the_sealed_looks_is_refused(tmp_path, data) -> None:
    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP})

    class Searched(finals.InProcessOfficial):
        def __call__(self, candidate_dir, **kwargs):
            result = super().__call__(candidate_dir, **kwargs)
            card = Path(result.artifacts["scorecard.json"])
            body = json.loads(card.read_text())
            body["dsr_inputs"]["trial_count"] = 37  # priced against a search: not a sealed look
            card.write_text(json.dumps(body))
            return result

    run_batch(world, data, Searched())
    with pytest.raises(sealed.SealedRefused, match="R-DSR-INPUTS"):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )


# --------------------------------------------------------------------------------------------------
# the release


def test_the_release_reveals_the_salt_ranks_the_holdout_and_is_published(released) -> None:
    body = json.loads(released["release"].read_text())
    salt = released["salt"]
    assert body["salt"] == salt.hex()
    assert body["secret_start"] == secret_start(salt)
    assert body["twin_shift_weeks"] == twin_shift_weeks(salt)
    assert {item["team"] for item in body["finalists"]} == set(TEAMS)
    for item in body["finalists"]:
        assert item["holdout"]["twin"]["detail"] == "identical books"
        assert item["is"]["tier"] in ("A", "B", "C") and item["holdout"]["tier"] in ("A", "B", "C")
        assert item["holdout"]["dsr"]["trial_count"] == 1
    tiers = {row["team"]: row["tier"] for row in body["ranking"]}
    assert tiers["team-03"] == "C"  # every holdout week a cash week: more than 5 % invalid
    assert body["top"] == [row["team"] for row in body["ranking"] if row["tier"] != "C"][:3]
    assert [row["name"] for row in body["references"]["holdout"]] == [
        "ref-long-top10",
        "ref-long-top20",
        sealed.BTC_BENCHMARK,
    ]
    (published,) = events(released["journal"], sealed.RELEASE_PUBLISHED)
    assert (
        published["release_sha256"] == hashlib.sha256(released["release"].read_bytes()).hexdigest()
    )
    assert published["top"] == body["top"] and published["secret_start"] == body["secret_start"]
    assert oct(released["release"].stat().st_mode & 0o777) == "0o444"
    assert sealed.read_release(released["release"], released["journal"])["batch"] == body["batch"]
    with pytest.raises(sealed.SealedRefused, match="released already"):
        sealed.release(
            released["record"], released["release"].parent, finals.check_out(released)["journal"],
            key=KEY, salt=released["salt"],
        )  # fmt: skip


def test_the_release_is_atomic_when_interrupted(batched, tmp_path, monkeypatch) -> None:
    path = copy_journal(batched, tmp_path)
    out = tmp_path / "out"

    def killed(*args, **kwargs):
        raise KeyboardInterrupt  # the operator's Ctrl-C between the write and the link

    monkeypatch.setattr(sealed.os, "link", killed)
    with pytest.raises(KeyboardInterrupt):
        sealed.release(batched["record"], out, path, key=KEY, salt=stored_salt(batched))
    assert not (out / sealed.RELEASE).exists()
    assert not events(path, sealed.RELEASE_PUBLISHED)
    monkeypatch.undo()
    target = sealed.release(batched["record"], out, path, key=KEY, salt=stored_salt(batched))
    assert target.exists() and [p.name for p in out.iterdir()] == [sealed.RELEASE]


KILL = textwrap.dedent(
    """
    import json, os, signal, sys
    from pathlib import Path
    from crypto_trade.tournament.v8 import sealed

    args = json.loads(sys.argv[1])
    real = os.fsync

    def fsync(fd):
        real(fd)
        if Path(os.readlink(f"/proc/self/fd/{fd}")).name.startswith(".release.json."):
            os.kill(os.getpid(), signal.SIGKILL)  # killed with the release written, not linked

    os.fsync = fsync
    sealed.release(Path(args["record"]), Path(args["out"]), Path(args["journal"]),
                   key=bytes.fromhex(args["key"]), salt=bytes.fromhex(args["salt"]))
    """
)


def test_a_release_killed_midway_leaves_no_release(batched, tmp_path) -> None:
    path = copy_journal(batched, tmp_path)
    out = tmp_path / "out"
    argv = {
        "record": str(batched["record"]),
        "out": str(out),
        "journal": str(path),
        "key": KEY.hex(),
        "salt": stored_salt(batched).hex(),
    }
    done = subprocess.run(
        [sys.executable, "-c", KILL, json.dumps(argv)],
        capture_output=True,
        text=True,
        env={**os.environ, **finals.THREADS, "PYTHONPATH": str(CHECKOUT["root"] / "src")},
        cwd=CHECKOUT["root"],
        check=False,
        timeout=600,
    )
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert not (out / sealed.RELEASE).exists()
    assert [p.name for p in out.iterdir() if p.name.startswith(".release.json.")]  # the leftover
    assert not events(path, sealed.RELEASE_PUBLISHED)
    target = sealed.release(batched["record"], out, path, key=KEY, salt=stored_salt(batched))
    assert [p.name for p in out.iterdir()] == [sealed.RELEASE] and target.exists()


def test_the_decision_table_puts_is_and_holdout_side_by_side(released) -> None:
    table = sealed.decision_table(released["release"])
    assert list(table.columns) == list(sealed.TABLE_COLUMNS)
    body = json.loads(released["release"].read_text())
    finalists = table[table["kind"] == "finalist"]
    assert sorted(finalists["name"]) == sorted(TEAMS)
    assert list(table[table["kind"] != "finalist"]["name"]) == [
        "ref-long-top10",
        "ref-long-top20",
        sealed.BTC_BENCHMARK,
    ]
    for _, row in finalists.iterrows():
        item = next(i for i in body["finalists"] if i["team"] == row["name"])
        assert row["is_sharpe_2x"] == item["is"]["sharpe_2x"]
        assert row["holdout_sharpe_2x"] == item["holdout"]["sharpe_2x"]
        assert row["holdout_cagr_1x"] == item["holdout"]["cagr_1x"]
        expected = item["holdout"]["sharpe_2x"] - item["is"]["sharpe_2x"]
        assert row["divergence_sharpe_2x"] == pytest.approx(expected)
        assert row["divergence_flag"] == (expected > POLICY.scoring.divergence_sharpe)
        assert set(row["correlations"]) == set(TEAMS) - {row["name"]}
        assert row["top"] == (row["name"] in body["top"])
    packet = sealed.table_packet(released["release"])
    assert packet["release_sha256"] == hashlib.sha256(released["release"].read_bytes()).hexdigest()
    assert len(packet["rows"]) == len(table)


def test_the_divergence_flag_follows_the_policy_threshold(released, tmp_path) -> None:
    body = json.loads(released["release"].read_text())
    for threshold in (-100.0, 100.0):
        copy = tmp_path / f"release-{threshold}.json"
        copy.write_text(json.dumps({**body, "divergence_sharpe": threshold}))
        flags = sealed.decision_table(copy).query("kind == 'finalist'")["divergence_flag"]
        assert flags.all() if threshold < 0 else not flags.any()


# --------------------------------------------------------------------------------------------------
# the real path: the holdout CLI with the official evaluator (bwrap, quick integrity)


@pytest.fixture(scope="module")
def real(tmp_path_factory, data) -> dict:
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    tmp = tmp_path_factory.mktemp("real-holdout")
    world = frozen_world(tmp, data, {"team-01": finals.CHEAP, "team-03": finals.NULL_BOOK})
    common = [
        "--freeze-record", str(world["record"]),
        "--journal", str(world["journal"]),
        "--out-root", str(world["holdout"]),
        "--key-file", str(world["key"]),
        "--salt-dir", str(world["salts"]),
    ]  # fmt: skip
    done = run(
        HOLDOUT_CLI, "run", "--store-root", str(data["gen"]), "--integrity", "quick", *common
    )
    return {**world, "common": common, "done": done}


@needs_bwrap
def test_the_holdout_cli_runs_the_sealed_batch_with_the_official_evaluator(real) -> None:
    assert real["done"].returncode == 0, real["done"].stderr
    records = journal.read(real["journal"])
    kinds = [r.event_type for r in records]
    observed = kinds.index(journal.SEALED_OBSERVED)
    points = [
        (i, r.payload)
        for i, r in enumerate(records)
        if r.event_type == evaluate.OFFICIAL_EVALUATED and r.payload.get("batch")
    ]
    assert len(points) == 3 and all(i > observed for i, _ in points)
    salt = freeze.load_salt(real["journal"], salt_dir=real["salts"])
    order = sealed.sealed_order(["team-01", "team-03", sealed.REFERENCE_POINT], salt)
    assert [p["point"] for _, p in points] == order
    for _, payload in points:
        if payload.get("team"):
            card = json.loads((Path(payload["out_dir"]) / "scorecard.json").read_text())
            assert card["stage"] == "holdout" and card["integrity_mode"] == "quick"
            assert (
                card["freeze_record_sha256"]
                == hashlib.sha256(real["record"].read_bytes()).hexdigest()
            )
            assert card["dsr_inputs"]["source"] == "sealed"
    with pytest.raises(journal.JournalError, match="no amendment after the first sealed read"):
        journal.append(real["journal"], journal.AMENDMENT, {"what": "re-open"})


@needs_bwrap
def test_the_holdout_cli_releases_once_and_prints_the_table(real) -> None:
    assert real["done"].returncode == 0, real["done"].stderr
    path, out = real["journal"], real["holdout"]
    done = run(HOLDOUT_CLI, "release", *real["common"])
    assert done.returncode == 0, done.stderr
    assert "released:" in done.stdout and (out / sealed.RELEASE).exists()
    again = run(HOLDOUT_CLI, "release", *real["common"])
    assert again.returncode == 3 and "released already" in again.stderr
    table = run(HOLDOUT_CLI, "table", "--journal", str(path), "--out-root", str(out))
    assert table.returncode == 0, table.stderr
    assert "team-01" in table.stdout and sealed.BTC_BENCHMARK in table.stdout
    (btc,) = [line for line in table.stdout.splitlines() if sealed.BTC_BENCHMARK in line]
    assert btc.split()[-3:] != ["n/a", "n/a", "n/a"]  # its 1x Sharpe and CAGR are shown
    packet = json.loads((out / "decision-table.json").read_text())
    digest = hashlib.sha256((out / sealed.RELEASE).read_bytes()).hexdigest()
    assert packet["release_sha256"] == digest
    body = json.loads((out / sealed.RELEASE).read_text())
    team = next(i for i in body["finalists"] if i["team"] == "team-01")
    assert team["holdout"]["twin"]["passed"] is True
    assert "identical" in team["holdout"]["twin"]["detail"]


def test_the_printed_table_shows_the_benchmark_on_its_1x_sharpe() -> None:
    """Rehearsal 7's C4 table printed BTC buy-and-hold as "n/a" twice: only the 2x Sharpes were
    printed, and the benchmark has none. The 1x Sharpes, IS and holdout, are printed beside them."""

    spec = importlib.util.spec_from_file_location("top40v8_holdout_cli", HOLDOUT_CLI)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    side = {"sharpe_2x": None, "sharpe_1x": None, "cagr_1x": None}
    finalist = {
        "name": "canary-03", "kind": "finalist", "top": True, "divergence_flag": True,
        "is_sharpe_2x": -0.23, "holdout_sharpe_2x": -1.343, "is_sharpe_1x": -0.128,
        "holdout_sharpe_1x": -1.318, "holdout_cagr_1x": -0.704,
    }  # fmt: skip
    btc = {
        "name": sealed.BTC_BENCHMARK, "kind": "benchmark", "divergence_flag": False,
        **{f"is_{k}": v for k, v in side.items()}, **{f"holdout_{k}": v for k, v in side.items()},
        "is_sharpe_1x": 0.4196, "holdout_sharpe_1x": 0.2751, "holdout_cagr_1x": 0.0287,
    }  # fmt: skip
    header, first, last = cli.table_lines({"rows": [finalist, btc]})
    assert "1x Sharpe IS" in header and "holdout CAGR" in header
    assert first.startswith("*canary-03") and first.endswith(" DIVERGES")
    assert first.split()[2:7] == ["-0.230", "-1.343", "-0.128", "-1.318", "-0.704"]
    assert last.split()[2:7] == ["n/a", "n/a", "+0.420", "+0.275", "+0.029"]


def test_the_holdout_cli_refuses_without_a_freeze_record(tmp_path, data) -> None:
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    done = run(
        HOLDOUT_CLI, "run", "--store-root", str(data["gen"]),
        "--freeze-record", str(tmp_path / "absent.json"),
        "--journal", str(world["journal"]), "--out-root", str(tmp_path / "out"),
        "--key-file", str(world["key"]), "--salt-dir", str(world["salts"]),
    )  # fmt: skip
    assert done.returncode == 3 and "no verified freeze record" in done.stderr
    assert not events(world["journal"], journal.SEALED_OBSERVED)
    released = run(
        HOLDOUT_CLI, "release", "--freeze-record", str(tmp_path / "absent.json"),
        "--journal", str(world["journal"]), "--out-root", str(tmp_path / "out"),
        "--key-file", str(world["key"]),
    )  # fmt: skip
    assert released.returncode == 3


def test_the_holdout_cli_refuses_test_switches_on_the_tournament_journal(tmp_path, data) -> None:
    mirror = finals.make_mirror(tmp_path / "mirror")
    tournament = mirror / "tournament" / "top40-v8" / "private" / "journal.jsonl"
    finals.write_key(tournament.with_name("signing.key"))  # the fixed key: no --key-file there
    done = run(
        mirror / "scripts" / "top40v8_holdout.py", "run", "--store-root", str(data["gen"]),
        "--integrity", "quick", "--journal", str(tournament), root=mirror,
    )  # fmt: skip
    assert done.returncode == 3 and "never the tournament journal" in done.stderr
    assert not tournament.exists()


@needs_bwrap
def test_the_holdout_cli_refuses_a_batch_under_another_evaluator(real, data) -> None:
    """The evaluator moves after the freeze (an engine fix in the checkout that runs): A1 no
    longer holds (R-ACTIVE-CHECK), and nothing runs."""

    official = CHECKOUT["root"] / "src/crypto_trade/tournament/v8/official.py"
    original = official.read_text()
    before = real["journal"].read_bytes()
    official.write_text(original + "\n# an engine fix after the freeze\n")
    try:
        done = run(
            HOLDOUT_CLI, "run", "--store-root", str(data["gen"]), "--integrity", "quick",
            "--rerun-reason", "after an engine fix", *real["common"],
        )  # fmt: skip
    finally:
        official.write_text(original)
    assert done.returncode == 3 and "A1 no longer holds" in done.stderr
    assert real["journal"].read_bytes() == before


@needs_bwrap
def test_the_holdout_cli_repairs_an_organizer_fault_before_the_release(data, tmp_path) -> None:
    world = frozen_world(tmp_path, data, {"team-03": finals.NULL_BOOK})
    common = [
        "--freeze-record", str(world["record"]),
        "--journal", str(world["journal"]),
        "--out-root", str(world["holdout"]),
        "--key-file", str(world["key"]),
        "--salt-dir", str(world["salts"]),
    ]  # fmt: skip
    gen = ["--store-root", str(data["gen"]), "--integrity", "quick"]
    # CPU 99 does not exist: the worker cannot start -- an organizer fault, never a result
    done = run(HOLDOUT_CLI, "run", *gen, "--cpus", "99", *common)
    assert done.returncode == 4 and "team-03" in done.stderr, done.stderr
    (incident,) = [p for p in events(world["journal"], journal.INCIDENT) if p.get("batch")]
    assert incident["kind"] == "organizer_fault"
    refused = run(HOLDOUT_CLI, "release", *common)
    assert refused.returncode == 3 and "team-03 (faulted)" in refused.stderr
    assert not (world["holdout"] / sealed.RELEASE).exists()
    repaired = run(HOLDOUT_CLI, "run", *gen, *common)
    assert repaired.returncode == 0, repaired.stderr
    released = run(HOLDOUT_CLI, "release", *common)
    assert released.returncode == 0, released.stderr


# --------------------------------------------------------------------------------------------------
# fix round 1: every refusal the review removed without a failing test, and the minors


def one_team(tmp: Path, data: dict) -> dict:
    return frozen_world(tmp, data, {"team-03": finals.NULL_BOOK})


class Tampered(finals.InProcessOfficial):
    """The official contract, with one scorecard field set otherwise before the point is
    journaled (``field``: ``secret_start_commit``, ``freeze_record_sha256``, ``candidate_sha``)."""

    def __init__(self, field: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.field = field

    def __call__(self, candidate_dir, **kwargs):
        result = super().__call__(candidate_dir, **kwargs)
        card = Path(result.artifacts["scorecard.json"])
        body = json.loads(card.read_text())
        body[self.field] = "0" * 64
        card.write_text(json.dumps(body))
        return result


@pytest.mark.parametrize(
    "field, match",
    [
        ("secret_start_commit", "did not start from this freeze salt"),
        ("freeze_record_sha256", "opened another freeze record"),
        ("candidate_sha", "ran another candidate than the frozen one"),
    ],
)
def test_the_release_refuses_a_point_that_is_not_this_freezes(tmp_path, data, field, match):
    world = one_team(tmp_path, data)
    run_batch(world, data, Tampered(field))
    with pytest.raises(sealed.SealedRefused, match=match):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )
    assert not (world["holdout"] / sealed.RELEASE).exists()
    assert not events(world["journal"], sealed.RELEASE_PUBLISHED)


def test_the_release_cli_refuses_a_point_that_did_not_start_from_the_freeze_salt(
    tmp_path, data
) -> None:
    """The real-path sibling: the release CLI on a batch one of whose points commits to another
    secret start than the freeze salt draws."""

    world = one_team(tmp_path, data)
    run_batch(world, data, Tampered("secret_start_commit"))
    done = run(
        HOLDOUT_CLI, "release", "--freeze-record", str(world["record"]),
        "--journal", str(world["journal"]), "--out-root", str(world["holdout"]),
        "--key-file", str(world["key"]), "--salt-dir", str(world["salts"]),
    )  # fmt: skip
    assert done.returncode == 3 and "did not start from this freeze salt" in done.stderr
    assert not (world["holdout"] / sealed.RELEASE).exists()


def test_the_release_refuses_when_a2_no_longer_holds(tmp_path, data) -> None:
    world = one_team(tmp_path, data)
    run_batch(world, data, finals.InProcessOfficial())
    bound = world["activation"]["a2_file"]  # the module checkout's own sealed.py
    original = bound.read_text()
    bound.write_text(original + "# the release code moved after A2\n")
    try:
        with pytest.raises(sealed.SealedRefused, match="changed since A2"):
            sealed.release(
                world["record"], world["holdout"], world["journal"], key=KEY,
                salt_dir=world["salts"],
            )  # fmt: skip
    finally:
        bound.write_text(original)
    assert not (world["holdout"] / sealed.RELEASE).exists()


def test_the_release_refuses_an_edited_twin_detail(tmp_path, data) -> None:
    world = one_team(tmp_path, data)
    run_batch(world, data, finals.InProcessOfficial())
    (point,) = [
        p for p in events(world["journal"], evaluate.OFFICIAL_EVALUATED) if p.get("twin_file")
    ]
    twin = Path(point["twin_file"])
    twin.write_text(twin.read_text().replace("identical books", "a week differs"))
    with pytest.raises(sealed.SealedRefused, match="twin detail is not the one journaled"):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )


def test_the_release_refuses_a_point_whose_evaluator_changed_during_its_run(
    tmp_path, data, monkeypatch
) -> None:
    world = one_team(tmp_path, data)
    real = evaluate.environment

    def drift(team, stage):  # the evaluator changes while the point runs
        monkeypatch.setattr(evaluate, "environment", lambda *a: {**real(*a), "python": "other"})

    run_batch(world, data, finals.InProcessOfficial(on_call=drift))
    monkeypatch.setattr(evaluate, "environment", real)
    (incident,) = [p for p in events(world["journal"], journal.INCIDENT) if p.get("batch")]
    assert incident["kind"] == "evaluator_changed"
    with pytest.raises(sealed.SealedRefused, match="changed during its sealed run"):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )


def test_the_batch_refuses_a_candidate_copy_edited_after_the_freeze(tmp_path, data) -> None:
    world = one_team(tmp_path, data)
    target = world["candidates"]["team-03"] / "strategy.py"
    target.write_text(target.read_text() + "\n# edited after the freeze\n")
    fake = finals.InProcessOfficial()
    with pytest.raises(sealed.SealedRefused, match="no longer hashes to its frozen candidate"):
        run_batch(world, data, fake)
    assert fake.calls == []


def test_the_batch_never_runs_again_after_the_release(tmp_path, data) -> None:
    world = one_team(tmp_path, data)
    run_batch(world, data, finals.InProcessOfficial())
    sealed.release(
        world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
    )
    fake = finals.InProcessOfficial()
    with pytest.raises(sealed.SealedRefused, match="released: the sealed batch never runs again"):
        run_batch(world, data, fake, rerun_reason="after the release")
    assert fake.calls == []


def test_a_killed_points_orphan_is_named_on_resume(tmp_path, data, monkeypatch) -> None:
    world = one_team(tmp_path, data)
    real = journal.append

    def killed(path, event, payload):  # the run is killed after computing, before journaling
        if event == evaluate.OFFICIAL_EVALUATED and payload.get("team"):
            raise KeyboardInterrupt
        return real(path, event, payload)

    monkeypatch.setattr(journal, "append", killed)
    with pytest.raises(KeyboardInterrupt):
        run_batch(world, data, finals.InProcessOfficial())
    monkeypatch.setattr(journal, "append", real)
    run_batch(world, data, finals.InProcessOfficial())
    (incident,) = [
        p for p in events(world["journal"], journal.INCIDENT) if p["kind"] == "sealed_orphans"
    ]
    assert incident["orphans"] == ["team-03/attempt-01"]
    run_batch(world, data, finals.InProcessOfficial())  # named once, never again
    assert (
        len(
            [p for p in events(world["journal"], journal.INCIDENT) if p["kind"] == "sealed_orphans"]
        )
        == 1
    )


KILL_AFTER_LINK = textwrap.dedent(
    """
    import json, os, signal, sys
    from pathlib import Path
    from crypto_trade.tournament.v8 import journal, sealed

    args = json.loads(sys.argv[1])
    real = journal.append

    def append(path, event, payload):
        if event == "release_published":
            os.kill(os.getpid(), signal.SIGKILL)  # release.json linked, never journaled
        return real(path, event, payload)

    journal.append = append
    sealed.release(Path(args["record"]), Path(args["out"]), Path(args["journal"]),
                   key=bytes.fromhex(args["key"]), salt=bytes.fromhex(args["salt"]))
    """
)


def test_a_release_killed_after_its_link_is_named_and_released_again(batched, tmp_path) -> None:
    path = copy_journal(batched, tmp_path)
    out = tmp_path / "out"
    argv = {
        "record": str(batched["record"]),
        "out": str(out),
        "journal": str(path),
        "key": KEY.hex(),
        "salt": stored_salt(batched).hex(),
    }
    done = subprocess.run(
        [sys.executable, "-c", KILL_AFTER_LINK, json.dumps(argv)],
        capture_output=True,
        text=True,
        env={**os.environ, **finals.THREADS, "PYTHONPATH": str(CHECKOUT["root"] / "src")},
        cwd=CHECKOUT["root"],
        check=False,
        timeout=600,
    )
    assert done.returncode == -signal.SIGKILL, done.stderr
    leftover = out / sealed.RELEASE
    assert leftover.exists() and not events(path, sealed.RELEASE_PUBLISHED)
    sha = hashlib.sha256(leftover.read_bytes()).hexdigest()
    target = sealed.release(batched["record"], out, path, key=KEY, salt=stored_salt(batched))
    (incident,) = [p for p in events(path, journal.INCIDENT) if p["kind"] == "unjournaled_release"]
    assert incident["release_sha256"] == sha
    (published,) = events(path, sealed.RELEASE_PUBLISHED)
    assert published["release_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()


def test_a_stranger_at_the_release_path_is_refused_never_removed(batched, tmp_path) -> None:
    path = copy_journal(batched, tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / sealed.RELEASE).write_text("someone else's file\n")
    with pytest.raises(sealed.SealedRefused, match="exists: the release is written once"):
        sealed.release(batched["record"], out, path, key=KEY, salt=stored_salt(batched))
    assert (out / sealed.RELEASE).read_text() == "someone else's file\n"


def test_the_decision_table_shows_every_key_on_both_sides(released) -> None:
    table = sealed.decision_table(released["release"])
    for key in (
        "worst_fold_2x",
        "max_dd_2x",
        "regime_cells",
        "sharpe_ci_1x",
        "dsr",
        "stops",
        "cagr_1x",
    ):
        assert f"is_{key}" in table.columns and f"holdout_{key}" in table.columns
    body = json.loads(released["release"].read_text())
    for _, row in table[table["kind"] == "finalist"].iterrows():
        item = next(i for i in body["finalists"] if i["team"] == row["name"])
        assert row["holdout_worst_fold_2x"] == item["holdout"]["worst_fold_2x"]
        assert row["is_max_dd_2x"] == item["is"]["max_dd_2x"]


def test_the_tournament_journal_pins_the_workers_to_the_organizers_cpus(tmp_path, monkeypatch):
    path = tmp_path / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    with pytest.raises(sealed.SealedRefused, match="R-TWO-CPUS"):
        sealed.organizer_cpus((0, 1), tournament=True)
    assert sealed.organizer_cpus(None, tournament=True) == tuple(POLICY.host.organizer_cpus)
    assert sealed.organizer_cpus((99,), tournament=False) == (99,)
    with pytest.raises(ValueError):
        sealed.parse_cpus("18,x")


def test_the_holdout_cli_refuses_foreign_cpus_on_the_tournament_journal_and_bad_ones(
    tmp_path, data
) -> None:
    mirror = finals.make_mirror(tmp_path / "mirror")
    tournament = mirror / "tournament" / "top40-v8" / "private" / "journal.jsonl"
    finals.write_key(tournament.with_name("signing.key"))  # the fixed key: no --key-file there
    common = ("run", "--store-root", str(data["gen"]), "--journal", str(tournament))
    script = mirror / "scripts" / "top40v8_holdout.py"
    done = run(script, *common, "--cpus", "0,1", root=mirror)
    assert done.returncode == 3 and "R-TWO-CPUS" in done.stderr
    done = run(script, *common, "--cpus", "18,x", root=mirror)
    assert done.returncode == 2
    assert not tournament.exists()


# -- the freeze --------------------------------------------------------------------------------


def test_freeze_refuses_more_finalists_than_the_policy_allows(tmp_path, data) -> None:
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP, "team-02": finals.ANTI})
    one = dataclasses.replace(POLICY, scoring=dataclasses.replace(POLICY.scoring, finalists=1))
    before = world["journal"].read_bytes()
    with pytest.raises(freeze.FreezeError, match="more than the policy's 1"):
        freeze.freeze_field(
            world["finalists"],
            world["current"].official(),
            **_freeze_kwargs(world, data),
            policy=one,
        )
    assert world["journal"].read_bytes() == before


def test_freeze_refuses_a_round_ranked_on_another_is_mount(tmp_path, data) -> None:
    """Evaluation and ranking refuse another IS mount than the chain's (R-DATA-AMEND, gaps fix
    round 4): a ranking on another mount is journaled only by hand, and the freeze refuses it
    too."""

    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    forged = {**rank.latest_ranking(world["journal"], finals.ROUND), "store_id": "ee" * 32}
    with pytest.raises(rank.RankError, match="not the one A1's chain binds now"):
        rank.record_ranking(world["journal"], forged)
    journal.append(world["journal"], rank.IS_RANKED, forged)  # by hand
    with pytest.raises(freeze.FreezeError, match="ranked on another IS mount than A1's"):
        finals.freeze_round(world)


@pytest.mark.parametrize(
    "where, match",
    [
        ("pipeline", "ranking code changed: rank again"),
        ("fingerprint", "evaluators, or not by the ranking's"),
    ],
)
def test_freeze_refuses_a_ranking_of_other_code_or_another_evaluator(tmp_path, data, where, match):
    def forge(payload: dict) -> None:
        if where == "pipeline":
            payload["state"]["pipeline"]["fingerprint"] = "f" * 64
        else:
            payload["fingerprint"] = "f" * 64

    world = ranked(tmp_path, data, {"team-01": finals.CHEAP}, tamper_ranking=forge)
    with pytest.raises(freeze.FreezeError, match=match):
        finals.freeze_round(world)


def test_freeze_refuses_a_team_evaluated_again_after_the_ranking(tmp_path, data) -> None:
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    evaluate.evaluate_round(
        finals.ROUND,
        submissions=world["submissions"],
        store_root=data["mount"],
        out_root=world["out"],
        journal=world["journal"],
        final=True,
        rerun_reason="evaluated again after the ranking",
        evaluator=finals.FakeIS(store_id=data["mount_id"]),
    )
    with pytest.raises(freeze.FreezeError, match="evaluated again after the ranking: rank again"):
        finals.freeze_round(world)


def test_a_freeze_record_a_killed_freeze_left_is_named_removed_and_redone(
    tmp_path, data, monkeypatch
):
    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    salt = freeze.ensure_salt(world["journal"], salt_dir=world["salts"])
    kwargs = _freeze_kwargs(world, data, salt_hex=salt)
    append = journal.append

    def killed(path, event, payload):
        if event == "field_frozen":
            raise KeyboardInterrupt  # killed between the record's write and its journal line
        return append(path, event, payload)

    with monkeypatch.context() as patch:
        patch.setattr(freeze.journal_module, "append", killed)
        patch.setattr(freeze, "_unlink", lambda path: None)  # a SIGKILL runs no cleanup
        with pytest.raises(KeyboardInterrupt):
            freeze.freeze_field(world["finalists"], world["current"].official(), **kwargs)
    assert world["freeze"].exists() and not events(world["journal"], "field_frozen")
    freeze.freeze_field(world["finalists"], world["current"].official(), **kwargs)
    (incident,) = [
        p
        for p in events(world["journal"], journal.INCIDENT)
        if p["kind"] == "unjournaled_freeze_record"
    ]
    assert incident["record"] == str(world["freeze"])
    assert len(events(world["journal"], "field_frozen")) == 1


def _odd_series(seed: int) -> pd.Series:
    """2,000 daily returns, most of whose shortest reprs pandas' default float reader misreads."""

    days = pd.date_range("2021-04-05", periods=2000, freq="D", tz="UTC", unit="us")
    rng = np.random.default_rng(seed)
    return pd.Series(rng.normal(0.0, 0.02, len(days)), index=days.rename("day"), name="return")


def test_the_reference_points_daily_returns_round_trip_exactly(tmp_path) -> None:
    """Polish item 25: the reference point's daily CSVs are read back bit for bit."""

    series = _odd_series(26)
    path = tmp_path / "daily_ref-long-top20.csv"
    series.to_csv(path, index_label="day")  # as the reference point writes it
    body = {
        "store_id": "s" * 64,
        "rows": [],
        "daily": {"ref-long-top20": {"path": path.name, "sha256": sealed._sha256_file(path)}},
    }
    (tmp_path / sealed.REFERENCE_FILE).write_bytes(sealed._json_bytes(body))
    payload = {
        "out_dir": str(tmp_path),
        "artifact_sha256": sealed._sha256_file(tmp_path / sealed.REFERENCE_FILE),
    }
    read = sealed._load_references(payload)["daily"]["ref-long-top20"]
    assert read.to_numpy().tobytes() == series.to_numpy().tobytes()


# --------------------------------------------------------------------------------------------------
# the user's word stops the irreversible steps (Task 38, R-POINT-OF-NO-RETURN-ENFORCED)

STOPS = [
    ({"action": "hold"}, "hold (#"),
    ({"action": "cancel", "scope": "tournament"}, "cancelled the tournament"),
    ({"action": "cancel", "scope": finals.ROUND}, "is a cancel (scope 'r2')"),
    ({"action": "amend", "reason": "a late engine fix"}, "approves an amendment of A1"),
    ({"action": "extend_rounds", "round_id": finals.ROUND, "rounds": 1}, "'extend_rounds'"),
]
STOP_IDS = ["hold", "cancel-tournament", "cancel-round", "amend-approval", "extend"]


def _word(world: dict, decision: dict) -> None:
    decide.record_decision(world["journal"], quote="The user's words.", decision=decision)


def _common(world: dict) -> list[str]:
    return [
        "--freeze-record", str(world["record"]),
        "--journal", str(world["journal"]),
        "--out-root", str(world["holdout"]),
        "--key-file", str(world["key"]),
        "--salt-dir", str(world["salts"]),
    ]  # fmt: skip


@pytest.mark.parametrize(("decision", "words"), STOPS, ids=STOP_IDS)
def test_the_holdout_cli_refuses_the_batch_on_the_users_stop(tmp_path, data, decision, words):
    """Finding 2 of the adversarial review, on the real path: after the freeze, the user's hold,
    a cancel, an approval of an amendment that can no longer be honoured or any other word stops
    ``top40v8_holdout.py run`` -- exit 3, the journal byte for byte unchanged (no
    ``sealed_observed``), no point run or written."""

    world = one_team(tmp_path, data)
    _word(world, decision)
    before = world["journal"].read_bytes()
    done = run(
        HOLDOUT_CLI, "run", "--store-root", str(data["gen"]), "--integrity", "quick",
        *_common(world),
    )  # fmt: skip
    assert done.returncode == 3, done.stdout + done.stderr
    assert "the user's word stops the sealed holdout batch" in done.stderr
    assert words in done.stderr
    assert world["journal"].read_bytes() == before
    assert not (world["holdout"] / sealed.PRIVATE).exists()


def test_a_resume_lifts_the_hold_and_a_new_freeze_answers_a_withdrawal(tmp_path, data) -> None:
    """In process, the rule both ways: a hold refuses the batch until the user's resume; a
    withdrawal (a cancel of the round) is never lifted by a resume, only by the user's new C3
    answer -- then the batch runs and journals ``sealed_observed``."""

    world = one_team(tmp_path, data)
    official = finals.InProcessOfficial()
    _word(world, {"action": "hold"})
    with pytest.raises(sealed.SealedRefused, match=r"hold \(#[0-9]+\) is in force"):
        run_batch(world, data, official)
    _word(world, {"action": "resume"})
    _word(world, {"action": "cancel", "scope": finals.ROUND})
    _word(world, {"action": "resume"})
    with pytest.raises(sealed.SealedRefused, match="never a resume"):
        run_batch(world, data, official)
    assert not events(world["journal"], journal.SEALED_OBSERVED)
    _word(world, {"action": "freeze"})  # the user's new C3 answer
    run_batch(world, data, official)
    assert len(events(world["journal"], journal.SEALED_OBSERVED)) == 1


def test_the_release_cli_refuses_on_the_users_stop(tmp_path, data) -> None:
    """The release on the real path: a hold after the batch ran stops it -- exit 3, no
    ``release.json``, nothing journaled; after the user's resume it is released."""

    world = one_team(tmp_path, data)
    run_batch(world, data, finals.InProcessOfficial())
    _word(world, {"action": "hold"})
    before = world["journal"].read_bytes()
    done = run(HOLDOUT_CLI, "release", *_common(world))
    assert done.returncode == 3 and "the user's word stops the release" in done.stderr
    assert world["journal"].read_bytes() == before
    assert not (world["holdout"] / sealed.RELEASE).exists()
    _word(world, {"action": "resume"})
    done = run(HOLDOUT_CLI, "release", *_common(world))
    assert done.returncode == 0, done.stderr
    assert (world["holdout"] / sealed.RELEASE).exists()


# --------------------------------------------------------------------------------------------------
# a reference clone is never a desk (Task 38, R-REFERENCE-CLONE)

VERBATIM = calibration.reference_source("ref-long-top20").decode("utf-8")


def test_the_holdout_walk_skips_a_reference_clone(tmp_path, data) -> None:
    """The reference point runs every reference book and degenerate probe on the holdout too, and
    keeps their books; the release compares every finalist with each, at the IS thresholds: the
    verbatim ``ref-long-top20`` is flagged ``reference_clone`` and never among the pre-registered
    top, whatever its rank -- the release records the pairs and the flag."""

    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP, "team-02": VERBATIM})
    run_batch(world, data, finals.InProcessOfficial())
    path = sealed.release(
        world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
    )
    body = json.loads(path.read_text())
    assert "ref-long-top20" in body["reference_clones"]["team-02"]
    assert "team-01" not in body["reference_clones"]
    assert "team-02" not in body["top"]
    rows = {item["team"]: item for item in body["finalists"]}
    assert rows["team-02"]["reference_clone"] == body["reference_clones"]["team-02"]
    assert rows["team-01"]["reference_clone"] == []
    partners = {pair["reference"] for pair in body["reference_pairs"]}
    assert partners == {*references.REFERENCES, *references.PROBES}
    exact = [
        p
        for p in body["reference_pairs"]
        if p["team"] == "team-02" and p["reference"] == "ref-long-top20"
    ]
    assert exact[0]["exact"] == "stream"


def test_the_release_refuses_a_partner_book_that_changed(tmp_path, data) -> None:
    world = frozen_world(tmp_path, data, {"team-01": finals.CHEAP})
    run_batch(world, data, finals.InProcessOfficial())
    (point,) = (world["holdout"] / sealed.PRIVATE / sealed.REFERENCE_POINT).glob("attempt-*")
    target = point / "books_probe-neutral.parquet"
    target.chmod(0o600)
    target.write_bytes(target.read_bytes() + b"\0")
    with pytest.raises(sealed.SealedRefused, match="probe-neutral's books or daily returns"):
        sealed.release(
            world["record"], world["holdout"], world["journal"], key=KEY, salt_dir=world["salts"]
        )
    assert not (world["holdout"] / sealed.RELEASE).exists()


def test_freeze_rechecks_the_ranking_state_under_the_finals_lock(tmp_path, data) -> None:
    """Task 38 (adversarial review O5): a critic confirmation landing after the final ranking --
    between the CLI's own ``check_ranked`` and the freeze -- moves the ranking state; the freeze
    re-checks it under the finals lock and refuses, writing nothing: rank again first."""

    world = ranked(tmp_path, data, {"team-01": finals.CHEAP})
    candidate = world["finalists"][0].candidate_sha
    journal.append(
        world["journal"],
        "critic_reviewed",
        {
            "round_id": finals.ROUND,
            "team": "team-01",
            "candidate_sha": candidate,
            "findings": [
                {
                    "kind": "other",
                    "severity": "violation",
                    "attribution": "strategy",
                    "evidence": "a call counter tested after call 26",
                    "lines": [3],
                }
            ],
            "data_findings": [],
        },
    )
    critic.confirm_finding(
        world["journal"],
        finals.ROUND,
        "team-01",
        finding=1,
        reason="Confirmed: the counter rule.",
        attribution="strategy",
    )
    before = world["journal"].read_bytes()
    with pytest.raises(freeze.FreezeError, match="ranking no longer holds.*rank it again"):
        finals.freeze_round(world)
    assert world["journal"].read_bytes() == before and not world["freeze"].exists()
