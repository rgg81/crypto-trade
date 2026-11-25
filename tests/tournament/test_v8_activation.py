"""Task 32: activations A1 and A2, and R-ACTIVE-CHECK.

In process, on a scratch tree laid out as the checkout is (``require_committed=False``: it is no
git checkout), so the default file sets apply: the documents rendered from the fixture's IS mount,
one A1 module and one finals module, stand-in spike and rehearsal receipts (the rehearsal journal
naming its receipt, as Task 39 writes it) and a stand-in pinned CLI (hashed, never run).

The real path runs the CLIs as subprocesses on committed mirrors of the sources, whose own
``probes.JOURNAL`` is the tournament journal they default to -- the mirror's, never the
worktree's: every refusal of ``top40v8_activate.py`` with its exit code, and the whole finals chain
from a real A1 and A2 (the freeze, the sealed batch with full integrity, the release) with an A2
file edited afterwards refused by the holdout and freeze CLIs.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    activation,
    activation_check,
    calibration,
    docs,
    freeze_record,
    jail,
    journal,
    probes,
    store,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.activation import ActivationError, activate
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.windows import Stage, stage_bounds

ROOT = Path(__file__).resolve().parents[2]
IS_END = stage_bounds(Stage.IS)[1]
REAL_GATE = activation.calibration_problems  # R-A1-CALIBRATED, before any test stands it in
KEY = finals.KEY
V8 = "src/crypto_trade/tournament/v8"
A_MODULE = f"{V8}/a.py"
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")


@pytest.fixture(scope="module", autouse=True)
def scratch(tmp_path_factory) -> Iterator[Path]:
    """The checkout this module's in-process activations are made in and checked against
    (R-ACTIVATION-BINDS-CONTEXT): a scratch tree -- the world fixture's own root for the world's."""

    with finals.running_checkout(tmp_path_factory.mktemp("scratch-checkout")) as root:
        yield root


@pytest.fixture(autouse=True)
def keys(tmp_path, monkeypatch) -> Path:
    """The organizer's key paths (the tournament's, and the rehearsal's beside it) moved into
    ``tmp_path``: no test reads or writes the tournament's own."""

    path = tmp_path / "keys" / "signing.key"
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", path)
    return path


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> dict:
    gen = make_fixture_store(tmp_path_factory.mktemp("act-gen"), weeks=331, start="2020-01-06")
    mount = make_fixture_mount(gen, IS_END)
    other = make_fixture_mount(gen, "2023-04-03")  # a mount cut elsewhere
    rendered = docs.render(mount)
    return {"gen": gen, "mount": mount, "other": other, "docs": rendered}


@pytest.fixture
def world(tmp_path, data, monkeypatch) -> dict:
    """A scratch checkout A1 can bind: its default A1 set (one module, one script, the documents
    rendered from the mount, uv.lock, pyproject.toml), one finals module for A2, receipts
    journaled under the pinned CLI, a pinned CLI under a private stage root."""

    root = tmp_path / "root"
    monkeypatch.setattr(activation_check, "REPO_ROOT", root)  # the checkout that runs
    # fixture data has no calibration receipt: R-A1-CALIBRATED is stood in here and tested on
    # its own (test_a1_and_a2_refuse_an_uncalibrated_mount, and the real CLI on a mirror)
    monkeypatch.setattr(activation, "calibration_problems", lambda mount, policy: [])
    for relative, text in data["docs"].items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / V8).mkdir(parents=True)
    (root / A_MODULE).write_text("A = 1\n")
    (root / V8 / "sealed.py").write_text("F = 1\n")
    (root / "scripts").mkdir()
    (root / "scripts" / "top40v8_tool.py").write_text("# a tool\n")
    (root / "uv.lock").write_text("# lock\n")
    (root / "pyproject.toml").write_text("[project]\n")
    home = tmp_path / "home"
    monkeypatch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
    # A1 reads every rotated rehearsal beside the rehearsal (rehearsal_archive()): never the real
    # ones (R-TEST-REAL-READS); a test that rotates sets its own
    monkeypatch.setattr(rounds, "REHEARSAL_DIR", tmp_path / "rehearsal")
    toolchain = root / "private" / "toolchain.json"
    cli = finals.pinned_cli(home, toolchain)
    journal_path = tmp_path / "journal.jsonl"
    receipts = finals.write_receipts(
        root / "private" / "spikes",
        journal_path,
        cli_sha256=finals.sha(cli.read_bytes()),
        mount=data["mount"],
    )
    return {
        "root": root,
        "journal": journal_path,
        "receipts": receipts,
        "rehearsal_journal": receipts[-1].parent / "journal.jsonl",
        "toolchain": toolchain,
        "cli": cli,
        "files": activation.default_files("A1", root),
        "a2_files": activation.default_files("A2", root),
        "gen": data["gen"],
        "mount": data["mount"],
        "out": tmp_path / "act" / "a1.json",
        "a2_out": tmp_path / "act" / "a2.json",
    }


def a1(world: dict, **overrides) -> str:
    kwargs = {
        "files": world["files"],
        "receipts": world["receipts"],
        "policy": POLICY,
        "key": KEY,
        "previous": None,
        "root": world["root"],
        "generation": world["gen"],
        "mount": world["mount"],
        "toolchain": world["toolchain"],
        "src": activation.SRC_ROOT,
        "rehearsal_journal": world["rehearsal_journal"],
        "require_committed": False,
    }
    kwargs.update(overrides)
    out = kwargs.pop("out", world["out"])
    return activate("A1", world["journal"], out, **kwargs)


def a2(world: dict, **overrides) -> str:
    kwargs = {
        "files": world["a2_files"],
        "receipts": [],
        "policy": POLICY,
        "key": KEY,
        "previous": world["out"],
        "root": world["root"],
        "src": activation.SRC_ROOT,
        "require_committed": False,
        "mount": world["mount"],
    }
    kwargs.update(overrides)
    out = kwargs.pop("out", world["a2_out"])
    return activate("A2", world["journal"], out, **kwargs)


def events(path: Path, kind: str) -> list[dict]:
    return [dict(r.payload) for r in journal.read(path) if r.event_type == kind]


def unchanged(world: dict, before: bytes, *outs: Path) -> None:
    """A refusal writes nothing: no record, no journal line."""

    assert world["journal"].read_bytes() == before
    for out in outs or (world["out"],):
        assert not out.exists()


# --------------------------------------------------------------------------------------------------
# A1


def test_a1_binds_everything_and_journals_it(world) -> None:
    sha = a1(world)
    data = world["out"].read_bytes()
    assert sha == hashlib.sha256(data).hexdigest()
    record = activation.read_record(world["out"], KEY)
    assert record["kind"] == "A1" and record["policy_sha256"] == policy_sha256()
    assert record["files"][A_MODULE] == hashlib.sha256(b"A = 1\n").hexdigest()
    assert set(record["files"]) == {
        A_MODULE,
        "scripts/top40v8_tool.py",
        "uv.lock",
        "pyproject.toml",
        *docs.render(world["mount"]),
    }
    assert f"{V8}/sealed.py" not in record["files"]  # finals code is A2's
    assert set(record["receipts"]) == {
        *(f"private/spikes/{s}.json" for s in probes.SPIKES),
        "private/rehearsal/RECEIPT.json",
    }
    assert record["cli"]["sha256"] == hashlib.sha256(world["cli"].read_bytes()).hexdigest()
    bindings = record["bindings"]
    assert bindings["generation_id"] == world["gen"].name
    assert bindings["mount_id"] == world["mount"].name.removeprefix("is-")
    assert bindings["evaluator"]["code_sha256"] and bindings["pipeline"]["fingerprint"]
    assert bindings["kit_closure_sha256"] and bindings["file_set"] == "default"
    assert bindings["root"] == str(world["root"]) and bindings["src"] == str(activation.SRC_ROOT)
    rehearsal = bindings["rehearsal"]
    assert rehearsal["head"] == journal.head(world["rehearsal_journal"])
    assert rehearsal["receipt_sha256"] == finals.sha(world["receipts"][-1].read_bytes())
    (payload,) = events(world["journal"], "activated_a1")
    assert payload["record_sha256"] == sha and payload["generation_id"] == world["gen"].name
    assert payload["mount_id"] == bindings["mount_id"] and payload["cli_sha256"]
    assert oct(world["out"].stat().st_mode & 0o777) == "0o444"
    assert activation.verify(world["out"], KEY) == []
    assert set(activation.check_active(world["journal"], KEY, ("A1",))) == {"A1"}


def test_a1_refuses_a_second_activation(world) -> None:
    a1(world)
    before = world["journal"].read_bytes()
    second = world["out"].with_name("again.json")
    with pytest.raises(ActivationError, match="already records activated_a1"):
        a1(world, out=second)
    unchanged(world, before, second)
    # and the journal itself refuses a second activated_a1, whoever writes it (R-ONCE-ONLY-EVENTS)
    with pytest.raises(journal.JournalError, match="activated_a1 happens once"):
        journal.append(world["journal"], "activated_a1", {"forged": True})
    assert len(events(world["journal"], "activated_a1")) == 1


