"""Gap G6: ruling R-A1-AMENDMENT (supersedes Task 32's M13 immutability).

After A1 and before the first sealed read, a code, kit or policy fix is an amendment: the user's
verbatim approval (``user_decision {"action": "amend", "reason": ...}``), then
``top40v8_activate.py amend --reason-file R``, which writes a signed record naming the new sha256
of every changed A1-bound file, the files added and removed and the new code bindings, and
journals ``amendment {"kind": "a1_rebind", ...}``. ``activation_check.check_active`` and
``evaluate.a1_code_problems`` read A1 and the chain in journal order -- the latest bindings win --
and A2 binds the chain head; an amendment after A2 is refused. After an amendment the evaluator's
fingerprint has moved, so every team of the round is evaluated again.

In process, on a scratch checkout (``finals.activate_scratch``: real signed A1 records over it,
the code fingerprints of the sources this process runs), with the code moving by a patched
``evaluate.environment`` -- the evaluator as it is on disk -- and a scratch A1 file edited. The real
path runs the CLIs on a committed mirror with its own tournament journal: a real A1, an engine file
edited and committed, the user's approval through ``top40v8_decide.py record --quote-file``, the
amendment, A2 over it, and a second amendment after A2 refused. No A1 on the tournament journal.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament.v8_fixtures import (
    fixture_facts,
    make_fixture_mount,
    make_fixture_store,
    write_fixture_canonical,
)

from crypto_trade.tournament.v8 import (
    activation,
    activation_check,
    decide,
    docs,
    evaluate,
    freeze,
    freeze_record,
    journal,
    kit,
    provenance,
    rank,
    snapshot,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.evaluate import EvaluationRefused, Submission
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.windows import Stage, stage_bounds

ROOT = Path(__file__).resolve().parents[2]
KEY = finals.KEY
V8 = "src/crypto_trade/tournament/v8"
REAL_ENVIRONMENT = evaluate.environment
MOVED = "e" * 64
APPROVAL = {"action": "amend", "reason": "an engine bug: the fill price of a halted bar"}
# The commit a test's rebuilt generation names (R-REBUILD-PROVENANCE): in process the git checks
# are skipped (``require_committed=False``); on the real path it is a commit no mirror holds.
BUILD_COMMIT = "5ca1ab1e" * 5


@dataclasses.dataclass
class World:
    root: Path  # the scratch checkout that runs
    journal: Path
    a1: Path
    a1_file: Path
    tmp: Path


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    """A journal holding a real, signed A1 (and no A2: A2 comes after the amendments), the key at
    the organizer's key path (``evaluate.a1_code_problems`` checks the amendments' signatures with
    the journal's key)."""

    return make_world(tmp_path, monkeypatch, generation_id="a" * 64, mount_id="b" * 64)


@pytest.fixture
def real_world(tmp_path, monkeypatch, data) -> World:
    """As :func:`world`, with A1 on a real generation and IS mount (``data``, its documents in the
    checkout before A1): an evaluation reads a store whose id is A1's mount (gaps fix round 4,
    R3)."""

    return make_world(
        tmp_path,
        monkeypatch,
        generation_id=data["gen"].name,
        mount_id=data["mount"].name[3:],
        docs=data["docs"],
    )


def make_world(
    tmp_path: Path, monkeypatch, *, generation_id: str, mount_id: str, docs: dict | None = None
) -> World:
    key_path = finals.write_key(tmp_path / "keys" / "signing.key")
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", key_path)
    # A2's mount and calibration checks (R-A1-CALIBRATED) are stood in here: these worlds bind
    # stand-in ids or uncalibrated fixture data; both checks run for real in test_v8_activation
    # and on this module's real path (the CLIs: a stale mount refused, the chain's accepted)
    monkeypatch.setattr(activation, "bound_mount", lambda mount_id, root, mount: Path(root))
    monkeypatch.setattr(activation, "calibration_problems", lambda mount, policy: [])
    root = finals.use_checkout(tmp_path / "checkout", monkeypatch)
    for relative, text in (docs or {}).items():
        (root / relative).write_text(text, encoding="utf-8")
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    made = finals.activate_scratch(
        tmp_path / "act", path, generation_id=generation_id, mount_id=mount_id
    )
    lines = path.read_bytes().splitlines(keepends=True)
    assert json.loads(lines[-1])["event_type"] == "activated_a2"
    path.write_bytes(b"".join(lines[:-1]))  # A1 alone
    made["a2"].unlink()
    return World(root, path, made["a1"], made["a1_file"], tmp_path)


def move_code(monkeypatch, code: str = MOVED) -> None:
    """The evaluator's code on disk moves (an engine fix): ``environment`` and so the evaluator's
    fingerprint ``code_bindings`` takes, and what this process loaded."""

    monkeypatch.setattr(
        evaluate, "environment", lambda src=None: {**REAL_ENVIRONMENT(), "code_sha256": code}
    )
    loaded = {**evaluate.LOADED_ENVIRONMENT, "code_sha256": code}
    monkeypatch.setattr(evaluate, "LOADED_ENVIRONMENT", loaded)


def approve(world: World, decision: dict | None = None) -> journal.Record:
    return decide.record_decision(
        world.journal,
        quote="Yes -- fix the fill bug and amend A1; re-run every team.",
        decision=APPROVAL if decision is None else decision,
    )


def amend(world: World, number: int, **overrides) -> str:
    kwargs = {
        "reason": "the halted-bar fill fix, commit abc",
        "policy": POLICY,
        "key": KEY,
        "root": world.root,
        "src": activation_check.SRC_ROOT,
        "require_committed": False,
    }
    kwargs.update(overrides)
    return activation.amend(world.journal, world.tmp / f"amendment-{number}.json", **kwargs)


def check(world: World, kinds=("A1",)) -> dict:
    return activation.check_active(world.journal, KEY, kinds)


def take_a2(world: World) -> str:
    return activation.activate(
        "A2",
        world.journal,
        world.tmp / "a2-after.json",
        files=activation.default_files("A2", world.root),
        receipts=[],
        policy=POLICY,
        key=KEY,
        previous=world.a1,
        root=world.root,
        src=activation_check.SRC_ROOT,
        require_committed=False,
    )


def amendments(world: World) -> list[journal.Record]:
    return [r for r in journal.read(world.journal) if activation_check.is_amendment(r)]


# --------------------------------------------------------------------------------------------------
# the chain


def test_an_amendment_rebinds_a1_and_the_latest_bindings_win(world, monkeypatch) -> None:
    check(world)
    assert evaluate.a1_code_problems(journal.read(world.journal), journal_path=world.journal) == []
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    move_code(monkeypatch)
    with pytest.raises(activation.ActivationError) as refused:
        check(world)
    assert f"changed since A1: {V8}/a1_module.py" in str(refused.value)
    assert "the evaluator fingerprint moved since A1" in str(refused.value)
    assert "only through an amendment (R-A1-AMENDMENT" in str(refused.value)
    assert "immutable until the finals end: no amendment" not in str(refused.value)  # M13 gone
    records = journal.read(world.journal)
    assert evaluate.a1_code_problems(records, journal_path=world.journal) == [
        "the evaluator is not the one A1 bound (code_sha256 moved)"
    ]

    with pytest.raises(activation.ActivationError, match="has not approved an amendment"):
        amend(world, 1)
    approval = approve(world)
    with pytest.raises(activation.ActivationError, match="needs its reason"):
        amend(world, 1, reason="  ")
    sha = amend(world, 1)
    (entry,) = amendments(world)
    payload = entry.payload
    assert payload["kind"] == activation_check.A1_REBIND and payload["record_sha256"] == sha
    assert payload["changed"] == [f"{V8}/a1_module.py"] and payload["added"] == []
    assert payload["evaluator"]["code_sha256"] == MOVED
    assert payload["approval_sha256"] == approval.record_sha256
    assert (
        payload["previous_sha256"]
        == activation.journaled(journal.read(world.journal), "A1")[0]["record_sha256"]
    )
    record = activation_check.read_amendment(world.tmp / "amendment-1.json", KEY)
    assert record["changed"] == {f"{V8}/a1_module.py": finals.sha(world.a1_file.read_bytes())}
    assert record["reason"] == "the halted-bar fill fix, commit abc"
    assert record["approval"]["reason"] == APPROVAL["reason"]

    found = check(world)["A1"]  # A1 holds again: the latest bindings win
    assert found["files"][f"{V8}/a1_module.py"] == finals.sha(world.a1_file.read_bytes())
    assert found["bindings"]["evaluator"]["code_sha256"] == MOVED and found["amendments"] == [sha]
    records = journal.read(world.journal)
    assert evaluate.a1_code_problems(records, journal_path=world.journal) == []
    assert activation.verify(world.a1, KEY, journal_path=world.journal) == []
    assert activation.verify(world.a1, KEY)  # A1 alone no longer describes what runs

    # one approval, one amendment: the next fix needs the user again
    world.a1_file.write_text("BOUND_BY = 'A1, fixed twice'\n")
    with pytest.raises(activation.ActivationError, match="has not approved an amendment"):
        amend(world, 2)
    approve(world, {"action": "amend", "reason": "a second fix"})
    second = amend(world, 2)
    assert [r.payload["record_sha256"] for r in amendments(world)] == [sha, second]
    assert amendments(world)[1].payload["previous_sha256"] == sha
    found = check(world)["A1"]
    assert found["files"][f"{V8}/a1_module.py"] == finals.sha(world.a1_file.read_bytes())
    assert found["amendments"] == [sha, second]