@pytest.mark.parametrize(
    "breakage, match",
    [
        ("missing_spike", "spike S3 has no receipt"),
        ("failed_spike", "spike S5 failed"),
        ("replaced_spike", "not the file its spike_receipt journaled"),
        ("unjournaled_spike", "spike S1's receipt is not the file"),
        ("misfiled_spike", "S4.json is the receipt of spike S3"),
        ("other_cli", r"spike S\d ran under another CLI"),
        ("missing_rehearsal", "rehearsal receipt is missing"),
        ("no_rehearsal", "exactly one rehearsal receipt"),
        ("failed_rehearsal", "did not pass"),
        ("unnamed_rehearsal", "not the passed receipt the latest rehearsal_completed names"),
        ("no_rehearsal_journal", "rehearsal journal does not verify"),
        ("other_cli_rehearsal", "the rehearsal ran under another CLI"),
    ],
)
def test_a1_refuses_missing_failed_or_unbound_receipts(world, breakage, match) -> None:
    receipts = list(world["receipts"])
    spikes = {path.stem: path for path in receipts if path.name != "RECEIPT.json"}
    cli_sha = finals.sha(world["cli"].read_bytes())
    spikes_dir = world["root"] / "private" / "spikes"
    if breakage == "missing_spike":
        receipts.remove(spikes["S3"])
    elif breakage == "failed_spike":  # journaled as it ran: failed, and the very file
        receipts = finals.write_receipts(
            spikes_dir, world["journal"], failed={"S5"}, cli_sha256=cli_sha
        )
    elif breakage == "replaced_spike":
        body = finals.spike_receipt("S2", cli_sha256=cli_sha)
        body["notes"] = ["edited after it was journaled"]
        spikes["S2"].write_text(json.dumps(body))
    elif breakage == "unjournaled_spike":
        body = json.loads(spikes["S1"].read_text())
        spikes["S1"].write_text(json.dumps(body, indent=1))  # same receipt, other bytes
    elif breakage == "misfiled_spike":
        spikes["S4"].write_bytes(spikes["S3"].read_bytes())
    elif breakage == "other_cli":  # the spikes ran, and were journaled, under an earlier build
        receipts = finals.write_receipts(spikes_dir, world["journal"], cli_sha256="cd" * 32)
        receipts[-1].write_text(json.dumps({"passed": True, "cli_sha256": cli_sha}))
        finals.record_rehearsal(receipts[-1])  # the rehearsal itself ran under the pinned CLI
    elif breakage == "missing_rehearsal":
        receipts[-1].unlink()
    elif breakage == "no_rehearsal":
        receipts = [path for path in receipts if path.name != "RECEIPT.json"]
    elif breakage == "failed_rehearsal":
        receipts[-1].write_text(json.dumps({"passed": False}))
    elif breakage == "unnamed_rehearsal":
        finals.record_rehearsal(receipts[-1], named=False)
    elif breakage == "no_rehearsal_journal":
        world["rehearsal_journal"].unlink()
    elif breakage == "other_cli_rehearsal":  # rehearsed, and named, under an earlier build
        receipts[-1].write_text(json.dumps({"passed": True, "cli_sha256": "cd" * 32}))
        finals.record_rehearsal(receipts[-1])
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match=match):
        a1(world, receipts=receipts)
    unchanged(world, before)


def test_a1_refuses_a_stale_generation_or_policy(world, data) -> None:
    before = world["journal"].read_bytes()
    other_policy = dataclasses.replace(
        POLICY, scoring=dataclasses.replace(POLICY.scoring, divergence_sharpe=2.5)
    )
    with pytest.raises(ActivationError, match="stale data"):
        a1(world, policy=other_policy)
    with pytest.raises(ActivationError, match="cut at"):
        a1(world, mount=data["other"])
    with pytest.raises(ActivationError, match="not an IS mount"):
        a1(world, mount=world["gen"])
    with pytest.raises(ActivationError, match="is a mount, not a generation"):
        a1(world, generation=world["mount"])
    unchanged(world, before)


def test_a1_refuses_a_generation_that_does_not_verify(world, tmp_path) -> None:
    copy = tmp_path / "gen" / world["gen"].name
    shutil.copytree(world["gen"], copy)
    target = copy / "hours.npy"
    target.chmod(0o644)
    target.write_bytes(target.read_bytes()[:-8] + b"\0" * 8)
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="does not verify"):
        a1(world, generation=copy)
    unchanged(world, before)


def test_a1_refuses_documents_that_drifted_from_the_final_mount(world) -> None:
    charter = world["root"] / docs.CHARTER_NAME
    charter.write_text(charter.read_text() + "\nan edit nobody rendered\n")
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match=f"drifted.*{docs.CHARTER_NAME}"):
        a1(world)
    unchanged(world, before)


@pytest.mark.parametrize("changed", ["policy", "source", "data", "missing"])
def test_a1_refuses_rehearsal_receipts_for_different_executable_policy_or_is_data(world, changed):
    path = world["receipts"][-1]
    payload = json.loads(path.read_text())
    if changed == "policy":
        payload["policy_sha256"] = "f" * 64
    elif changed == "source":
        payload["source"]["executable"]["sha256"] = "f" * 64
    elif changed == "data":
        payload["source"]["is_data_digest"] = "f" * 64
    else:
        payload.pop("source")
    path.write_text(json.dumps(payload))
    finals.record_rehearsal(path)
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="rehearsal"):
        a1(world)
    assert not world["out"].exists()
    unchanged(world, before)


@pytest.mark.parametrize("changed", ["source", "data"])
def test_an_authentic_past_attempt_with_matching_journal_is_still_stale(
    world, data, monkeypatch, changed
):
    from crypto_trade.tournament.v8 import rehearsal_data

    path = world["receipts"][-1]
    if changed == "source":
        held = rehearsal_data.executable_identity(ROOT)
        held["sha256"] = "old-runtime"
        with monkeypatch.context() as patch:
            patch.setattr(rehearsal_data, "executable_identity", lambda *args: held)
            finals.rehearse(
                path,
                cli_sha256=finals.sha(world["cli"].read_bytes()),
                mount=world["mount"],
                source_repo=ROOT,
            )
        reason = "executable closure changed"
    else:
        finals.rehearse(
            path,
            cli_sha256=finals.sha(world["cli"].read_bytes()),
            mount=data["other"],
            source_repo=ROOT,
        )
        reason = "different IS data"
    payload = json.loads(path.read_text())
    start = [
        r
        for r in journal.read(path.parent / "journal.jsonl")
        if r.event_type == "rehearsal_started"
    ][-1]
    assert payload["source"] == start.payload["source"]
    with pytest.raises(ActivationError, match=reason):
        a1(world)


def test_a1_and_a2_refuse_an_uncalibrated_mount(world, monkeypatch) -> None:
    """R-A1-CALIBRATED (Task 38), the real gate in process: A1 refuses a mount whose data the
    policy's calibration receipt never read (the fixture's), and one where the evaluator in force no
    longer reproduces the receipt; with both holding it activates, and A2 checks the same on the
    mount A1 binds -- each refusal before anything is written."""

    monkeypatch.setattr(activation, "calibration_problems", REAL_GATE)
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="R-A1-CALIBRATED.*calibrate"):
        a1(world)
    unchanged(world, before)
    # a receipt that read this mount's data (written and named as the policy names its own); the
    # evaluator's verdict on it is the stand-in ``drift``
    digest = calibration.data_digest(store.CausalStore.open(world["mount"], verify=False).manifest)
    body = {"schema": calibration.RECEIPT_SCHEMA, "mount": {"data_digest": digest}}
    receipt = world["root"] / "receipt.json"
    receipt.write_bytes(calibration.receipt_bytes(body))
    named = calibration.sha256_bytes(receipt.read_bytes())

    def gate(mount, policy):
        return calibration.a1_problems(mount, policy, receipt_path=receipt, expected_sha256=named)

    monkeypatch.setattr(activation, "calibration_problems", gate)
    drift = ["probe-neutral: the score differs from the receipt's"]
    monkeypatch.setattr(calibration, "reproduce", lambda *a, **k: list(drift))
    with pytest.raises(ActivationError, match="does not reproduce it: probe-neutral"):
        a1(world)
    unchanged(world, before)
    drift.clear()
    a1(world)
    drift.append("ref-long-top20: the 1x summary differs from the receipt's")
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="A2 refused, the calibration.*ref-long-top20"):
        a2(world)
    unchanged(world, before, world["a2_out"])
    drift.clear()
    a2(world)
    assert events(world["journal"], "activated_a2")


def test_a1_refuses_a_cli_that_does_not_hash_as_pinned(world) -> None:
    world["cli"].write_bytes(b"an auto-update\n")
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="pinned CLI"):
        a1(world)
    unchanged(world, before)


def test_a1_refuses_a_missing_bound_file_and_a_short_key(world) -> None:
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="missing"):
        a1(world, files=[*world["files"], world["root"] / "absent.py"])
    with pytest.raises(ActivationError, match="at least 32 bytes"):
        a1(world, key=b"short")
    unchanged(world, before)


def test_a_record_the_journal_refused_is_removed(world, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise journal.JournalError("the disk is full")

    monkeypatch.setattr(journal, "append", broken)
    with pytest.raises(journal.JournalError):
        a1(world)
    assert not world["out"].exists()


def test_a_record_a_killed_activation_left_is_named_removed_and_redone(world, tmp_path) -> None:
    other = dict(world, journal=tmp_path / "other.jsonl", out=world["out"])
    shutil.copyfile(world["journal"], other["journal"])
    a1(other)  # a record written for another journal: at our out, never journaled here
    sha = a1(world)
    (incident,) = [p for p in events(world["journal"], "incident")]
    assert incident["kind"] == "unjournaled_activation_record" and incident["activation"] == "A1"
    assert events(world["journal"], "activated_a1")[0]["record_sha256"] == sha
    stranger = world["a2_out"]
    stranger.parent.mkdir(parents=True, exist_ok=True)
    stranger.write_text("not a record\n")
    with pytest.raises(ActivationError, match="exists"):
        a2(world)
    assert stranger.read_text() == "not a record\n"  # never removed


def test_one_finals_step_at_a_time(world) -> None:
    with activation.finals_lock(world["journal"]):
        with pytest.raises(ActivationError, match="another finals step"):
            a1(world)
    assert not world["out"].exists()


def test_the_tournament_journal_needs_the_green_light_and_the_fixed_receipts(
    world, monkeypatch
) -> None:
    monkeypatch.setattr(probes, "JOURNAL", world["journal"])  # the tournament journal
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="generates the tournament's key: give none"):
        a1(world)  # tournament A1 makes its own key
    with pytest.raises(ActivationError, match="green light"):
        a1(world, key=None)
    journal.append(
        world["journal"],
        journal.USER_DECISION,
        {"quote": "Green light.", "decision": {"action": activation.ACTIVATE_ACTION}},
    )
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="fixed locations"):
        a1(world, key=None)  # the scratch receipts are not the fixed ones
    unchanged(world, before)
    assert not freeze_record.DEFAULT_KEY_PATH.exists()  # refused: no key generated either


# --------------------------------------------------------------------------------------------------
# A2