def test_nothing_to_amend_is_refused(world) -> None:
    approve(world)
    with pytest.raises(activation.ActivationError, match="nothing to amend"):
        amend(world, 1)
    assert not amendments(world)


def test_a_file_added_to_the_default_set_is_bound_by_the_amendment(world, monkeypatch) -> None:
    extra = world.root / V8 / "extra_module.py"
    extra.write_text("EXTRA = 1\n")
    with pytest.raises(activation.ActivationError, match=f"added since A1: {V8}/extra_module.py"):
        check(world)
    approve(world)
    amend(world, 1)
    (entry,) = amendments(world)
    assert entry.payload["added"] == [f"{V8}/extra_module.py"]
    assert check(world)["A1"]["files"][f"{V8}/extra_module.py"] == finals.sha(extra.read_bytes())
    extra.unlink()  # removed again: a second amendment unbinds it
    with pytest.raises(activation.ActivationError, match="changed since A1"):
        check(world)
    approve(world, {"action": "amend", "reason": "the module was not needed"})
    amend(world, 2)
    assert amendments(world)[1].payload["removed"] == [f"{V8}/extra_module.py"]
    assert f"{V8}/extra_module.py" not in check(world)["A1"]["files"]


def test_an_amendment_keeps_a1_calibrated(world, monkeypatch) -> None:
    """R-A1-CALIBRATED through the chain (Task 38): an amendment is refused -- nothing journaled --
    when the calibration would not hold on the IS mount A1 binds once amended (a code fix that
    moves what the evaluator gives the references, here), and taken once it holds."""

    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    seen = []

    def gate(mount, policy):
        seen.append(mount)
        return ["probe-neutral: the score differs from the receipt's"]

    monkeypatch.setattr(activation, "calibration_problems", gate)
    before = world.journal.read_bytes()
    with pytest.raises(activation.ActivationError, match="R-A1-CALIBRATED.*probe-neutral"):
        amend(world, 1)
    assert world.journal.read_bytes() == before and seen == [world.root]  # the chain's mount
    monkeypatch.setattr(activation, "calibration_problems", lambda mount, policy: [])
    amend(world, 1)
    assert len(amendments(world)) == 1


def test_bound_mount_is_the_mount_a1_binds(data, tmp_path) -> None:
    """A2's and an amendment's IS mount (R-A1-CALIBRATED): the one A1's chain binds -- given, or
    under the checkout's data directory -- and never another."""

    mount_id = data["mount"].name[3:]
    assert activation.bound_mount(mount_id, tmp_path, data["mount"]) == data["mount"]
    with pytest.raises(activation.ActivationError, match=f"A1 binds {'f' * 12}"):
        activation.bound_mount("f" * 64, tmp_path, data["mount"])
    with pytest.raises(activation.ActivationError, match="cannot be read"):
        activation.bound_mount(mount_id, tmp_path, None)  # no data/top40v8/mounts under it
    placed = tmp_path / "data" / "top40v8" / "mounts" / data["mount"].name
    placed.parent.mkdir(parents=True)
    shutil.copytree(data["mount"], placed)
    assert activation.bound_mount(mount_id, tmp_path, None) == placed


def test_a2_binds_the_chain_head_and_no_amendment_follows_it(world, monkeypatch) -> None:
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    sha = amend(world, 1)
    take_a2(world)
    (a2,) = activation.journaled(journal.read(world.journal), "A2")
    record = activation.read_record(Path(a2["record"]), KEY)
    assert record["bindings"]["a1_chain_head"] == sha
    check(world, ("A1", "A2"))
    # after A2: amend before A2, or not at all
    world.a1_file.write_text("BOUND_BY = 'A1, fixed after A2'\n")
    approve(world, {"action": "amend", "reason": "too late"})
    with pytest.raises(activation.ActivationError, match="amend before A2, or not at all") as error:
        amend(world, 2)
    assert "A2 is journaled" in str(error.value)
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    # an amendment journaled after A2 by hand is refused by every check
    forged = dict(activation_check.read_amendment(world.tmp / "amendment-1.json", KEY))
    forged.update(number=2, previous_sha256=sha)
    out = world.tmp / "forged-after-a2.json"
    forged_sha = activation.write_record(forged, out, KEY)
    journal.append(
        world.journal,
        journal.AMENDMENT,
        activation_check.amendment_payload(forged, out, forged_sha),
    )
    with pytest.raises(activation.ActivationError, match="comes after A2"):
        check(world, ("A1", "A2"))
    records = journal.read(world.journal)
    assert evaluate.a1_code_problems(records, journal_path=world.journal) == [
        "A1's amendment 2 is not between A1 and A2: it amends nothing"
    ]


def test_an_a2_that_does_not_bind_the_head_is_refused(world, monkeypatch) -> None:
    """A2 made before the amendment's record existed in the chain -- the head it binds is A1's --
    is refused once an amendment precedes it in the journal."""

    take_a2(world)
    lines = world.journal.read_bytes().splitlines(keepends=True)
    a2_line = lines[-1]
    world.journal.write_bytes(b"".join(lines[:-1]))  # A2 is put back after an amendment, by hand
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    amend(world, 1)
    payload = json.loads(a2_line)["payload"]
    journal.append(world.journal, "activated_a2", payload)
    with pytest.raises(
        activation.ActivationError, match="does not bind the head of A1's amendment"
    ):
        check(world, ("A1", "A2"))


def test_the_sealed_read_closes_the_door(world) -> None:
    journal.append(world.journal, journal.SEALED_OBSERVED, {"batch": "x"})
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    with pytest.raises(activation.ActivationError, match="no amendment is accepted any more"):
        amend(world, 1)


def test_the_approval_decision_names_its_reason(world) -> None:
    with pytest.raises(decide.DecisionError, match="non-empty 'reason'"):
        approve(world, {"action": "amend"})
    with pytest.raises(decide.DecisionError, match="non-empty 'reason'"):
        approve(world, {"action": "amend", "reason": "  "})


OTHER = dataclasses.replace(
    POLICY, scoring=dataclasses.replace(POLICY.scoring, divergence_sharpe=2.5)
)  # a policy fix


@pytest.fixture(scope="module")
def rebuilt(tmp_path_factory) -> dict:
    """The data rebuilt under the fixed policy (R-FINAL-POLICY): a generation reaching the IS end
    and its IS mount, their manifests recording ``OTHER``'s sha256, and the documents rendered from
    that mount under ``OTHER``."""

    root = tmp_path_factory.mktemp("amend-rebuilt")
    facts = fixture_facts(weeks=331, start="2020-01-06")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(snapshot, "policy_sha256", lambda policy=None: policy_sha256(OTHER))
        canonical = write_fixture_canonical(root / "canonical", weeks=331, start="2020-01-06")
        generation_id = snapshot.build_generation(
            canonical, root / "top40v8" / "gen", end=facts.end, start=facts.start
        )
        generation = root / "top40v8" / "gen" / generation_id
        mount = make_fixture_mount(generation, stage_bounds(Stage.IS)[1])
    provenance.write_build_manifest(generation, commit=BUILD_COMMIT)  # the pipeline's last step
    return {"gen": generation, "mount": mount, "docs": docs.render(mount, OTHER)}