def test_a2_binds_the_finals_code_after_a1(world) -> None:
    first = a1(world)
    sha = a2(world)
    record = activation.read_record(world["a2_out"], KEY)
    assert record["kind"] == "A2" and set(record["files"]) == {f"{V8}/sealed.py"}
    assert record["bindings"]["a1_sha256"] == first
    assert record["bindings"]["file_set"] == "default"
    (payload,) = events(world["journal"], "activated_a2")
    assert payload["record_sha256"] == sha and payload["a1_sha256"] == first
    assert set(activation.check_active(world["journal"], KEY)) == {"A1", "A2"}


def test_a2_refuses_after_an_a1_file_changes(world) -> None:
    a1(world)
    (world["root"] / A_MODULE).write_text("A = 2  # a fix after A1\n")
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match=f"changed since A1: {A_MODULE}"):
        a2(world)
    unchanged(world, before, world["a2_out"])
    assert activation.verify(world["out"], KEY) == [f"changed since A1: {A_MODULE}"]
    (world["root"] / A_MODULE).write_text("A = 1\n")  # reverted: the bytes A1 bound
    a2(world)


@pytest.mark.parametrize(
    "where", [f"{V8}/sdk/extra.py", "tournament/top40-v8/prompts/extra.md", "scripts/top40v8_x.py"]
)
def test_a2_and_verify_refuse_a_file_added_to_the_default_set(world, where) -> None:
    a1(world)
    added = world["root"] / where
    added.parent.mkdir(parents=True, exist_ok=True)
    added.write_text("# appeared after A1\n")
    with pytest.raises(ActivationError, match=f"added since A1: {where}"):
        a2(world)
    assert activation.verify(world["out"], KEY) == [f"added since A1: {where}"]
    added.unlink()
    a2(world)


def test_a2_and_verify_refuse_a_file_removed_from_the_default_set(world) -> None:
    a1(world)
    (world["root"] / "scripts" / "top40v8_tool.py").unlink()
    problems = activation.verify(world["out"], KEY)
    assert "removed since A1: scripts/top40v8_tool.py" in problems
    with pytest.raises(ActivationError, match="removed since A1: scripts/top40v8_tool.py"):
        a2(world)


@pytest.mark.parametrize("what", ["evaluator", "pipeline", "kit closure"])
def test_a2_and_verify_refuse_a_moved_fingerprint(world, monkeypatch, what) -> None:
    a1(world)
    real = activation_check.code_bindings

    def moved(src):
        found = real(src)
        if what == "evaluator":
            found["evaluator"] = {**found["evaluator"], "code_sha256": "e" * 64}
        elif what == "pipeline":
            found["pipeline"] = {**found["pipeline"], "fingerprint": "f" * 64}
        else:
            found["kit_closure_sha256"] = "a" * 64
        return found

    monkeypatch.setattr(activation_check, "code_bindings", moved)
    assert activation.verify(world["out"], KEY) == [f"the {what} fingerprint moved since A1"]
    with pytest.raises(ActivationError, match=f"the {what} fingerprint moved since A1"):
        a2(world)


def test_a2_refuses_under_another_policy_than_a1s(world) -> None:
    a1(world)
    other = dataclasses.replace(
        POLICY, scoring=dataclasses.replace(POLICY.scoring, divergence_sharpe=2.5)
    )
    with pytest.raises(ActivationError, match="the policy in force is not the one A1 bound"):
        a2(world, policy=other)
    assert not world["a2_out"].exists()


@pytest.mark.parametrize("what", ["receipt", "cli"])
def test_a2_refuses_after_a_receipt_or_the_cli_changes(world, what) -> None:
    a1(world)
    if what == "receipt":
        world["receipts"][-1].write_text(json.dumps({"passed": True, "rerun": 1}))
        match = "changed since A1: private/rehearsal/RECEIPT.json"
    else:
        world["cli"].write_bytes(b"an auto-update\n")
        match = "pinned CLI A1 bound changed"
    with pytest.raises(ActivationError, match=match):
        a2(world)
    assert not world["a2_out"].exists()


def test_a2_refuses_without_a1_twice_after_the_freeze_or_on_an_a1_file(world) -> None:
    with pytest.raises(ActivationError, match="exactly one activated_a1"):
        a2(world)
    a1(world)
    with pytest.raises(ActivationError, match="may not bind a file A1 bound"):
        a2(world, files=[world["root"] / A_MODULE])
    with pytest.raises(ActivationError, match="signature does not verify"):
        a2(world, key=hashlib.sha256(b"another key").digest())
    a2(world)
    with pytest.raises(ActivationError, match="already records activated_a2"):
        a2(world, out=world["a2_out"].with_name("again.json"))


def test_a2_comes_before_the_freeze(world) -> None:
    a1(world)
    journal.append(world["journal"], "field_frozen", {"finalists": ["team-01"]})
    with pytest.raises(ActivationError, match="before the field freeze"):
        a2(world)


def test_a2_refuses_an_a1_record_that_is_not_the_journaled_one(world, tmp_path) -> None:
    a1(world)
    forged = tmp_path / "forged.json"
    record = activation.read_record(world["out"], KEY)
    record["created_at"] = "2026-10-05T00:00:00Z"
    activation.write_record(record, forged, KEY)
    with pytest.raises(ActivationError, match="not the A1 record the journal holds"):
        a2(world, previous=forged)


# --------------------------------------------------------------------------------------------------
# R-ACTIVE-CHECK: what every later step re-checks


def test_check_active_refuses_a_bare_payload_and_an_edited_record(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    journal.append(path, "activated_a1", {"forged": True, "record": str(tmp_path / "none.json")})
    with pytest.raises(ActivationError, match="no readable activation record"):
        activation.check_active(path, KEY, ("A1",))
    other = tmp_path / "real.jsonl"
    journal.initialize(other)
    bound = finals.activate_scratch(
        tmp_path / "w", other, generation_id="a" * 64, mount_id="b" * 64
    )
    assert set(activation.check_active(other, KEY)) == {"A1", "A2"}
    with pytest.raises(ActivationError, match="signature does not verify"):
        activation.check_active(other, hashlib.sha256(b"another key").digest())
    bound["a2"].chmod(0o644)
    record = json.loads(bound["a2"].read_text())
    resigned = dict(record["record"], created_at="2026-10-06T00:00:00Z")
    bound["a2"].unlink()
    activation.write_record(resigned, bound["a2"], KEY)  # signed, but not the journaled file
    with pytest.raises(ActivationError, match="not the A2 record the journal holds"):
        activation.check_active(other, KEY)


def test_check_active_refuses_an_a2_that_does_not_name_the_journaled_a1(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    finals.activate_scratch(
        tmp_path / "w",
        path,
        generation_id="a" * 64,
        mount_id="b" * 64,
        a2_bindings={"a1_sha256": "0" * 64},  # names another A1
    )
    assert set(activation.check_active(path, KEY, ("A1",))) == {"A1"}
    with pytest.raises(ActivationError, match="does not name the A1 the journal holds"):
        activation.check_active(path, KEY)


def test_check_active_refuses_a_given_file_set_on_the_tournament_journal(
    world, tmp_path, keys, monkeypatch
) -> None:
    a1(world, files=world["files"][:-1])  # one default file left out: a given set
    assert activation.read_record(world["out"], KEY)["bindings"]["file_set"] == "given"
    assert set(activation.check_active(world["journal"], KEY, ("A1",))) == {"A1"}
    tournament = tmp_path / "tournament" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", tournament)
    finals.write_key(keys)
    journal.initialize(tournament)
    finals.activate_scratch(
        tmp_path / "t", tournament, generation_id="a" * 64, mount_id="b" * 64,
        a1_bindings={"file_set": "given"},
    )  # fmt: skip
    with pytest.raises(ActivationError, match="must bind the default file set"):
        activation.check_active(tournament, None, ("A1",))


def test_check_active_reads_the_default_key_checked(tmp_path, monkeypatch) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    finals.activate_scratch(tmp_path / "w", path, generation_id="a" * 64, mount_id="b" * 64)
    key = finals.write_key(tmp_path / "private" / "signing.key")
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", key)
    assert set(activation.check_active(path)) == {"A1", "A2"}
    key.chmod(0o644)
    with pytest.raises(ActivationError, match="organizer-private"):
        activation.check_active(path)


# --------------------------------------------------------------------------------------------------
# what is bound by default


def test_the_default_files_split_v8_between_a1_and_a2() -> None:
    first = {p.relative_to(ROOT).as_posix() for p in activation.default_files("A1", ROOT)}
    second = {p.relative_to(ROOT).as_posix() for p in activation.default_files("A2", ROOT)}
    assert not first & second
    for name in (
        "policy.py",
        "official.py",
        "evaluate.py",
        "rank.py",
        "journal.py",
        "sdk/api.py",
        "activation_check.py",
    ):
        assert f"{V8}/{name}" in first
    for name in (
        "activation.py",
        "freeze.py",
        "sealed.py",
        "holdout_table.py",
        "catchup.py",
        "desk/engine.py",
    ):
        assert f"{V8}/{name}" in second
    assert {"scripts/top40v8_activate.py", "scripts/top40v8_catchup.py"} <= second
    assert {"scripts/top40v8_round.py", "scripts/top40v8_evaluate.py", "uv.lock"} <= first
    prompts = {p.name for p in (ROOT / "tournament/top40-v8/prompts").iterdir() if p.is_file()}
    assert prompts and all(f"tournament/top40-v8/prompts/{name}" in first for name in prompts)
    assert docs.CHARTER_NAME in first
    assert all(f"{docs.DOCS_RELATIVE}/{name}" in first for name in docs.TEAM_DOCS)


def test_the_checker_names_the_documents_and_the_rehearsal_journal_as_their_owners_do() -> None:
    assert activation_check.CHARTER_NAME == docs.CHARTER_NAME
    assert tuple(activation_check.TEAM_DOCS) == tuple(docs.TEAM_DOCS)
    assert activation_check.DOCS_RELATIVE.as_posix() == docs.DOCS_RELATIVE.as_posix()
    assert activation.REHEARSAL_JOURNAL == rounds.REHEARSAL_JOURNAL


def test_drift_names_every_changed_missing_or_linked_file(world) -> None:
    a1(world)
    record = activation.read_record(world["out"], KEY)
    (world["root"] / A_MODULE).write_text("changed\n")
    (world["root"] / "uv.lock").unlink()
    (world["root"] / "uv.lock").symlink_to(world["root"] / A_MODULE)
    world["receipts"][0].unlink()
    assert activation.drift(record, world["root"]) == [
        A_MODULE,
        "uv.lock",
        "private/spikes/S0.json",
    ]


def test_the_key_is_organizer_private_and_written_once(tmp_path) -> None:
    path = activation.keygen(tmp_path / "private" / "signing.key")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert len(activation.load_key(path)) == activation.KEY_BYTES
    with pytest.raises(ActivationError, match="never replaced"):
        activation.keygen(path)
    path.chmod(0o644)
    with pytest.raises(ActivationError, match="organizer-private"):
        activation.load_key(path)


# --------------------------------------------------------------------------------------------------
# the real path: the CLIs on committed mirrors, each with its own tournament journal


def run_script(mirror: Path, home: Path, script: str, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        **finals.THREADS,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(mirror / "src"),
        "HOME": str(home),
    }
    return subprocess.run(
        [sys.executable, str(mirror / "scripts" / script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=mirror,
        check=False,
        timeout=1800,
    )


def run_cli(mirror: Path, home: Path, *args: str) -> subprocess.CompletedProcess:
    return run_script(mirror, home, "top40v8_activate.py", *args)


def make_activation_mirror(tmp: Path, data: dict, *, calibration_gate: bool = False) -> dict:
    """A committed mirror whose documents are rendered from the fixture mount, with spike
    receipts run under its pinned stand-in CLI, its rehearsal journal naming its receipt, and a
    private HOME holding that CLI. ``calibration_gate`` keeps R-A1-CALIBRATED's real check, which
    fixture data never passes (``finals.make_mirror``)."""

    root = finals.make_mirror(tmp / "repo", calibration_gate=calibration_gate)
    for relative, text in data["docs"].items():  # DATA.md rendered from the fixture mount
        (root / relative).write_text(text, encoding="utf-8")
    finals.commit(root)
    private = root / "tournament" / "top40-v8" / "private"
    home = tmp / "home"
    tournament = private / "journal.jsonl"  # the mirror's probes.JOURNAL
    cli = finals.pinned_cli(home, private / "toolchain.json")
    receipts = finals.write_receipts(
        private / "spikes",
        tournament,
        rehearsal=root / "tournament/top40-v8/rehearsal/RECEIPT.json",
        cli_sha256=finals.sha(cli.read_bytes()),
        mount=data["mount"],
        source_repo=root,
    )
    return {"root": root, "home": home, "journal": tournament, "receipts": receipts, "cli": cli}


def green_light(mirror: dict) -> subprocess.CompletedProcess:
    """C1, as Task 33 journals it: the user's words verbatim through the decide CLI."""

    return run_script(
        mirror["root"],
        mirror["home"],
        "top40v8_decide.py",
        "record",
        "--quote",
        "Green light: activate.",
        "--decision",
        json.dumps({"action": activation.ACTIVATE_ACTION}),
    )


@pytest.fixture(scope="module")
def mirror(tmp_path_factory, data) -> dict:
    return make_activation_mirror(tmp_path_factory.mktemp("act-mirror"), data)


def test_the_cli_activates_once_and_a2_refuses_a_changed_a1(mirror, data) -> None:
    root, home = mirror["root"], mirror["home"]
    private = mirror["journal"].parent
    a1_args = ("A1", "--generation", str(data["gen"]), "--mount", str(data["mount"]))
    # keygen writes the rehearsal's key; the tournament's is tournament A1's to generate
    assert run_cli(root, home, "keygen").returncode == 0
    assert (private / "rehearsal-signing.key").exists()
    again = run_cli(root, home, "keygen")
    assert again.returncode == 3 and "never replaced" in again.stderr
    refused = run_cli(root, home, "keygen", "--key-file", str(private / "signing.key"))
    assert refused.returncode == 3 and "generated by tournament A1" in refused.stderr
    assert run_cli(root, home, "A1").returncode == 2  # the command line: no generation
    # the key location is fixed on the tournament journal (re-review N4)
    key_file = ("--key-file", str(private / "rehearsal-signing.key"))
    done = run_cli(root, home, *a1_args, *key_file)
    assert done.returncode == 3 and "--key-file is refused" in done.stderr
    before = mirror["journal"].read_bytes()

    # no green light (C1) on the tournament journal
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "green light" in done.stderr
    assert not (private / "signing.key").exists()  # refused: no key generated
    assert green_light(mirror).returncode == 0
    before = mirror["journal"].read_bytes()

    # receipts from given paths, on the tournament journal
    elsewhere = mirror["receipts"][0].parent.parent / "elsewhere"
    shutil.copytree(mirror["receipts"][0].parent, elsewhere)
    done = run_cli(root, home, *a1_args, "--spikes-dir", str(elsewhere))
    assert done.returncode == 3 and "fixed locations" in done.stderr

    # a missing spike receipt: refused, nothing written
    spike = mirror["receipts"][3]
    saved = spike.read_bytes()
    spike.unlink()
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "spike S3 has no receipt" in done.stderr
    assert mirror["journal"].read_bytes() == before
    spike.write_bytes(saved)

    # a spike that ran under another CLI build (journaled as it ran)
    stale = finals.spike_receipt("S6", cli_sha256="cd" * 32)
    receipt = mirror["receipts"][6]
    receipt.write_text(json.dumps(stale, sort_keys=True))
    journal.append(
        mirror["journal"],
        "spike_receipt",
        {"spike": "S6", "passed": True, "receipt_sha256": finals.sha(receipt.read_bytes())},
    )
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "spike S6 ran under another CLI" in done.stderr
    fresh = finals.spike_receipt("S6", cli_sha256=finals.sha(mirror["cli"].read_bytes()))
    receipt.write_text(json.dumps(fresh, sort_keys=True))
    journal.append(
        mirror["journal"],
        "spike_receipt",
        {"spike": "S6", "passed": True, "receipt_sha256": finals.sha(receipt.read_bytes())},
    )

    # a rehearsal receipt the rehearsal journal does not name
    finals.record_rehearsal(mirror["receipts"][-1], named=False)
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "rehearsal_completed names" in done.stderr
    finals.record_rehearsal(mirror["receipts"][-1])

    # documents that drifted from the final mount
    charter = root / docs.CHARTER_NAME
    text = charter.read_text()
    charter.write_text(text + "\nunrendered\n")
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "drifted" in done.stderr
    charter.write_text(text)

    # a policy amended after the data were built: the generation and mount are stale
    policy = root / f"{V8}/policy.py"
    source = policy.read_text()
    assert "    divergence_sharpe: float = 1.0\n" in source
    policy.write_text(
        source.replace("divergence_sharpe: float = 1.0", "divergence_sharpe: float = 1.5")
    )
    finals.commit(root, "an amended policy")
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and (
        "stale data" in done.stderr or "ran under another policy" in done.stderr
    )
    policy.write_text(source)
    finals.commit(root, "the policy the data were built under")

    # an uncommitted bound file
    policy.write_text(source + "\n# uncommitted\n")
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and (
        "not committed" in done.stderr or "ran under another runtime" in done.stderr
    )
    policy.write_text(source)
    assert not events(mirror["journal"], "activated_a1")

    # a rehearsal run under another CLI build, named as it ran
    rehearsal = mirror["receipts"][-1]
    saved = rehearsal.read_bytes()
    rehearsal.write_text(json.dumps({"passed": True, "cli_sha256": "cd" * 32}))
    finals.record_rehearsal(rehearsal)
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "the rehearsal ran under another CLI" in done.stderr
    rehearsal.write_bytes(saved)
    finals.record_rehearsal(rehearsal)

    # the rehearsal re-presented (R-REHEARSAL-PROOF): rotated aside by the CLI, its receipt copied
    # back into the fresh rehearsal and a start and a completion appended by hand
    assert run_cli(root, home, "rotate-rehearsal").returncode == 0
    rehearsal.write_bytes(saved)
    journal.append(rehearsal.with_name("journal.jsonl"), "rehearsal_started", {"teams": ["c"]})
    finals.record_rehearsal(rehearsal)
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3 and "not records of the current rehearsal" in done.stderr
    finals.rehearse(rehearsal, cli_sha256=finals.sha(mirror["cli"].read_bytes()))  # it runs again

    # the user holds after the green light (Task 33 fix round 2, item 7): their words verbatim
    # through the decide CLI, from a file -- the hold withdraws the green light, and A1 refuses,
    # writing nothing, until the user gives it again
    words = home / "hold.txt"
    words.write_bytes("Hold \u2014 not yet.\n".encode())
    held = run_script(
        root,
        home,
        "top40v8_decide.py",
        "record",
        "--quote-file",
        str(words),
        "--decision",
        json.dumps({"action": "hold"}),
    )
    assert held.returncode == 0, held.stderr
    hold = journal.read(mirror["journal"])[-1]
    assert hold.payload == {"quote": "Hold \u2014 not yet.\n", "decision": {"action": "hold"}}
    before = mirror["journal"].read_bytes()
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3
    assert "was withdrawn by a later decision of the user's, 'hold'" in done.stderr
    assert mirror["journal"].read_bytes() == before and not (private / "signing.key").exists()
    assert green_light(mirror).returncode == 0  # given again: the latest word

    done = run_cli(root, home, *a1_args)
    assert done.returncode == 0, done.stderr
    assert [p["kind"] for p in events(mirror["journal"], "activated_a1")] == ["A1"]
    # tournament A1 generated the tournament's key: organizer-private
    assert oct((private / "signing.key").stat().st_mode & 0o777) == "0o600"
    assert run_cli(root, home, "A2", *key_file).returncode == 3  # still fixed, after A1
    again = run_cli(root, home, *a1_args, "--out", str(root / "again.json"))
    assert again.returncode == 3 and "already records activated_a1" in again.stderr
    assert not (root / "again.json").exists()
    assert run_cli(root, home, "verify", "A1").returncode == 0

    # an A1 file changes: verify names it, A2 refuses; reverted, A2 activates
    target = root / f"{V8}/official.py"
    original = target.read_text()
    target.write_text(original + "\n# an engine fix after A1\n")
    changed = run_cli(root, home, "verify", "A1")
    assert changed.returncode == 4 and f"changed since A1: {V8}/official.py" in changed.stdout
    refused = run_cli(root, home, "A2")
    assert refused.returncode == 3 and "official.py" in refused.stderr
    target.write_text(original)

    # a file added to the default set after A1: the kit and the evaluator moved with it
    extra = root / f"{V8}/sdk/extra.py"
    extra.write_text("EXTRA = 1\n")
    changed = run_cli(root, home, "verify", "A1")
    assert changed.returncode == 4 and f"added since A1: {V8}/sdk/extra.py" in changed.stdout
    assert "fingerprint moved since A1" in changed.stdout
    refused = run_cli(root, home, "A2")
    assert refused.returncode == 3 and "added since A1" in refused.stderr
    extra.unlink()
    assert not events(mirror["journal"], "activated_a2")

    done = run_cli(root, home, "A2", "--mount", str(data["mount"]))
    assert done.returncode == 0, done.stderr
    (payload,) = events(mirror["journal"], "activated_a2")
    assert payload["a1_sha256"] == events(mirror["journal"], "activated_a1")[0]["record_sha256"]
    again = run_cli(root, home, "A2", "--out", str(root / "again2.json"))
    assert again.returncode == 3 and "already records activated_a2" in again.stderr


def test_the_cli_refuses_a1_on_an_uncalibrated_mount(tmp_path, data) -> None:
    """R-A1-CALIBRATED on the real path: a committed mirror keeping the real gate, every other
    precondition of A1 met; ``top40v8_activate.py A1`` on the fixture mount -- data the policy's
    calibration receipt never read -- exits 3, journals nothing and generates no key."""

    mirror = make_activation_mirror(tmp_path, data, calibration_gate=True)
    root, home = mirror["root"], mirror["home"]
    assert green_light(mirror).returncode == 0
    before = mirror["journal"].read_bytes()
    a1_args = ("A1", "--generation", str(data["gen"]), "--mount", str(data["mount"]))
    done = run_cli(root, home, *a1_args)
    assert done.returncode == 3, done.stdout + done.stderr
    assert "R-A1-CALIBRATED" in done.stderr and "calibrate" in done.stderr
    assert mirror["journal"].read_bytes() == before
    assert not (mirror["journal"].parent / "signing.key").exists()


@pytest.fixture(scope="module")
def chain(tmp_path_factory, data) -> dict:
    """A second committed mirror taken through the finals from a real A1 and A2, by the CLIs:
    a one-team final round ranked in it (stand-in IS evaluations), the user's go-ahead, the
    freeze, the sealed batch with the official evaluator and full integrity, the release."""

    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    tmp = tmp_path_factory.mktemp("chain")
    mirror = make_activation_mirror(tmp, data)
    root, home = mirror["root"], mirror["home"]
    steps = {"keygen": run_cli(root, home, "keygen"), "green": green_light(mirror)}
    a1_args = ("A1", "--generation", str(data["gen"]), "--mount", str(data["mount"]))
    steps["A1"] = run_cli(root, home, *a1_args)
    steps["A2"] = run_cli(root, home, "A2", "--mount", str(data["mount"]))
    world = finals.ranked_round(
        tmp / "round",
        {"team-03": finals.NULL_BOOK},
        mount_id=data["mount"].name[3:],
        generation_id=data["gen"].name,
        journal_path=mirror["journal"],
        store_root=data["mount"],
    )
    freeze_args = ("--round", finals.ROUND, "--rounds-dir", str(world["rounds"]))
    steps["freeze_salt_dir"] = run_script(
        root, home, "top40v8_freeze.py", *freeze_args, "--salt-dir", str(tmp / "salts")
    )
    steps["freeze"] = run_script(root, home, "top40v8_freeze.py", *freeze_args)
    steps["run"] = run_script(
        root, home, "top40v8_holdout.py", "run", "--store-root", str(data["gen"])
    )
    steps["release"] = run_script(root, home, "top40v8_holdout.py", "release")
    return {**mirror, "steps": steps, "freeze_args": freeze_args}


@needs_bwrap
def test_the_finals_chain_runs_from_a_real_a1_and_a2(chain) -> None:
    steps = chain["steps"]
    for name in ("keygen", "green", "A1", "A2", "freeze", "run", "release"):
        assert steps[name].returncode == 0, (name, steps[name].stderr)
    # the tournament journal keeps its freeze salt in the fixed private store
    assert steps["freeze_salt_dir"].returncode == 3
    assert "fixed private store" in steps["freeze_salt_dir"].stderr
    kinds = [r.event_type for r in journal.read(chain["journal"])]
    for milestone in ("activated_a1", "activated_a2", "field_frozen", "sealed_observed"):
        assert kinds.count(milestone) == 1
    assert kinds.count("release_published") == 1
    private = chain["root"] / "tournament/top40-v8/private"
    assert (private / "holdout" / "release.json").exists()
    card = next((private / "holdout" / "private" / "team-03").glob("attempt-*/scorecard.json"))
    assert json.loads(card.read_text())["integrity_mode"] == "full"


@needs_bwrap
def test_an_a2_file_edited_after_a2_stops_the_holdout_and_the_freeze(chain, data) -> None:
    root, home = chain["root"], chain["home"]
    target = root / f"{V8}/sealed.py"
    original = target.read_text()
    target.write_text(original + "\n# picks the top three otherwise, after A2\n")
    try:
        run = run_script(root, home, "top40v8_holdout.py", "run", "--store-root", str(data["gen"]))
        assert run.returncode == 3 and f"changed since A2: {V8}/sealed.py" in run.stderr
        frozen = run_script(root, home, "top40v8_freeze.py", *chain["freeze_args"])
        assert frozen.returncode == 3 and f"changed since A2: {V8}/sealed.py" in frozen.stderr
        verify = run_cli(root, home, "verify", "A2")
        assert verify.returncode == 4 and f"{V8}/sealed.py" in verify.stdout
    finally:
        target.write_text(original)


# --------------------------------------------------------------------------------------------------
# fix round 2: the context a record binds (R-ACTIVATION-BINDS-CONTEXT), the rehearsal's own
# activation and its key (R-REHEARSAL-ACTIVATION), the fixed key location (re-review N4), the round
# CLI's gate (N3), and evaluation and ranking checking A1's code themselves (N5)

OTHER_KEY = hashlib.sha256(b"another organizer key").digest()


def scratch_a1(tmp: Path, path: Path, **kwargs) -> dict[str, Path]:
    """A real A1 and A2 for the journal at ``path`` (begun here when missing), over the scratch
    checkout running."""

    if not path.exists():
        journal.initialize(path)
    return finals.activate_scratch(tmp, path, generation_id="a" * 64, mount_id="b" * 64, **kwargs)


def put_key(path: Path, key: bytes) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(key)
    path.chmod(0o600)
    return path


def test_a_record_made_for_another_journal_activates_nothing_here(tmp_path) -> None:
    """Probe N1(a): a valid record named from another journal -- or from a journal begun again at
    the same path -- is refused: it binds the journal it was made for (its name and genesis)."""

    made_for = tmp_path / "x" / "journal.jsonl"
    scratch_a1(tmp_path / "x", made_for)
    assert set(activation.check_active(made_for, KEY)) == {"A1", "A2"}
    payload = events(made_for, "activated_a1")[0]
    replay = tmp_path / "y" / "journal.jsonl"
    journal.initialize(replay)
    journal.append(replay, journal.USER_DECISION, finals.GREEN_LIGHT)
    journal.append(replay, "activated_a1", payload)
    with pytest.raises(ActivationError, match="A1 was made for another journal"):
        activation.check_active(replay, KEY, ("A1",))
    made_for.unlink()  # the same path, begun again: another genesis record
    journal.initialize(made_for)
    journal.append(
        made_for,
        journal.USER_DECISION,
        {"quote": "Again.", "decision": {"action": activation.ACTIVATE_ACTION}},
    )
    journal.append(made_for, "activated_a1", payload)
    with pytest.raises(ActivationError, match="made for another journal .*genesis"):
        activation.check_active(made_for, KEY, ("A1",))


def test_a_rehearsal_a1_named_from_the_tournament_journal_opens_no_real_round(
    tmp_path, keys, monkeypatch
) -> None:
    """Probe N1(a) as the reviewer ran it: the rehearsal's real A1 (made for its own journal,
    signed with its own key) journaled in the tournament journal."""

    rehearsal = tmp_path / "rehearsal" / "journal.jsonl"
    tournament = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", rehearsal)
    monkeypatch.setattr(probes, "JOURNAL", tournament)
    put_key(keys.with_name(activation_check.REHEARSAL_KEY_NAME), OTHER_KEY)
    journal.initialize(rehearsal)
    journal.append(rehearsal, "rehearsal_started", {"teams": ["canary-01"]})
    scratch_a1(tmp_path / "r", rehearsal, key=OTHER_KEY)
    assert set(activation.check_active(rehearsal)) == {"A1", "A2"}  # its own key, its own journal
    finals.write_key(keys)  # the tournament's key
    journal.initialize(tournament)
    journal.append(tournament, journal.USER_DECISION, finals.GREEN_LIGHT)
    journal.append(tournament, "activated_a1", events(rehearsal, "activated_a1")[0])
    with pytest.raises(ActivationError):
        activation.check_active(tournament, None, ("A1",))
    with pytest.raises(rounds.RoundRefused, match="activation A1 does not hold"):
        rounds.activation_mode(tournament, POLICY.teams)


def test_a_record_made_over_another_checkout_activates_nothing_here(tmp_path, monkeypatch):
    """Probe N1(b): records made over a pristine copy, journaled in this journal, are refused by
    the checkout that runs -- whatever its files hold -- and so is another ``src``."""

    pristine = finals.scratch_checkout(tmp_path / "pristine")
    running = finals.scratch_checkout(tmp_path / "running")
    path = tmp_path / "journal.jsonl"
    monkeypatch.setattr(activation_check, "REPO_ROOT", pristine)
    scratch_a1(tmp_path / "w", path)
    assert set(activation.check_active(path, KEY)) == {"A1", "A2"}
    monkeypatch.setattr(activation_check, "REPO_ROOT", running)
    (running / f"{V8}/sealed.py").write_text("# picks the finalists otherwise\n")
    with pytest.raises(ActivationError, match="A1 was made in another checkout"):
        activation.check_active(path, KEY)
    monkeypatch.setattr(activation_check, "REPO_ROOT", pristine)
    monkeypatch.setattr(activation_check, "SRC_ROOT", running / "src")
    with pytest.raises(ActivationError, match="made in another checkout"):
        activation.check_active(path, KEY, ("A1",))


def test_an_activation_is_made_in_the_checkout_that_runs_for_a_journal_begun(
    world, tmp_path
) -> None:
    before = world["journal"].read_bytes()
    elsewhere = finals.scratch_checkout(tmp_path / "elsewhere")
    with pytest.raises(ActivationError, match="made in the checkout that runs"):
        a1(world, root=elsewhere)
    with pytest.raises(ActivationError, match="made in the checkout that runs"):
        a1(world, src=elsewhere / "src")
    unchanged(world, before)
    empty = tmp_path / "empty.jsonl"
    journal.initialize(empty)
    with pytest.raises(ActivationError, match="the journal is empty"):
        a1(dict(world, journal=empty))
    sha = a1(world)
    bound = activation.read_record(world["out"], KEY)["bindings"]["journal"]
    assert bound == {
        "kind": "other",
        "path": os.path.realpath(world["journal"]),
        "genesis_sha256": journal.read(world["journal"])[0].record_sha256,
    }
    assert events(world["journal"], "activated_a1")[0]["record_sha256"] == sha


def test_the_tournament_a1_holds_only_after_the_green_light_and_with_its_rehearsal(
    tmp_path, keys, monkeypatch
) -> None:
    tournament = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", tournament)
    finals.write_key(keys)
    journal.initialize(tournament)
    journal.append(
        tournament, journal.USER_DECISION, {"quote": "Not yet.", "decision": {"action": "wait"}}
    )
    scratch_a1(tmp_path / "w", tournament, green_light=False)
    with pytest.raises(ActivationError, match="the key is the one at .*, never another"):
        activation.check_active(tournament, OTHER_KEY, ("A1",))  # the fixed key, never a given one
    with pytest.raises(ActivationError, match="no green light before it"):
        activation.check_active(tournament, None, ("A1",))
    journal.append(tournament, journal.USER_DECISION, finals.GREEN_LIGHT)  # after A1: too late
    with pytest.raises(ActivationError, match="no green light before it"):
        activation.check_active(tournament, None, ("A1",))
    with pytest.raises(rounds.RoundRefused, match="no green light before it"):
        rounds.activation_mode(tournament, POLICY.teams)
    other = tmp_path / "other" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", other)
    scratch_a1(tmp_path / "v", other, a1_bindings={"rehearsal": None})
    with pytest.raises(ActivationError, match="binds no dress rehearsal"):
        activation.check_active(other, None, ("A1",))


def test_a_green_light_the_user_withdrew_before_a1_is_none(tmp_path, keys, monkeypatch) -> None:
    """Task 33 fix round 2 (item 7): the green light must be the user's latest word when A1 is
    journaled -- a later hold (or cancel, or any other action) withdraws it, a decision that takes
    no action does not, and only a new green light restores it."""

    tournament = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", tournament)
    finals.write_key(keys)
    journal.initialize(tournament)
    light = journal.append(tournament, journal.USER_DECISION, finals.GREEN_LIGHT)
    journal.append(
        tournament, journal.USER_DECISION, {"quote": "Hold.", "decision": {"action": "hold"}}
    )
    journal.append(tournament, journal.USER_DECISION, {"quote": "Noted.", "decision": {}})
    scratch_a1(tmp_path / "w", tournament, green_light=False)
    withdrawn = (
        f"no green light before it: the green light at journal record {light.sequence} was "
        "withdrawn by a later decision of the user's, 'hold'"
    )
    with pytest.raises(ActivationError, match=withdrawn):
        activation.check_active(tournament, None, ("A1",))
    with pytest.raises(rounds.RoundRefused, match=withdrawn):
        rounds.activation_mode(tournament, POLICY.teams)

    again = tmp_path / "again" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", again)
    journal.initialize(again)
    journal.append(again, journal.USER_DECISION, finals.GREEN_LIGHT)
    journal.append(again, journal.USER_DECISION, {"quote": "Hold.", "decision": {"action": "hold"}})
    journal.append(again, journal.USER_DECISION, {**finals.GREEN_LIGHT, "quote": "Go again."})
    journal.append(again, journal.USER_DECISION, {"quote": "Noted.", "decision": {}})
    scratch_a1(tmp_path / "v", again, green_light=False)
    assert "A1" in activation.check_active(again, None, ("A1",))
    # a hold after A1 is the rounds' business: A1's green light is judged before A1
    journal.append(again, journal.USER_DECISION, {"quote": "Hold.", "decision": {"action": "hold"}})
    assert "A1" in activation.check_active(again, None, ("A1",))


def test_check_active_refuses_a_payload_that_misdescribes_its_record(tmp_path) -> None:
    def forge(kind: str, payload: dict) -> None:
        if kind == "A1":
            payload["pipeline_fingerprint"] = "f" * 64  # what evaluation and ranking read (N5)

    path = tmp_path / "journal.jsonl"
    scratch_a1(tmp_path / "w", path, payloads=forge)
    with pytest.raises(ActivationError, match="activated_a1 does not describe"):
        activation.check_active(path, KEY, ("A1",))


def test_the_rehearsal_activates_itself_with_its_own_key(world, keys, monkeypatch) -> None:
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", world["journal"])  # the rehearsal's journal
    put_key(keys.with_name(activation_check.REHEARSAL_KEY_NAME), KEY)
    spikes = world["receipts"][:-1]
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="binds the spike receipts only"):
        a1(world, key=None)  # the rehearsal's own A1 binds no rehearsal receipt: it is one
    with pytest.raises(ActivationError, match="never another"):
        a1(world, receipts=spikes, key=OTHER_KEY)
    unchanged(world, before)
    a1(world, receipts=spikes, key=None)
    record = activation.read_record(world["out"], KEY)
    assert record["bindings"]["rehearsal"] is None
    assert record["bindings"]["journal"]["kind"] == "rehearsal"
    assert set(activation.check_active(world["journal"], None, ("A1",))) == {"A1"}
    # the tournament's key never signs for the rehearsal: the same bytes in its file are refused
    finals.write_key(keys)
    with pytest.raises(ActivationError, match="never share a key"):
        activation.check_active(world["journal"], None, ("A1",))
    with pytest.raises(ActivationError, match="--key-file is refused"):
        activation.resolve_key(world["journal"], key_file=keys)


def test_tournament_a1_generates_a_fresh_key_never_one_that_signed_for_the_rehearsal(
    world, keys, monkeypatch
) -> None:
    monkeypatch.setattr(probes, "JOURNAL", world["journal"])
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", world["rehearsal_journal"])
    monkeypatch.setattr(activation, "default_receipts", lambda *a, **k: list(world["receipts"]))
    journal.append(world["journal"], journal.USER_DECISION, finals.GREEN_LIGHT)
    # a key that signed a record the rehearsal journal names
    signed = world["rehearsal_journal"].with_name("a1.json")
    activation.write_record({"schema": activation.SCHEMA, "kind": "A1"}, signed, OTHER_KEY)
    journal.append(world["rehearsal_journal"], "activated_a1", {"record": str(signed)})
    finals.record_rehearsal(world["receipts"][-1])  # the latest completion names the receipt
    put_key(keys, OTHER_KEY)
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="signed the rehearsal's record .*a1.json"):
        a1(world, key=None)
    unchanged(world, before)
    keys.unlink()
    a1(world, key=None)  # generated afresh, at A1
    fresh = activation.load_key(keys)
    assert fresh != OTHER_KEY and activation.read_record(world["out"], fresh)["kind"] == "A1"
    assert set(activation.check_active(world["journal"], None, ("A1",))) == {"A1"}
    # the rehearsal's key file holding the tournament's bytes: refused on the tournament journal
    put_key(keys.with_name(activation_check.REHEARSAL_KEY_NAME), fresh)
    with pytest.raises(ActivationError, match="never share a key"):
        activation.check_active(world["journal"], None, ("A1",))


@pytest.fixture(scope="module")
def bare_mirror(tmp_path_factory) -> dict:
    """A mirror (no git) with its tournament key in its fixed place: the CLIs' key refusals and
    the round CLI's gate run on it."""

    root = finals.make_mirror(tmp_path_factory.mktemp("bare-mirror") / "repo")
    private = root / "tournament" / "top40-v8" / "private"
    finals.write_key(private / "signing.key")
    return {
        "root": root,
        "home": tmp_path_factory.mktemp("bare-home"),
        "journal": private / "journal.jsonl",
        "rehearsal": root / "tournament" / "top40-v8" / "rehearsal" / "journal.jsonl",
    }


@pytest.mark.parametrize(
    "script, args",
    [
        ("top40v8_activate.py", ("A2",)),
        ("top40v8_freeze.py", ("--round", "r-final")),
        ("top40v8_holdout.py", ("run", "--store-root", "nowhere")),
        ("top40v8_holdout.py", ("release",)),
        (
            "top40v8_catchup.py",
            ("--store-root", "nowhere", "--launch", "2026-06-08", "--selection", "desk-1=team-01"),
        ),
    ],
)
def test_the_finals_clis_refuse_a_key_file_on_the_tournament_and_rehearsal_journals(
    bare_mirror, script, args
) -> None:
    other = put_key(bare_mirror["root"] / "elsewhere.key", KEY)
    for path in (bare_mirror["journal"], bare_mirror["rehearsal"]):
        done = run_script(
            bare_mirror["root"], bare_mirror["home"], script, *args,
            "--journal", str(path), "--key-file", str(other),
        )  # fmt: skip
        assert done.returncode == 3 and "--key-file is refused" in done.stderr, done.stderr
    assert not bare_mirror["journal"].exists() and not bare_mirror["rehearsal"].exists()


def fake_stages(home: Path, teams: list[str]) -> Path:
    """Provisioned-looking stages for ``teams`` under ``home``'s stage root and their 0600 map:
    what ``workspace.load_stages`` reads before the gate (nothing runs past it)."""

    from crypto_trade.tournament.v8 import workspace

    mapping = {}
    for team in teams:
        token = os.urandom(workspace.TOKEN_BYTES).hex()
        stage = home / ".top40v8-stage" / token
        stage.mkdir(parents=True)
        (stage / workspace.STAGE_MANIFEST).write_text(
            json.dumps(
                {
                    "schema": workspace.STAGE_SCHEMA,
                    "token": token,
                    "kit": {"sha256": "c" * 64},
                    "mount": {"id": "b" * 64},
                }
            )
        )
        mapping[token] = team
    path = home / "stage-map.json"
    path.write_text(json.dumps(mapping))
    path.chmod(0o600)
    return path


def test_the_round_cli_never_opens_a_real_round_on_a_bare_or_replayed_a1(
    bare_mirror, tmp_path, keys, monkeypatch
) -> None:
    """Re-review N3: ``top40v8_round.py run`` on a mirror's tournament journal refuses (exit 3)
    a bare ``activated_a1`` and a real A1 made for another journal -- before anything runs."""

    root, tournament = bare_mirror["root"], bare_mirror["journal"]
    home = tmp_path / "home"
    stage_map = fake_stages(home, list(POLICY.teams[:2]))

    def run_round() -> subprocess.CompletedProcess:
        return run_script(
            root, home, "top40v8_round.py", "run", "--round", "r-1", "--kind", "research",
            "--journal", str(tournament), "--stage-map", str(stage_map),
        )  # fmt: skip

    def begin() -> None:
        tournament.unlink(missing_ok=True)
        journal.initialize(tournament)
        journal.append(tournament, journal.USER_DECISION, finals.GREEN_LIGHT)

    begin()
    journal.append(tournament, "activated_a1", {"forged": True})  # no record behind it
    done = run_round()
    assert done.returncode == 3 and "activation A1 does not hold" in done.stderr, done.stderr
    with finals.running_checkout(root, mirror=True):  # records made over the mirror, in process
        made_for = tmp_path / "x" / "journal.jsonl"
        scratch_a1(tmp_path / "x", made_for)
        begin()
        journal.append(tournament, "activated_a1", events(made_for, "activated_a1")[0])
        done = run_round()
        assert done.returncode == 3 and "A1 was made for another journal" in done.stderr
        # the control, in process: records made for this very journal pass the gate
        begin()
        monkeypatch.setattr(probes, "JOURNAL", tournament)
        finals.write_key(keys)
        scratch_a1(tmp_path / "t", tournament)
        assert rounds.activation_mode(tournament, POLICY.teams) == rounds.ACTIVATED
    tournament.unlink()


def test_evaluation_and_ranking_refuse_code_that_is_not_a1s_by_themselves(
    tmp_path, monkeypatch
) -> None:
    """Re-review N5: after A1, ``evaluate_round``, ``ranking_payload`` and ``record_ranking``
    compare the evaluator and the decision pipeline with the journaled A1 themselves
    (``evaluate.a1_code_problems``) -- with the activation checker gone, they still refuse."""

    from crypto_trade.tournament.v8 import evaluate, rank

    path = tmp_path / "journal.jsonl"
    scratch_a1(tmp_path / "w", path)
    records = journal.read(path)
    assert evaluate.a1_code_problems(records) == []
    monkeypatch.setattr(activation_check, "check_active", lambda *a, **k: {})  # the checker gone

    def evaluate_it():
        return evaluate.evaluate_round(
            "r-1", submissions={}, store_root=tmp_path, out_root=tmp_path / "out", journal=path,
            evaluator=finals.FakeIS(),
        )  # fmt: skip

    real_environment = evaluate.environment
    monkeypatch.setattr(
        evaluate, "environment", lambda src=None: {**real_environment(), "code_sha256": "e" * 64}
    )
    assert evaluate.a1_code_problems(records) == [
        "the evaluator is not the one A1 bound (code_sha256 moved)"
    ]
    with pytest.raises(evaluate.EvaluationRefused, match="A1 does not hold: the evaluator"):
        evaluate_it()
    with pytest.raises(rank.RankError, match="A1 does not hold: the evaluator"):
        rank.ranking_payload("r-1", [], [], final=True, journal=path)
    with pytest.raises(rank.RankError, match="A1 does not hold: the evaluator"):
        rank.record_ranking(path, {"round_id": "r-1"})
    monkeypatch.setattr(evaluate, "environment", real_environment)
    real_pipeline = rank.pipeline
    monkeypatch.setattr(rank, "pipeline", lambda src=None: {**real_pipeline(), "fingerprint": "f"})
    with pytest.raises(evaluate.EvaluationRefused, match="decision pipeline is not the one A1"):
        evaluate_it()
    with pytest.raises(rank.RankError, match="decision pipeline is not the one A1 bound"):
        rank.record_ranking(path, {"round_id": "r-1"})
    assert not events(path, rank.IS_RANKED)
    bare = tmp_path / "bare.jsonl"  # before A1 there is nothing to compare with
    journal.initialize(bare)
    assert evaluate.a1_code_problems(journal.read(bare)) == []


def test_the_rank_cli_refuses_a_pipeline_that_is_not_a1s(data, tmp_path, monkeypatch) -> None:
    """N5's real path: a round evaluated before the drift was checked, under an A1 whose journal
    says it bound another decision pipeline -- ``top40v8_evaluate.py rank``, which runs no
    activation check, refuses by itself (exit 3) and journals nothing."""

    from crypto_trade.tournament.v8 import evaluate

    def forge(kind: str, payload: dict) -> None:
        if kind == "A1":
            payload["pipeline_fingerprint"] = "f" * 64

    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    finals.activate_scratch(  # A1 on the mount the round is evaluated on
        tmp_path / "a",
        path,
        generation_id=data["gen"].name,
        mount_id=data["mount"].name[3:],
        payloads=forge,
    )
    with monkeypatch.context() as patch:  # evaluated and ranked before anything compared it
        patch.setattr(evaluate, "a1_code_problems", lambda *a, **k: [])
        finals.ranked_round(
            tmp_path / "w",
            {"team-01": finals.CHEAP},
            mount_id=data["mount"].name[3:],
            generation_id=data["gen"].name,
            journal_path=path,
            store_root=data["mount"],
        )
    before = path.read_bytes()
    done = run_script(
        ROOT, tmp_path / "home", "top40v8_evaluate.py", "rank", "--round", finals.ROUND,
        "--final", "--store-root", str(data["mount"]), "--journal", str(path),
    )  # fmt: skip
    assert done.returncode == 3, done.stdout + done.stderr
    assert "A1 does not hold: the decision pipeline is not the one A1 bound" in done.stderr
    assert path.read_bytes() == before


# --------------------------------------------------------------------------------------------------
# R-REHEARSAL-ROTATION: a rehearsal runs again after its directory moves aside, intact


def at(hour: int) -> dt.datetime:
    return dt.datetime(2026, 10, 5, hour, 0, tzinfo=dt.UTC)


def test_a_rehearsal_rotates_aside_intact_and_begins_afresh(tmp_path, keys, monkeypatch):
    home = tmp_path / "top40-v8"
    rehearsal = home / "rehearsal"
    fresh = rehearsal / "journal.jsonl"
    tournament = home / "private" / "journal.jsonl"
    monkeypatch.setattr(rounds, "REHEARSAL_DIR", rehearsal)
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", fresh)
    monkeypatch.setattr(probes, "JOURNAL", tournament)
    rehearsal_key = put_key(keys.with_name(activation_check.REHEARSAL_KEY_NAME), KEY)
    assert activation.default_record("A1", fresh) == rehearsal / "activation" / "a1.json"
    assert activation.default_record("A2", tournament) == activation.DIRECTORY / "a2.json"
    journal.initialize(fresh)
    journal.append(fresh, "rehearsal_started", {"teams": ["canary-01"]})
    (rehearsal / "RECEIPT.json").write_text(json.dumps({"passed": True}))
    (rehearsal / "rounds" / "r-1").mkdir(parents=True)
    (rehearsal / "rounds" / "r-1" / "evidence.txt").write_text("what the rehearsal saw\n")

    def files(root: Path) -> dict[str, bytes]:
        found = (p for p in root.rglob("*") if p.is_file() and not p.name.endswith(".lock"))
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in found}

    before = files(rehearsal)
    first = activation.rotate_rehearsal(now=at(12))
    assert first == home / activation.REHEARSAL_ARCHIVE_NAME / "20261005T120000Z"
    assert files(first) == before  # the whole directory, intact
    assert [p.name for p in rehearsal.iterdir()] == ["journal.jsonl"]
    assert journal.read(fresh) == []  # a fresh rehearsal journal at the fixed path
    assert rehearsal_key.read_bytes() == KEY  # the rehearsal's key stays
    journal.append(fresh, "rehearsal_started", {"teams": ["canary-02"]})
    second = activation.rotate_rehearsal(now=at(13))
    assert files(first) == before and journal.read(second / "journal.jsonl")
    with pytest.raises(ActivationError, match="exists: an archive is never overwritten"):
        activation.rotate_rehearsal(now=at(13))
    with rounds._runner_lock(fresh, "a test"):
        with pytest.raises(ActivationError, match="a round runner holds"):
            activation.rotate_rehearsal(now=at(14))
    journal.initialize(tournament)
    journal.append(tournament, "activated_a1", {"forged": True})
    with pytest.raises(ActivationError, match="the tournament's A1 exists"):
        activation.rotate_rehearsal(now=at(15))
    assert fresh.exists() and not (first.parent / "20261005T150000Z").exists()


def test_tournament_a1_refuses_a_key_that_signed_an_archived_rehearsal(world, keys, monkeypatch):
    rehearsal = world["rehearsal_journal"].parent
    monkeypatch.setattr(probes, "JOURNAL", world["journal"])
    monkeypatch.setattr(rounds, "REHEARSAL_DIR", rehearsal)
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", world["rehearsal_journal"])
    monkeypatch.setattr(activation, "default_receipts", lambda *a, **k: list(world["receipts"]))
    journal.append(world["journal"], journal.USER_DECISION, finals.GREEN_LIGHT)
    signed = activation.default_record("A1", world["rehearsal_journal"])  # beside its journal
    activation.write_record({"schema": activation.SCHEMA, "kind": "A1"}, signed, OTHER_KEY)
    journal.append(world["rehearsal_journal"], "activated_a1", {"record": str(signed)})
    receipt = world["receipts"][-1].read_bytes()
    archive = activation.rotate_rehearsal(now=at(12))
    assert (archive / "activation" / "a1.json").exists() and not signed.exists()
    # the archived receipt re-presented in the fresh journal, its completion appended by hand:
    # its events are records of the archived journal, never of this one (R-REHEARSAL-PROOF)
    world["receipts"][-1].write_bytes(receipt)
    journal.append(world["rehearsal_journal"], "rehearsal_started", {"teams": ["canary-01"]})
    finals.record_rehearsal(world["receipts"][-1])
    with pytest.raises(ActivationError, match="not records of the current rehearsal"):
        a1(world, key=None)
    finals.rehearse(world["receipts"][-1], cli_sha256=finals.sha(world["cli"].read_bytes()))
    put_key(keys, OTHER_KEY)
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match="signed the rehearsal's record .*rehearsal-archive"):
        a1(world, key=None)
    unchanged(world, before)
    keys.unlink()
    a1(world, key=None)  # a fresh key: the current rehearsal journal's head is bound
    bound = activation.read_record(world["out"], activation.load_key(keys))["bindings"]
    assert bound["rehearsal"]["head"] == journal.head(world["rehearsal_journal"])