@pytest.fixture(scope="module")
def fixed(tmp_path_factory) -> dict:
    """A data fix under the same policy (ruling R-DATA-AMEND): another generation (another seed)
    reaching the IS end, its IS mount, the documents rendered from it, and the build manifest the
    build pipeline records (R-REBUILD-PROVENANCE)."""

    root = tmp_path_factory.mktemp("amend-fixed")
    generation = make_fixture_store(root, weeks=331, start="2020-01-06", seed=1)
    mount = make_fixture_mount(generation, stage_bounds(Stage.IS)[1])
    provenance.write_build_manifest(generation, commit=BUILD_COMMIT)
    return {"gen": generation, "mount": mount, "docs": docs.render(mount)}


def rebind(world: World, rebuilt: dict) -> None:
    """The fix lands: the documents rendered from the rebuilt mount under the fixed policy."""

    for relative, text in rebuilt["docs"].items():
        (world.root / relative).write_text(text, encoding="utf-8")


def test_a_policy_fix_needs_the_data_rebuilt_under_it(world, rebuilt) -> None:
    with pytest.raises(activation.ActivationError, match="the policy in force is not the one A1"):
        activation.check_active(world.journal, KEY, ("A1",), policy=OTHER)
    approve(world, {"action": "amend", "reason": "a policy fix"})
    with pytest.raises(activation.ActivationError, match="the holdout can never open"):
        amend(world, 1, policy=OTHER)  # without the data rebuilt under it
    with pytest.raises(activation.ActivationError, match="names both the generation"):
        amend(world, 1, policy=OTHER, generation=rebuilt["gen"])
    with pytest.raises(activation.ActivationError, match="stale data"):
        amend(world, 1, generation=rebuilt["gen"], mount=rebuilt["mount"])  # under POLICY
    with pytest.raises(activation.ActivationError, match="documents drifted"):
        amend(world, 1, policy=OTHER, generation=rebuilt["gen"], mount=rebuilt["mount"])
    rebind(world, rebuilt)
    # R-REBUILD-PROVENANCE (fix round 3, N2): no build manifest, no amendment
    built = provenance.manifest_path(rebuilt["gen"])
    aside = built.with_name("aside.json")
    built.rename(aside)
    try:
        with pytest.raises(activation.ActivationError, match="R-REBUILD-PROVENANCE") as refused:
            amend(world, 1, policy=OTHER, generation=rebuilt["gen"], mount=rebuilt["mount"])
        assert "has no build manifest" in str(refused.value)
    finally:
        aside.rename(built)
    assert not amendments(world)
    amend(world, 1, policy=OTHER, generation=rebuilt["gen"], mount=rebuilt["mount"])
    (entry,) = amendments(world)
    assert entry.payload["policy_sha256"] == policy_sha256(OTHER)
    assert entry.payload["generation_id"] == rebuilt["gen"].name
    assert entry.payload["mount_id"] == rebuilt["mount"].name[3:]
    found = activation.check_active(world.journal, KEY, ("A1",), policy=OTHER)["A1"]
    assert found["policy_sha256"] == policy_sha256(OTHER)
    assert found["bindings"]["generation_id"] == rebuilt["gen"].name
    assert found["bindings"]["mount_id"] == rebuilt["mount"].name[3:]
    with pytest.raises(activation.ActivationError, match="the policy in force is not the one A1"):
        check(world)  # the old policy no longer runs


def test_the_freeze_binds_the_amended_policy_and_data(world, rebuilt) -> None:
    """C1 (fix round 1): a policy fix amended before A2, with the data rebuilt under it -- A2 over
    it, then the field freezes under the new policy and the rebuilt generation. An un-amended drift
    still refuses, and so do A1's original data."""

    rebind(world, rebuilt)
    approve(world, {"action": "amend", "reason": "a policy fix"})
    amend(world, 1, policy=OTHER, generation=rebuilt["gen"], mount=rebuilt["mount"])
    head = amendments(world)[0].payload["record_sha256"]
    generation_id, mount_id = rebuilt["gen"].name, rebuilt["mount"].name[3:]
    paths = finals.ranked_round(
        world.tmp / "round",
        {"team-01": finals.CHEAP},
        mount_id=mount_id,
        generation_id=generation_id,
        journal_path=world.journal,
        store_root=rebuilt["mount"],
    )
    activation.activate(
        "A2",
        world.journal,
        world.tmp / "a2-after.json",
        files=activation.default_files("A2", world.root),
        receipts=[],
        policy=OTHER,
        key=KEY,
        previous=world.a1,
        root=world.root,
        src=activation_check.SRC_ROOT,
        require_committed=False,
    )
    salt = freeze.ensure_salt(world.journal, salt_dir=paths["salts"])

    def freeze_it(**overrides):
        kwargs = {
            "journal": world.journal,
            "out": world.tmp / "freeze" / "freeze-record.json",
            "key": KEY,
            "generation_id": generation_id,
            "mount_id": mount_id,
            "salt_hex": salt,
            "candidates": paths["candidates"],
            "policy": OTHER,
        }
        kwargs.update(overrides)
        return freeze.freeze_field(paths["finalists"], paths["current"].official(), **kwargs)

    original = r"binds generation a{12} and mount b{12}, but A1 bound"
    with pytest.raises(freeze.FreezeError, match=original):
        freeze_it(generation_id="a" * 64, mount_id="b" * 64)  # A1's original data
    with pytest.raises(freeze.FreezeError, match="the policy in force is not the one A1"):
        freeze_it(policy=POLICY)  # the policy before the fix
    lock = world.root / "uv.lock"  # an A1-bound file no amendment rebound
    saved = lock.read_bytes()
    lock.write_bytes(saved + b"# drift\n")
    with pytest.raises(freeze.FreezeError, match="changed since A1: uv.lock"):
        freeze_it()
    lock.write_bytes(saved)
    out = freeze_it()
    (frozen,) = [r.payload for r in journal.read(world.journal) if r.event_type == "field_frozen"]
    assert frozen["policy_sha256"] == policy_sha256(OTHER)
    assert (frozen["generation_id"], frozen["mount_id"]) == (generation_id, mount_id)
    assert frozen["a1_chain_head"] == head
    record = freeze_record.verify_freeze_record(out, KEY)
    assert record.policy_sha256 == policy_sha256(OTHER)


def test_a_decision_with_no_reason_approves_nothing(world) -> None:
    """Written by hand past the decide CLI's own check: still no approval."""

    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    journal.append(
        world.journal,
        journal.USER_DECISION,
        {"quote": "Amend.", "decision": {"action": "amend", "reason": "  "}},
    )
    with pytest.raises(activation.ActivationError, match="has not approved an amendment"):
        amend(world, 1)


def test_an_amendment_that_would_still_not_hold_is_refused(world) -> None:
    """An amendment rebinds files, the policy and the code -- never the pinned CLI."""

    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    cli = world.tmp / "act" / "codex-stand-in"
    cli.write_bytes(cli.read_bytes() + b"# re-pinned\n")
    approve(world)
    with pytest.raises(
        activation.ActivationError, match="even amended, A1 would not hold"
    ) as error:
        amend(world, 1)
    assert "the pinned CLI A1 bound changed" in str(error.value)
    assert not amendments(world)


# --------------------------------------------------------------------------------------------------
# a chain that does not verify


def forge(world: World, number: int, **changes) -> Path:
    """Amendment ``number`` written and journaled by hand: the first one's record with
    ``changes`` (``payload`` replaces fields of its journal payload; ``key`` signs it)."""

    record = dict(activation_check.read_amendment(world.tmp / "amendment-1.json", KEY))
    payload_changes = changes.pop("payload", {})
    key = changes.pop("key", KEY)
    record.update(number=number, **changes)
    out = world.tmp / f"forged-{number}.json"
    sha = activation.write_record(record, out, key)
    payload = {**activation_check.amendment_payload(record, out, sha), **payload_changes}
    journal.append(world.journal, journal.AMENDMENT, payload)
    return out


@pytest.fixture
def amended(world, monkeypatch) -> World:
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    amend(world, 1)
    check(world)
    return world