def test_the_cli_rotates_the_rehearsal_and_never_after_tournament_a1(bare_mirror) -> None:
    root, home = bare_mirror["root"], bare_mirror["home"]
    rehearsal_journal = bare_mirror["rehearsal"]
    journal.initialize(rehearsal_journal)
    journal.append(rehearsal_journal, "rehearsal_started", {"teams": ["canary-01"]})
    try:
        done = run_cli(root, home, "rotate-rehearsal")
        assert done.returncode == 0, done.stderr
        (archive,) = (root / "tournament" / "top40-v8" / "rehearsal-archive").iterdir()
        assert journal.read(archive / "journal.jsonl")[0].event_type == "rehearsal_started"
        assert journal.read(rehearsal_journal) == []
        journal.initialize(bare_mirror["journal"])
        journal.append(bare_mirror["journal"], "activated_a1", {"forged": True})
        refused = run_cli(root, home, "rotate-rehearsal")
        assert refused.returncode == 3 and "the tournament's A1 exists" in refused.stderr
        assert rehearsal_journal.exists() and len(list(archive.parent.iterdir())) == 1
    finally:  # leave the mirror's journals as the other tests expect them: absent
        bare_mirror["journal"].unlink(missing_ok=True)
        shutil.rmtree(rehearsal_journal.parent)


# --------------------------------------------------------------------------------------------------
# fix round 3: a journal's genesis never repeats (R2-1), the rehearsal proved in its journal
# (R-REHEARSAL-PROOF, R2-2), the library keygen never writes the tournament's key (R2-3)


def test_a_fresh_rehearsal_journal_refuses_the_archived_rehearsals_activations(
    tmp_path, keys, monkeypatch
) -> None:
    """R2-1: the rehearsal begins again exactly as before, yet its genesis is another (the
    journal's anchor), so the archived rehearsal's A1 and A2, hung in the fresh journal, are
    refused."""

    rehearsal = tmp_path / "top40-v8" / "rehearsal"
    fresh = rehearsal / "journal.jsonl"
    monkeypatch.setattr(rounds, "REHEARSAL_DIR", rehearsal)
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", fresh)
    monkeypatch.setattr(probes, "JOURNAL", tmp_path / "top40-v8" / "private" / "journal.jsonl")
    put_key(keys.with_name(activation_check.REHEARSAL_KEY_NAME), OTHER_KEY)
    journal.initialize(fresh)
    first = journal.append(fresh, "rehearsal_started", {"teams": ["canary-01"]})
    scratch_a1(tmp_path / "records", fresh, key=OTHER_KEY)
    assert set(activation.check_active(fresh)) == {"A1", "A2"}
    archive = activation.rotate_rehearsal(now=at(12))
    again = journal.append(fresh, "rehearsal_started", {"teams": ["canary-01"]})
    assert again.payload == first.payload and again.record_sha256 != first.record_sha256
    for record in journal.read(archive / "journal.jsonl"):
        if record.event_type in ("user_decision", "activated_a1", "activated_a2"):
            journal.append(fresh, record.event_type, dict(record.payload))
    with pytest.raises(ActivationError, match="made for another journal .*genesis"):
        activation.check_active(fresh)