def test_a_record_signed_with_another_key_is_refused(amended) -> None:
    sha = amendments(amended)[0].payload["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "forged"})
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
        key=b"another key of at least thirty-two bytes!",
    )
    with pytest.raises(activation.ActivationError, match="signature does not verify"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert len(problems) == 1 and "amendment 2's signature does not verify" in problems[0]


def test_an_amendment_without_an_approval_before_it_is_refused(amended) -> None:
    sha = amendments(amended)[0].payload["record_sha256"]
    # it names the first amendment's approval, which comes before the previous link
    forge(amended, 2, previous_sha256=sha)
    with pytest.raises(activation.ActivationError, match="has no approval of the user's"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [
        "A1's amendment 2 has no approval of the user's, as their latest word, before it"
    ]


@pytest.mark.parametrize(
    "misdescribed",
    [
        {"evaluator": {"code_sha256": "f" * 64}},
        {"mount_id": "c" * 64},  # fix round 3, N1: a payload never steers the chain's mount
    ],
    ids=["evaluator", "mount"],
)
def test_a_payload_that_misdescribes_its_record_is_refused(amended, misdescribed) -> None:
    sha = amendments(amended)[0].payload["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "forged"})
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
        payload=misdescribed,
    )
    with pytest.raises(activation.ActivationError, match="does not describe"):
        check(amended)
    records = journal.read(amended.journal)
    problems = evaluate.a1_code_problems(records, journal_path=amended.journal)
    assert problems == ["A1's amendment 2's record does not bind what its journal payload says"]
    assert evaluate.a1_mounts(records, journal_path=amended.journal) == ("b" * 64, "b" * 64)


def test_a_link_out_of_the_chain_is_refused(amended) -> None:
    approval = approve(amended, {"action": "amend", "reason": "forged"})
    a1_sha = activation.journaled(journal.read(amended.journal), "A1")[0]["record_sha256"]
    forge(  # it skips the first amendment: chained to A1
        amended,
        2,
        previous_sha256=a1_sha,
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
    )
    with pytest.raises(activation.ActivationError, match="does not chain to A1"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == ["A1's amendment 2 does not chain to the link before it"]


def test_a_replaced_record_file_is_refused(amended) -> None:
    path = amended.tmp / "amendment-1.json"
    data = path.read_bytes()
    path.chmod(0o644)
    path.write_bytes(data.replace(b'"number": 1', b'"number": 1 '))
    with pytest.raises(activation.ActivationError):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [f"A1's amendment 1's record {path} is not the file it journaled"]
    path.unlink()
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert len(problems) == 1 and "cannot be read" in problems[0]


def test_a_record_file_replaced_by_another_signed_record_is_refused(amended) -> None:
    """Canonical and signed, describing the same bindings -- but not the bytes journaled."""

    path = amended.tmp / "amendment-1.json"
    record = dict(activation_check.read_amendment(path, KEY))
    record["reason"] = "another reason, signed again"
    path.unlink()
    activation.write_record(record, path, KEY)
    with pytest.raises(activation.ActivationError, match="is not the record A1's amendment 1"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [f"A1's amendment 1's record {path} is not the file it journaled"]


def test_an_amendment_naming_a_decision_that_approves_nothing_is_refused(amended) -> None:
    sha = amendments(amended)[0].payload["record_sha256"]
    hold = decide.record_decision(amended.journal, quote="Hold.", decision={"action": "hold"})
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": hold.sequence, "record_sha256": hold.record_sha256},
    )
    with pytest.raises(activation.ActivationError, match="has no approval of the user's"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [
        "A1's amendment 2 has no approval of the user's, as their latest word, before it"
    ]


def test_an_approval_with_no_reason_approves_nothing_in_the_chain(amended) -> None:
    """Both readers -- the checker and the evaluation's own -- refuse an amendment whose approval
    names no reason (written by hand past the decide CLI's check)."""

    sha = amendments(amended)[0].payload["record_sha256"]
    bare = journal.append(
        amended.journal,
        journal.USER_DECISION,
        {"quote": "Amend.", "decision": {"action": "amend", "reason": " "}},
    )
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": bare.sequence, "record_sha256": bare.record_sha256},
    )
    with pytest.raises(activation.ActivationError, match="has no approval of the user's"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [
        "A1's amendment 2 has no approval of the user's, as their latest word, before it"
    ]


def test_an_amendment_made_in_another_checkout_is_refused(amended) -> None:
    sha = amendments(amended)[0].payload["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "made elsewhere"})
    record = activation_check.read_amendment(amended.tmp / "amendment-1.json", KEY)
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
        bindings={**dict(record["bindings"]), "root": "/elsewhere"},
    )
    with pytest.raises(activation.ActivationError, match="made in another checkout"):
        check(amended)


def test_an_approval_named_by_its_sequence_but_another_sha_is_refused(amended) -> None:
    """I1 (fix round 1): the approval is bound by its bytes (record sha256), not its place."""

    sha = amendments(amended)[0].payload["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "the real words"})
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": approval.sequence, "record_sha256": "f" * 64},
    )
    with pytest.raises(activation.ActivationError, match="has no approval of the user's"):
        check(amended)


@pytest.mark.parametrize("field", ["number", "a1_sha256"])
def test_a_link_with_another_number_or_a1_is_refused(amended, field) -> None:
    """The link kept right (``previous_sha256``), the amendment's number or its A1 wrong."""

    sha = amendments(amended)[0].payload["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "forged"})
    forged = forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
    )
    record = dict(activation_check.read_amendment(forged, KEY))
    record[field] = 7 if field == "number" else "c" * 64
    # journal the wrong one in place of the right one: rewind the journal by one record
    lines = amended.journal.read_bytes().splitlines(keepends=True)
    amended.journal.write_bytes(b"".join(lines[:-1]))
    out = amended.tmp / f"wrong-{field}.json"
    wrong = activation.write_record(record, out, KEY)
    journal.append(
        amended.journal, journal.AMENDMENT, activation_check.amendment_payload(record, out, wrong)
    )
    with pytest.raises(activation.ActivationError, match="does not chain to A1"):
        check(amended)


@pytest.mark.parametrize("action", ["cancel", "hold"])
def test_a_later_decision_withdraws_the_approval(world, action) -> None:
    """M1 (fix round 1): the approval must be the user's latest word."""

    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    later = (
        {"action": "cancel", "scope": "tournament"} if action == "cancel" else {"action": "hold"}
    )
    decide.record_decision(world.journal, quote=f"{action}!", decision=later)
    with pytest.raises(activation.ActivationError, match=f"latest decision is '{action}'"):
        amend(world, 1)
    assert not amendments(world)
    approve(world, {"action": "amend", "reason": "asked again"})
    amend(world, 1)  # asked again, the approval is the latest word
    check(world)


def test_a_chain_link_whose_approval_was_withdrawn_is_refused(amended) -> None:
    """Forged by hand: amendment 2 names an approval a later hold withdrew."""

    sha = amendments(amended)[0].payload["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "approved, then held"})
    decide.record_decision(amended.journal, quote="Hold.", decision={"action": "hold"})
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
    )
    with pytest.raises(activation.ActivationError, match="approval was withdrawn"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [
        "A1's amendment 2 has no approval of the user's, as their latest word, before it"
    ]


def test_a_chain_link_naming_a_superseded_approval_is_refused(amended) -> None:
    """N4 (fix round 3): approval A, then approval B, then a link naming A. The checker refuses it
    (``withdrawn_by`` finds B) and so does the evaluation's own reader of the chain."""

    sha = amendments(amended)[0].payload["record_sha256"]
    first = approve(amended, {"action": "amend", "reason": "approved once"})
    approve(amended, {"action": "amend", "reason": "approved again, in other words"})
    forge(
        amended,
        2,
        previous_sha256=sha,
        approval={"sequence": first.sequence, "record_sha256": first.record_sha256},
    )
    with pytest.raises(activation.ActivationError, match="approval was withdrawn"):
        check(amended)
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == [
        "A1's amendment 2 has no approval of the user's, as their latest word, before it"
    ]


def test_the_evaluation_reads_the_link_and_approval_from_the_signed_record(amended) -> None:
    """M6 (fix round 1): a payload naming the right link while its record names another."""

    sha = amendments(amended)[0].payload["record_sha256"]
    a1_sha = activation.journaled(journal.read(amended.journal), "A1")[0]["record_sha256"]
    approval = approve(amended, {"action": "amend", "reason": "forged"})
    forge(
        amended,
        2,
        previous_sha256=a1_sha,  # the signed record skips amendment 1 ...
        approval={"sequence": approval.sequence, "record_sha256": approval.record_sha256},
        payload={"previous_sha256": sha},  # ... its journal payload says it does not
    )
    problems = evaluate.a1_code_problems(
        journal.read(amended.journal), journal_path=amended.journal
    )
    assert problems == ["A1's amendment 2's record does not bind what its journal payload says"]


def test_verify_a2_names_an_unbound_chain_head(world) -> None:
    """M7 (fix round 1): ``verify A2`` checks the head as the gate does."""

    take_a2(world)
    (a2,) = activation.journaled(journal.read(world.journal), "A2")
    a2_path = Path(a2["record"])
    assert activation.verify(a2_path, KEY, journal_path=world.journal) == []
    lines = world.journal.read_bytes().splitlines(keepends=True)
    world.journal.write_bytes(b"".join(lines[:-1]))
    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    amend(world, 1)
    journal.append(world.journal, "activated_a2", a2)
    problems = activation.verify(a2_path, KEY, journal_path=world.journal)
    assert problems and problems[0].startswith("A2 does not bind the head of A1's amendment chain")


def test_amend_checks_its_own_inputs_first(world, tmp_path, monkeypatch) -> None:
    """M2 (fix round 1): amend's pre-checks, each on its own."""

    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    with pytest.raises(activation.ActivationError, match="made in the checkout that runs"):
        amend(world, 1, root=tmp_path / "another-checkout")
    data = world.journal.read_bytes()
    lines = data.splitlines(keepends=True)
    index = next(i for i, line in enumerate(lines) if b'"activated_a1"' in line)
    stored = json.loads(lines[index])
    a1_path = Path(stored["payload"]["record"])
    a1_bytes = a1_path.read_bytes()
    # the record the journal names, replaced by another A1-shaped record: not the one journaled
    record = activation.read_record(a1_path, KEY)
    a1_path.chmod(0o644)
    a1_path.unlink()
    activation.write_record({**record, "created_at": "2026-01-01T00:00:00Z"}, a1_path, KEY)
    with pytest.raises(activation.ActivationError, match="is not the A1 record the journal holds"):
        amend(world, 1)
    a1_path.chmod(0o644)
    a1_path.unlink()
    a1_path.write_bytes(a1_bytes)


def test_amend_refuses_while_a_round_runner_runs(world) -> None:
    """N5 (fix round 3): a runner never runs across an amendment -- amend reads the runner lock
    (read-only, ``round.runner_held``) and tells the operator to stop the service first."""

    world.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(world)
    with rounds._runner_lock(world.journal, "a runner in this test"):
        with pytest.raises(
            activation.ActivationError, match="holds this journal's runner lock"
        ) as busy:
            amend(world, 1)
        assert "stop it first (top40v8_service.sh stop)" in str(busy.value)
    assert not amendments(world)
    amend(world, 1)  # stopped: it amends
    check(world)


def scratch_world(tmp_path: Path, monkeypatch, **options) -> World:
    """A world as the fixture makes it, with ``finals.activate_scratch``'s forgeries."""

    key_path = finals.write_key(tmp_path / "keys" / "signing.key")
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.setattr(activation, "bound_mount", lambda mount_id, root, mount: Path(root))
    monkeypatch.setattr(activation, "calibration_problems", lambda mount, policy: [])
    root = finals.use_checkout(tmp_path / "checkout", monkeypatch)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    made = finals.activate_scratch(
        tmp_path / "act", path, generation_id="a" * 64, mount_id="b" * 64, **options
    )
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    made["a2"].unlink()
    return World(root, path, made["a1"], made["a1_file"], tmp_path)


def test_amend_refuses_an_a1_its_journal_misdescribes(tmp_path, monkeypatch) -> None:
    def misdescribe(kind: str, payload: dict) -> None:
        if kind == "A1":
            payload["files"] = int(payload["files"]) + 1

    made = scratch_world(tmp_path, monkeypatch, payloads=misdescribe)
    made.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(made)
    with pytest.raises(activation.ActivationError, match="activated_a1 does not describe"):
        amend(made, 1)


def test_amend_refuses_an_a1_made_in_another_checkout(tmp_path, monkeypatch) -> None:
    made = scratch_world(tmp_path, monkeypatch, a1_bindings={"root": "/elsewhere"})
    made.a1_file.write_text("BOUND_BY = 'A1, fixed'\n")
    approve(made)
    with pytest.raises(activation.ActivationError, match="A1 was made in another checkout"):
        amend(made, 1)


# --------------------------------------------------------------------------------------------------
# after an amendment every team is evaluated again (spec §7; R-EVALUATOR-FINGERPRINT)


def closed_round(world: World, teams: dict[str, str]) -> dict[str, Submission]:
    """Round ``finals.ROUND`` opened, every team's submission received, closed."""

    path = world.journal
    journal.append(
        path,
        "round_opened",
        {
            "round_id": finals.ROUND,
            "teams": sorted(teams),
            "order": rounds.salted_order(sorted(teams), finals.ROUND_SALT),
            "salt_hex": finals.ROUND_SALT,
        },
    )
    submissions = {}
    for team, source in teams.items():
        digest = finals.sha(source)
        directory = world.tmp / "harvest" / team / "candidates" / digest
        directory.mkdir(parents=True)
        (directory / kit.STRATEGY).write_text(source, encoding="utf-8")
        receipt = finals.sha(f"receipt-{team}")
        journal.append(
            path,
            "submission_received",
            {
                "round_id": finals.ROUND,
                "team": team,
                "receipt_sha256": receipt,
                "candidate_sha": digest,
                "valid": True,
                "harvested_at": 1.0,
                "harvested_utc": "2026-10-05T00:00:00Z",
                "confirmed": True,
                "counts": True,
            },
        )
        submissions[team] = Submission(
            team, digest, directory, finals.ROUND, receipt, trial_count=2
        )
    journal.append(path, "round_closed", {"round_id": finals.ROUND})
    return submissions


def test_after_an_amendment_every_team_is_evaluated_again(real_world, data, monkeypatch) -> None:
    world = real_world
    teams = {"team-01": finals.CHEAP, "team-02": finals.ANTI}
    path = world.journal
    submissions = closed_round(world, teams)

    def run(*names: str, why: str | None = None) -> None:
        evaluate.evaluate_round(
            finals.ROUND,
            submissions={name: submissions[name] for name in names},
            store_root=data["mount"],
            out_root=world.tmp / "official",
            journal=path,
            final=True,
            rerun_reason=why,
            evaluator=finals.FakeIS(store_id=data["mount"].name[3:]),
        )

    def current():
        return evaluate.current_results(path, finals.ROUND, final=True)

    run(*teams)
    before = current().fingerprint
    # the engine fix lands: the evaluator moved, nothing evaluates or ranks until A1 is amended
    move_code(monkeypatch)
    with pytest.raises(EvaluationRefused, match="A1 does not hold: the evaluator"):
        current()
    with pytest.raises(EvaluationRefused, match="A1 does not hold: the evaluator"):
        run("team-01", why="the halted-bar fill fix")
    approve(world)
    amend(world, 1)
    # amended: A1 holds, but the round's evaluations are another evaluator's
    with pytest.raises(EvaluationRefused, match="code changed since evaluation") as stale:
        current()
    assert "A1 does not hold" not in str(stale.value)
    run("team-01", why="amendment 1: the halted-bar fill fix")
    with pytest.raises(EvaluationRefused, match="different evaluators"):
        current()  # one team re-run: a mixed round is never ranked
    run("team-02", why="amendment 1: the halted-bar fill fix")
    done = current()
    assert done.fingerprint != before and sorted(done.results) == sorted(teams)
    assert {item.payload["evaluator"]["code_sha256"] for item in done.results.values()} == {MOVED}


def _evaluate_cli():
    spec = importlib.util.spec_from_file_location(
        "top40v8_evaluate_cli_amend", ROOT / "scripts" / "top40v8_evaluate.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_after_a_data_amendment_every_team_is_evaluated_again_on_the_chains_mount(
    real_world, data, fixed, monkeypatch, capsys
) -> None:
    """N1 (fix round 3), ruling R-DATA-AMEND: a data-only amendment (a new generation and IS mount
    under the same policy) leaves every evaluation on A1's mount stale although no fingerprint
    moved -- ``current_results`` (so the critic, rank, publish and the packet) and
    ``record_ranking`` refuse "data amended: re-evaluate every team", ``evaluate_round`` refuses
    another IS mount than the chain's, and once every team ran again on the chain's mount, the
    rank CLI ranks on it."""

    world = real_world
    teams = {"team-01": finals.CHEAP, "team-02": finals.ANTI}
    path = world.journal
    submissions = closed_round(world, teams)
    mount_id, original = fixed["mount"].name[3:], data["mount"].name[3:]

    def run(*names: str, store_root: Path, store_id: str, why: str | None = None) -> None:
        evaluate.evaluate_round(
            finals.ROUND,
            submissions={name: submissions[name] for name in names},
            store_root=store_root,
            out_root=world.tmp / "official",
            journal=path,
            final=True,
            rerun_reason=why,
            evaluator=finals.FakeIS(store_id=store_id),
        )

    def current():
        return evaluate.current_results(path, finals.ROUND, final=True)

    run(*teams, store_root=data["mount"], store_id=original)  # on A1's own mount
    before = current()
    ranked, finalists = rank.is_ranking(before.official(), lambda a, b: False)
    old_ranking = rank.ranking_payload(
        finals.ROUND, ranked, finalists, final=True, current=before, journal=path
    )
    # the data fix: rebuilt, documents re-rendered, approved, amended (no code moved)
    rebind(world, fixed)
    approve(world, {"action": "amend", "reason": "a data fix"})
    amend(world, 1, generation=fixed["gen"], mount=fixed["mount"])
    records = journal.read(path)
    assert evaluate.a1_mounts(records, journal_path=path) == (original, mount_id)
    with pytest.raises(EvaluationRefused, match="data amended: re-evaluate every team") as stale:
        current()
    for team in teams:
        assert f"{team} was evaluated on IS mount {original[:12]}" in str(stale.value)
    # the rank CLI refuses, before it journals anything; nor is the old ranking recorded
    cli = _evaluate_cli()
    monkeypatch.setattr(cli.loadguard, "check", lambda: None)  # pytest imported v8 first
    rank_args = [
        "rank", "--round", finals.ROUND, "--journal", str(path), "--store-root",
        str(fixed["mount"]), "--final",
    ]  # fmt: skip
    capsys.readouterr()
    assert cli.main(rank_args) == 3
    assert "data amended: re-evaluate every team" in capsys.readouterr().err
    assert len(journal.read(path)) == len(records)
    with pytest.raises(rank.RankError, match="data amended: re-evaluate every team"):
        rank.record_ranking(path, old_ranking)
    # evaluated again on another mount than the chain's: refused
    other = make_fixture_mount(fixed["gen"], "2021-03-08")
    with pytest.raises(EvaluationRefused, match="data amended: re-evaluate every team"):
        run("team-01", store_root=other, store_id=other.name[3:], why="the data fix")
    # on the chain's mount, team by team: the round is current once every team ran again
    run("team-01", store_root=fixed["mount"], store_id=mount_id, why="amendment 1: the data fix")
    with pytest.raises(EvaluationRefused, match="data amended") as half:
        current()
    assert "team-02 was evaluated" in str(half.value)
    assert "team-01 was evaluated" not in str(half.value)
    run("team-02", store_root=fixed["mount"], store_id=mount_id, why="amendment 1: the data fix")
    done = current()
    assert {item.payload["evaluator"]["store_id"] for item in done.results.values()} == {mount_id}
    assert done.fingerprint != before.fingerprint
    # the stand-in evaluator's daily returns are not on the references' days: no pairs to compare
    monkeypatch.setattr(cli.uniqueness, "pairs", lambda results, reference: [])
    monkeypatch.setattr(cli.uniqueness, "reference_pairs", lambda results, partners, reference: [])
    assert cli.main(rank_args) == 0, capsys.readouterr().err
    (ranking,) = [r.payload for r in journal.read(path) if r.event_type == rank.IS_RANKED]
    assert ranking["store_id"] == mount_id


def test_a_chain_that_rebinds_the_data_back_leaves_the_other_mounts_results_stale(
    real_world, data, fixed
) -> None:
    """Gaps fix round 4, R2: an evaluation is current only on the mount A1's chain binds **now**,
    whatever A1's own mount was -- before any data amendment (an evaluation that read another
    mount than A1's), and after a chain A -> B -> A (the B results are stale again)."""

    world = real_world
    teams = {"team-01": finals.CHEAP, "team-02": finals.ANTI}
    path = world.journal
    submissions = closed_round(world, teams)
    first, other = data["mount"].name[3:], fixed["mount"].name[3:]
    store = {first: data["mount"], other: fixed["mount"]}

    def run(*names: str, on: str, read: str | None = None, why: str | None = None) -> None:
        evaluate.evaluate_round(
            finals.ROUND,
            submissions={name: submissions[name] for name in names},
            store_root=store[on],
            out_root=world.tmp / "official",
            journal=path,
            final=True,
            rerun_reason=why,
            evaluator=finals.FakeIS(store_id=on if read is None else read),
        )

    def current():
        return evaluate.current_results(path, finals.ROUND, final=True)

    # before any data amendment: a run that read another mount than A1's is not current
    run(*teams, on=first, read=other)
    with pytest.raises(EvaluationRefused, match="not on A1's IS mount") as refused:
        current()
    assert f"team-01 was evaluated on IS mount {other[:12]}" in str(refused.value)
    run(*teams, on=first, why="on A1's mount")
    current()
    # A -> B: every team again on B
    rebind(world, fixed)
    approve(world, {"action": "amend", "reason": "a data fix"})
    amend(world, 1, generation=fixed["gen"], mount=fixed["mount"])
    run(*teams, on=other, why="amendment 1: the data fix")
    assert {r.payload["evaluator"]["store_id"] for r in current().results.values()} == {other}
    # B -> A: back on A1's own mount, the B results are stale
    rebind(world, data)
    approve(world, {"action": "amend", "reason": "the data fix withdrawn"})
    amend(world, 2, generation=data["gen"], mount=data["mount"])
    records = journal.read(path)
    assert evaluate.a1_mounts(records, journal_path=path) == (first, first)
    with pytest.raises(EvaluationRefused, match="data amended: re-evaluate every team") as stale:
        current()
    for team in teams:
        assert f"{team} was evaluated on IS mount {other[:12]}" in str(stale.value)
    with pytest.raises(EvaluationRefused, match="data amended: re-evaluate every team"):
        run("team-01", on=other, why="amendment 2")  # B is no longer the chain's
    run(*teams, on=first, why="amendment 2: back on A1's data")
    assert {r.payload["evaluator"]["store_id"] for r in current().results.values()} == {first}


def test_evaluate_round_refuses_a_store_root_with_no_readable_manifest(real_world, data) -> None:
    """Gaps fix round 4, R3: the store root's manifest is always read -- never skipped for a
    stand-in evaluator -- and a root without one is refused before anything is evaluated."""

    world = real_world
    submissions = closed_round(world, {"team-01": finals.CHEAP})
    fake = finals.FakeIS(store_id=data["mount"].name[3:])
    before = len(journal.read(world.journal))
    with pytest.raises(EvaluationRefused, match="holds no readable store manifest"):
        evaluate.evaluate_round(
            finals.ROUND, submissions=submissions, store_root=world.tmp,
            out_root=world.tmp / "official", journal=world.journal, final=True, evaluator=fake,
        )  # fmt: skip
    assert len(journal.read(world.journal)) == before


# --------------------------------------------------------------------------------------------------
# the real path: the CLIs on a committed mirror with its own tournament journal


def run_script(mirror: Path, home: Path, script: str, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        **finals.THREADS,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(mirror / "src"),
        "HOME": str(home),
    }
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(mirror / "scripts" / script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=mirror,
        check=False,
        timeout=1800,
    )


def record_provenance(mirror: Path, home: Path, generation: Path) -> subprocess.CompletedProcess:
    """Exercise provenance with an executed synthetic chain in the mirror's committed tree.

    Tiny stage outputs test the receipt mechanics; they do not certify a market-data build.
    """

    env = {
        **os.environ,
        **finals.THREADS,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(mirror / "src"),
        "HOME": str(home),
    }
    return subprocess.run(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-c",
            """
import crypto_trade.tournament.v8.loadguard
import sys
from pathlib import Path
from crypto_trade.tournament.v8 import build_chain, provenance

generation = Path(sys.argv[1])
work = generation.parent / 'synthetic-build-receipts'
work.mkdir()
seed = work / 'seed'
seed.write_text('synthetic input')
chain = build_chain.BuildChain(work / 'chain.jsonl')
previous = seed
for stage in build_chain.STAGES:
    output = generation if stage == 'snapshot' else work / stage
    def execute(output=output, stage=stage):
        if stage != 'snapshot':
            output.write_text('executed synthetic ' + stage)
        return 0
    chain.run_stage(stage, [previous], [output], execute, parameters={
        'argv': ['synthetic-fixture', stage],
        'effective': {'synthetic': True},
        'plan_sha256': build_chain.digest('synthetic-amendment-fixture'),
    })
    previous = output
print(provenance.record_build(generation, chain=chain.path))
""",
            str(generation),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=mirror,
        check=False,
        timeout=600,
    )


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> dict:
    gen = make_fixture_store(tmp_path_factory.mktemp("amend-gen"), weeks=331, start="2020-01-06")
    mount = make_fixture_mount(gen, stage_bounds(Stage.IS)[1])
    provenance.write_build_manifest(gen, commit=BUILD_COMMIT)  # a data amendment may rebind it
    return {"gen": gen, "mount": mount, "docs": docs.render(mount)}


def test_the_cli_amends_a1_before_a2_and_never_after(tmp_path, data) -> None:
    root = finals.make_mirror(tmp_path / "repo")
    for relative, text in data["docs"].items():
        (root / relative).write_text(text, encoding="utf-8")
    finals.commit(root)
    private = root / "tournament" / "top40-v8" / "private"
    home = tmp_path / "home"
    tournament = private / "journal.jsonl"  # the mirror's probes.JOURNAL
    cli = finals.pinned_cli(home, private / "toolchain.json")
    finals.write_receipts(
        private / "spikes",
        tournament,
        rehearsal=root / "tournament/top40-v8/rehearsal/RECEIPT.json",
        cli_sha256=finals.sha(cli.read_bytes()),
        mount=data["mount"],
        source_repo=root,
    )
    words = tmp_path / "words.txt"

    def say(text: str, decision: dict) -> subprocess.CompletedProcess:
        words.write_bytes(text.encode())
        return run_script(
            root, home, "top40v8_decide.py", "record", "--quote-file", str(words),
            "--decision", json.dumps(decision),
        )  # fmt: skip

    def activate(*args: str) -> subprocess.CompletedProcess:
        return run_script(root, home, "top40v8_activate.py", *args)

    reason = tmp_path / "reason.txt"
    reason.write_bytes(b"The halted-bar fill fix (official.py), committed as 'an engine fix'.\n")
    amend_args = ("amend", "--reason-file", str(reason), "--current-mount", str(data["mount"]))
    assert activate("keygen").returncode == 0
    assert say("Go: activate.", {"action": "activate"}).returncode == 0
    done = activate("A1", "--generation", str(data["gen"]), "--mount", str(data["mount"]))
    assert done.returncode == 0, done.stderr

    refused = activate(*amend_args)
    assert refused.returncode == 3 and "has not approved an amendment" in refused.stderr
    no_reason = say("Amend it.", {"action": "amend"})
    assert no_reason.returncode == 3 and "non-empty 'reason'" in no_reason.stderr
    assert say("Yes, fix it and amend A1.", APPROVAL).returncode == 0
    nothing = activate(*amend_args)
    assert nothing.returncode == 3 and "nothing to amend" in nothing.stderr

    engine = root / V8 / "official.py"
    engine.write_text(engine.read_text() + "\n# the halted-bar fill fix\n")
    dirty = activate(*amend_args)
    assert dirty.returncode == 3 and "not committed" in dirty.stderr
    finals.commit(root, "an engine fix")
    changed = activate("verify", "A1")
    assert changed.returncode == 4 and f"changed since A1: {V8}/official.py" in changed.stdout
    assert activate("A2").returncode == 3  # A1 does not hold: A2 refuses
    # the user's later hold withdraws the approval (fix round 1, M1): ask again
    assert say("Hold everything.", {"action": "hold"}).returncode == 0
    withdrawn = activate(*amend_args)
    assert withdrawn.returncode == 3 and "latest decision is 'hold'" in withdrawn.stderr
    assert say("Go on: amend A1 for the fill fix.", APPROVAL).returncode == 0
    with rounds._runner_lock(tournament, "a round runner in this test"):  # N5 (fix round 3)
        busy = activate(*amend_args)
    assert busy.returncode == 3 and "stop it first (top40v8_service.sh stop)" in busy.stderr
    done = activate(*amend_args)
    assert done.returncode == 0, done.stderr
    entries = [r for r in journal.read(tournament) if activation_check.is_amendment(r)]
    assert len(entries) == 1 and entries[0].payload["changed"] == [f"{V8}/official.py"]
    assert Path(entries[0].payload["record"]) == private / "activation" / "a1-amendment-01.json"
    held = activate("verify", "A1")  # A1 read with its amendment
    assert held.returncode == 0, held.stdout + held.stderr

    done = activate("A2", "--mount", str(data["mount"]))
    assert done.returncode == 0, done.stderr
    (a2,) = activation.journaled(journal.read(tournament), "A2")
    body = json.loads(Path(a2["record"]).read_text())["record"]
    assert body["bindings"]["a1_chain_head"] == entries[0].payload["record_sha256"]

    engine.write_text(engine.read_text() + "\n# a second fix, after A2\n")
    finals.commit(root, "a second fix")
    assert say("And this one too.", {"action": "amend", "reason": "late"}).returncode == 0
    late = activate(*amend_args)
    assert late.returncode == 3 and "amend before A2, or not at all" in late.stderr
    assert len([r for r in journal.read(tournament) if activation_check.is_amendment(r)]) == 1


def test_the_freeze_cli_binds_the_data_an_amendment_rebound(tmp_path, data, monkeypatch) -> None:
    """C1 on the real path (fix round 1): a data fix amended between A1 and A2 by the CLIs, then
    ``top40v8_freeze.py`` binds the chain's generation and IS mount -- never A1's original ones --
    and names the chain head."""

    root = finals.make_mirror(tmp_path / "repo")
    for relative, text in data["docs"].items():
        (root / relative).write_text(text, encoding="utf-8")
    finals.commit(root)
    private = root / "tournament" / "top40-v8" / "private"
    home = tmp_path / "home"
    tournament = private / "journal.jsonl"
    cli = finals.pinned_cli(home, private / "toolchain.json")
    finals.write_receipts(
        private / "spikes",
        tournament,
        rehearsal=root / "tournament/top40-v8/rehearsal/RECEIPT.json",
        cli_sha256=finals.sha(cli.read_bytes()),
        mount=data["mount"],
        source_repo=root,
    )
    words = tmp_path / "words.txt"

    def say(text: str, decision: dict) -> subprocess.CompletedProcess:
        words.write_bytes(text.encode())
        return run_script(
            root, home, "top40v8_decide.py", "record", "--quote-file", str(words),
            "--decision", json.dumps(decision),
        )  # fmt: skip

    def activate(*args: str) -> subprocess.CompletedProcess:
        return run_script(root, home, "top40v8_activate.py", *args)

    assert activate("keygen").returncode == 0
    assert say("Go: activate.", {"action": "activate"}).returncode == 0
    done = activate("A1", "--generation", str(data["gen"]), "--mount", str(data["mount"]))
    assert done.returncode == 0, done.stderr
    # the data fix: another generation (another seed) and its IS mount, under the same policy
    generation = make_fixture_store(tmp_path / "fixed", weeks=331, start="2020-01-06", seed=1)
    mount = make_fixture_mount(generation, stage_bounds(Stage.IS)[1])
    assert generation.name != data["gen"].name
    for relative, text in docs.render(mount).items():
        (root / relative).write_text(text, encoding="utf-8")
    finals.commit(root, "the data fix")
    assert say("Yes: rebind the data.", {"action": "amend", "reason": "a data fix"}).returncode == 0
    reason = tmp_path / "reason.txt"
    reason.write_text("the rebuilt generation and IS mount")
    data_args = (
        "amend", "--reason-file", str(reason), "--generation", str(generation),
        "--mount", str(mount),
    )  # fmt: skip
    # R-REBUILD-PROVENANCE (fix round 3, N2): a generation the build pipeline did not record
    unrecorded = activate(*data_args)
    assert unrecorded.returncode == 3 and "R-REBUILD-PROVENANCE" in unrecorded.stderr
    assert "has no build manifest" in unrecorded.stderr
    # a build manifest written by hand, naming a commit this repository does not hold
    stamped = provenance.write_build_manifest(generation, commit=BUILD_COMMIT)
    elsewhere = activate(*data_args)
    assert elsewhere.returncode == 3 and "R-REBUILD-PROVENANCE" in elsewhere.stderr
    assert f"the build commit {BUILD_COMMIT[:12]} is not in this repository" in elsewhere.stderr
    stamped.unlink()
    recorded = record_provenance(root, home, generation)
    assert recorded.returncode == 0, recorded.stderr
    built = provenance.read_build_manifest(generation)
    head = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", str(root), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert built["commit"] == head and built["generation_id"] == generation.name
    done = activate(*data_args)
    assert done.returncode == 0, done.stderr
    (entry,) = [r for r in journal.read(tournament) if activation_check.is_amendment(r)]
    assert entry.payload["generation_id"] == generation.name
    # R-A1-CALIBRATED (Task 38): A2 checks the IS mount the chain binds now, never A1's own
    stale = activate("A2", "--mount", str(data["mount"]))
    assert stale.returncode == 3 and f"A1 binds {mount.name[3:15]}" in stale.stderr
    assert activate("A2", "--mount", str(mount)).returncode == 0
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", private / "signing.key")
    world = finals.ranked_round(
        tmp_path / "round",
        {"team-03": finals.NULL_BOOK},
        mount_id=mount.name[3:],
        generation_id=generation.name,
        journal_path=tournament,
        store_root=mount,
    )
    frozen = run_script(
        root, home, "top40v8_freeze.py", "--round", finals.ROUND, "--rounds-dir",
        str(world["rounds"]),
    )  # fmt: skip
    assert frozen.returncode == 0, frozen.stderr
    (payload,) = [r.payload for r in journal.read(tournament) if r.event_type == "field_frozen"]
    assert (payload["generation_id"], payload["mount_id"]) == (generation.name, mount.name[3:])
    assert payload["a1_chain_head"] == entry.payload["record_sha256"]


# --------------------------------------------------------------------------------------------------
# R-AMEND-FORCES-REPLACE (fix round 2): after a kit amendment, no round opens on the old stages


def materialise(root: Path, home: Path, dest: Path) -> Path:
    """The reference kit, materialised by the mirror's own code from its committed bytes."""

    code = (
        "import sys; from pathlib import Path\n"
        "from crypto_trade.tournament.v8 import kit_build\n"
        "kit_build.materialise(Path(sys.argv[1]))\n"
    )
    env = {**os.environ, **finals.THREADS, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": str(root / "src"), "HOME": str(home)}  # fmt: skip
    subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code, str(dest)], env=env, cwd=root, check=True, timeout=600
    )
    return dest


def replace_stages(root: Path, home: Path, *args: str) -> subprocess.CompletedProcess:
    """``top40v8_workspace.py replace`` on the mirror, the live-jail listing stubbed (no
    ``systemctl`` is called)."""

    code = (
        "import crypto_trade.tournament.v8.loadguard  # first, as every organizer CLI\n"
        "import importlib.util, sys\n"
        "from crypto_trade.tournament.v8 import round as rounds\n"
        "rounds.system_live_jails = lambda: ()\n"
        f"spec = importlib.util.spec_from_file_location('ws', {str(root / 'scripts' / 'top40v8_workspace.py')!r})\n"  # noqa: E501
        "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
        "sys.exit(module.main(sys.argv[1:]))\n"
    )
    env = {**os.environ, **finals.THREADS, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": str(root / "src"), "HOME": str(home)}  # fmt: skip
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code, "replace", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=root,
        check=False,
        timeout=1800,
    )


SHIM_LINE = "# t8: the Top-40 V8 team kit. Generated by kit_build; do not edit."
KIT_FIXES = {
    # a fix in the kit's closure: its code moves (fix round 2)
    "closure": ("kit.py", None, "its kit's code is not the chain's kit closure"),
    # a fix only kit_build ships, the bin/t8 shim: only the kit's content moves (fix round 3, N3)
    "shim": ("kit_build.py", SHIM_LINE, "its kit's content is not the chain's"),
}


@pytest.mark.parametrize("fix", sorted(KIT_FIXES))
def test_a_kit_amendment_forces_a_replace_before_a_round_opens(tmp_path, data, fix) -> None:
    root = finals.make_mirror(tmp_path / "repo")
    systemd = Path("tournament") / "top40-v8" / "systemd"
    shutil.copytree(ROOT / systemd, root / systemd)  # the unit template the service renders
    for relative, text in data["docs"].items():
        (root / relative).write_text(text, encoding="utf-8")
    finals.commit(root)
    private = root / "tournament" / "top40-v8" / "private"
    home = tmp_path / "home"
    tournament = private / "journal.jsonl"
    cli = finals.pinned_cli(home, private / "toolchain.json")
    finals.write_receipts(
        private / "spikes",
        tournament,
        rehearsal=root / "tournament/top40-v8/rehearsal/RECEIPT.json",
        cli_sha256=finals.sha(cli.read_bytes()),
        mount=data["mount"],
        source_repo=root,
    )
    words = tmp_path / "words.txt"

    def say(text: str, decision: dict) -> subprocess.CompletedProcess:
        words.write_bytes(text.encode())
        return run_script(
            root, home, "top40v8_decide.py", "record", "--quote-file", str(words),
            "--decision", json.dumps(decision),
        )  # fmt: skip

    def script(name: str, *args: str) -> subprocess.CompletedProcess:
        return run_script(root, home, name, *args)

    mount = str(data["mount"])
    kit_a = materialise(root, home, tmp_path / "kit-a")
    teams = str(len(POLICY.teams))  # a real round runs every team
    done = script(
        "top40v8_workspace.py", "provision", "--teams", teams, "--mount", mount, "--kit", str(kit_a)
    )
    assert done.returncode == 0, done.stderr
    assert script("top40v8_activate.py", "keygen").returncode == 0
    assert say("Go: activate.", {"action": "activate"}).returncode == 0
    done = script("top40v8_activate.py", "A1", "--generation", str(data["gen"]), "--mount", mount)
    assert done.returncode == 0, done.stderr

    # a kit fix after A1: committed, approved, amended
    name, line, why = KIT_FIXES[fix]
    engine = root / V8 / name
    text = engine.read_text()
    if line is None:
        engine.write_text(text + "\n# a kit fix after A1\n")
    else:
        assert text.count(line) == 1
        engine.write_text(text.replace(line, line + " Fixed after A1."))
    finals.commit(root, "a kit fix")
    assert say("Yes, amend A1 for the kit fix.", APPROVAL).returncode == 0
    reason = tmp_path / "reason.txt"
    reason.write_text("the kit fix")
    done = script(
        "top40v8_activate.py", "amend", "--reason-file", str(reason), "--current-mount", mount
    )
    assert done.returncode == 0, done.stderr

    # the round runner and the service refuse the old stages
    opened = script("top40v8_round.py", "open", "--round", "r1", "--kind", "research")
    assert opened.returncode == 3, opened.stdout + opened.stderr
    assert "R-AMEND-FORCES-REPLACE" in opened.stderr
    assert "top40v8_workspace.py replace" in opened.stderr
    assert why in opened.stderr
    if fix == "shim":  # nothing else moved: neither the closure nor a document
        assert "kit closure" not in opened.stderr and ".md is not" not in opened.stderr
    unit = script("top40v8_round.py", "unit", "--round", "r1")
    assert unit.returncode == 3 and "R-AMEND-FORCES-REPLACE" in unit.stderr
    assert not [r for r in journal.read(tournament) if r.event_type == "round_opened"]

    # replaced from the amended commit's kit, the round opens
    kit_b = materialise(root, home, tmp_path / "kit-b")
    done = replace_stages(
        root, home, "--kit", str(kit_b), "--mount", mount, "--reason-file", str(reason)
    )
    assert done.returncode == 0, done.stderr
    opened = script("top40v8_round.py", "open", "--round", "r1", "--kind", "research")
    assert opened.returncode == 0, opened.stderr
    assert script("top40v8_round.py", "unit", "--round", "r1").returncode == 0