@pytest.mark.parametrize(
    "breakage, match",
    [
        ("receipt_of_another_journal", "not records of the current rehearsal"),
        ("an_earlier_run_presented_again", "not records of the current rehearsal"),
        ("no_rehearsal_started", "no rehearsal_started before its rehearsal_completed"),
        ("no_events", "lists no events"),
        ("init_gate_failed", "shows no whole segment"),
        ("no_round_opened", "shows no whole segment"),
        ("no_segment_ended", "shows no whole segment"),
    ],
)
def test_tournament_a1_needs_the_rehearsal_proved_in_its_journal(
    world, tmp_path, breakage, match
) -> None:
    """R-REHEARSAL-PROOF: the receipt's ``events`` must be records of the current rehearsal
    journal, between its ``rehearsal_started`` and its latest ``rehearsal_completed``, and show
    one whole segment of a round."""

    receipt, rehearsal = world["receipts"][-1], world["rehearsal_journal"]
    cli = finals.sha(world["cli"].read_bytes())
    if breakage == "receipt_of_another_journal":
        elsewhere = tmp_path / "elsewhere" / "RECEIPT.json"
        finals.rehearse(elsewhere, cli_sha256=cli)
        receipt.write_bytes(elsewhere.read_bytes())
        finals.record_rehearsal(receipt)
    elif breakage == "an_earlier_run_presented_again":
        journal.append(rehearsal, "rehearsal_started", {"teams": ["canary-01"]})
        finals.record_rehearsal(receipt)  # the earlier run's receipt, completed again
    else:
        rehearsal.unlink()
        if breakage == "no_rehearsal_started":
            finals.rehearse(receipt, cli_sha256=cli, started=False)
        elif breakage == "no_events":
            finals.rehearse(receipt, cli_sha256=cli, cite=())
        elif breakage == "init_gate_failed":
            finals.rehearse(receipt, cli_sha256=cli, gate_passed=False)
        elif breakage == "no_round_opened":
            finals.rehearse(receipt, cli_sha256=cli, cite=finals.PROOF_EVENTS[1:])
        else:
            finals.rehearse(receipt, cli_sha256=cli, cite=finals.PROOF_EVENTS[:-1])
    before = world["journal"].read_bytes()
    with pytest.raises(ActivationError, match=match):
        a1(world)
    unchanged(world, before)


def test_keygen_never_writes_the_tournaments_key(tmp_path, keys) -> None:
    """R2-3: the library refuses the tournament's key path -- through any alias -- and writes the
    rehearsal's; tournament A1 alone generates the tournament's."""

    with pytest.raises(ActivationError, match="generated by tournament A1 alone"):
        activation.keygen(keys)
    keys.parent.mkdir(parents=True, exist_ok=True)
    alias = tmp_path / "alias"
    alias.symlink_to(keys.parent, target_is_directory=True)
    with pytest.raises(ActivationError, match="generated by tournament A1 alone"):
        activation.keygen(alias / keys.name)
    assert not keys.exists()
    written = activation.keygen(activation.rehearsal_key_path())
    assert oct(written.stat().st_mode & 0o777) == "0o600" and not keys.exists()


def test_the_cli_refuses_a_fresh_rehearsal_journal_holding_the_archived_activations(
    bare_mirror, tmp_path, keys, monkeypatch
) -> None:
    """R2-1 on the real path: on a mirror, a rehearsal activated (records made over the mirror,
    under the rehearsal's own key), rotated by the CLI, begun again alike and its archived A1 and
    A2 hung in the fresh journal -- the freeze CLI on the rehearsal journal exits 3."""

    root, home = bare_mirror["root"], bare_mirror["home"]
    private = bare_mirror["journal"].parent
    fresh = bare_mirror["rehearsal"]
    monkeypatch.setattr(rounds, "REHEARSAL_DIR", fresh.parent)
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", fresh)
    monkeypatch.setattr(probes, "JOURNAL", bare_mirror["journal"])
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", private / "signing.key")
    rehearsal_key = put_key(private / activation_check.REHEARSAL_KEY_NAME, OTHER_KEY)
    try:
        with finals.running_checkout(root, mirror=True):
            journal.initialize(fresh)
            journal.append(fresh, "rehearsal_started", {"teams": ["canary-01"]})
            scratch_a1(tmp_path / "records", fresh, key=OTHER_KEY)
            assert set(activation.check_active(fresh)) == {"A1", "A2"}
        archives = fresh.parent.parent / activation.REHEARSAL_ARCHIVE_NAME
        earlier = set(archives.iterdir()) if archives.exists() else set()
        rotated = run_cli(root, home, "rotate-rehearsal")
        assert rotated.returncode == 0, rotated.stderr
        (archive,) = set(archives.iterdir()) - earlier
        journal.append(fresh, "rehearsal_started", {"teams": ["canary-01"]})
        for record in journal.read(archive / "journal.jsonl"):
            if record.event_type in ("user_decision", "activated_a1", "activated_a2"):
                journal.append(fresh, record.event_type, dict(record.payload))
        before = fresh.read_bytes()
        done = run_script(
            root, home, "top40v8_freeze.py", "--round", "r-final", "--journal", str(fresh)
        )
        assert done.returncode == 3 and "A1 was made for another journal" in done.stderr
        assert fresh.read_bytes() == before
    finally:  # the mirror as the other tests expect it: no rehearsal, no rehearsal key
        shutil.rmtree(fresh.parent, ignore_errors=True)
        shutil.rmtree(fresh.parent.parent / activation.REHEARSAL_ARCHIVE_NAME, ignore_errors=True)
        rehearsal_key.unlink(missing_ok=True)
