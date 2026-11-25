"""The actual committed A1 path accepts only the isolated, deterministic IS rehearsal.

Calibration has its own complete suite; its costly reproduction is stood in here. Source
commit, docs, store verification, pinned runtime and provenance all use their real gates.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament.v8_fixtures import make_fixture_mount, write_fixture_canonical

from crypto_trade.tournament.v8 import (
    activation,
    calibration,
    docs,
    freeze_record,
    jail,
    journal,
    provenance,
    rehearsal_data,
    snapshot,
    store,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.windows import utc


@pytest.fixture(scope="module")
def input_mount(tmp_path_factory):
    root = tmp_path_factory.mktemp("complete-is-input")
    canonical = write_fixture_canonical(
        root / "canonical", weeks=225, n_symbols=12, start="2019-12-30"
    )
    identity = snapshot.build_generation(
        canonical, root / "gen", end=utc(POLICY.windows.holdout_start)
    )
    return make_fixture_mount(root / "gen" / identity, POLICY.windows.holdout_start)


@pytest.fixture
def exercise(tmp_path, monkeypatch, input_mount):
    home = tmp_path / "exercise"
    root = home / "checkout"
    finals.make_mirror(root, calibration_gate=True)
    # This regression must exercise the real A1 provenance branch, not the legacy CLI stand-in.
    path = Path("src/crypto_trade/tournament/v8/activation.py")
    (root / path).write_bytes((finals.ROOT / path).read_bytes())
    mount = input_mount
    private = root / "tournament/top40-v8/private"
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", private / "signing.key")
    monkeypatch.setattr(rounds, "REHEARSAL_DIR", home)
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", home / "journal.jsonl")
    monkeypatch.setattr(activation, "calibration_problems", lambda *args: [])
    user = tmp_path / "user"
    monkeypatch.setattr(jail, "STAGE_ROOT", user / ".top40v8-stage")
    toolchain = private / "toolchain.json"
    cli = finals.pinned_cli(user, toolchain)
    with finals.running_checkout(root, mirror=True):
        data = rehearsal_data.prepare(mount, root / "data/top40v8", repo=root)
        for relative, body in docs.render(Path(data["mount"])).items():
            (root / relative).write_text(body)
        finals.commit(root)
        evidence = {
            "mount_id": store.CausalStore.open(mount).id,
            "is_data_digest": calibration.data_digest(store.CausalStore.open(mount).manifest),
            "policy_sha256": policy_sha256(),
            "executable": rehearsal_data.executable_identity(root),
            "cli_sha256": finals.sha(cli.read_bytes()),
        }
        (home / "SOURCE.json").write_text(json.dumps(evidence))
        receipts = finals.write_receipts(
            private / "spikes",
            rounds.REHEARSAL_JOURNAL,
            cli_sha256=evidence["cli_sha256"],
            mount=mount,
            source_repo=root,
        )[:-1]
        activation.keygen(activation.rehearsal_key_path())
        yield {
            "root": root,
            "home": home,
            "data": data,
            "mount": mount,
            "evidence": evidence,
            "receipts": receipts,
            "toolchain": toolchain,
        }


def activate_exercise(exercise):
    return activation.activate(
        "A1",
        rounds.REHEARSAL_JOURNAL,
        exercise["home"] / "activation/a1.json",
        files=activation.default_files("A1", exercise["root"]),
        receipts=exercise["receipts"],
        policy=POLICY,
        key=None,
        previous=None,
        root=exercise["root"],
        src=exercise["root"] / "src",
        generation=exercise["data"]["sealed"],
        mount=exercise["data"]["mount"],
        toolchain=exercise["toolchain"],
        require_committed=True,
    )


def test_isolated_rehearsal_reaches_normal_committed_a1_without_production_stamp(exercise):
    sealed = Path(exercise["data"]["sealed"])
    assert not provenance.manifest_path(sealed).exists()
    activate_exercise(exercise)
    record = activation.read_record(
        exercise["home"] / "activation/a1.json",
        freeze_record.load_signing_key(activation.rehearsal_key_path()),
    )
    binding = record["bindings"]["synthetic_rehearsal"]
    assert binding["generation_id"] == sealed.name
    assert binding["source_receipt_sha256"] == finals.sha(
        (exercise["home"] / "SOURCE.json").read_bytes()
    )
    assert any(r.event_type == "activated_a1" for r in journal.read(rounds.REHEARSAL_JOURNAL))
    assert not provenance.manifest_path(sealed).exists()


@pytest.mark.parametrize("field", ["policy_sha256", "executable", "is_data_digest", "cli_sha256"])
def test_normal_rehearsal_a1_refuses_stale_source_evidence(exercise, field):
    path = exercise["home"] / "SOURCE.json"
    evidence = json.loads(path.read_text())
    evidence[field] = "changed"
    path.write_text(json.dumps(evidence))
    with pytest.raises(activation.ActivationError, match="synthetic rehearsal"):
        activate_exercise(exercise)
    assert not any(r.event_type == "activated_a1" for r in journal.read(rounds.REHEARSAL_JOURNAL))


def test_synthetic_provenance_never_qualifies_on_the_production_path(exercise):
    sealed = Path(exercise["data"]["sealed"])
    provenance.write_build_manifest(sealed, commit="a" * 40)
    assert "synthetic rehearsal data never qualifies as a production build" in (
        provenance.provenance_problems(sealed, check_commit=False)
    )


def test_synthetic_provenance_requires_the_isolated_checkout(exercise):
    found = rehearsal_data.provenance_problems(
        Path(exercise["data"]["sealed"]),
        Path(exercise["data"]["mount"]),
        repo=exercise["root"].parent,
        cli_sha256=exercise["evidence"]["cli_sha256"],
    )
    assert len(found) == 1 and "isolated rehearsal checkout" in found[0]


def test_synthetic_provenance_refuses_a_verified_but_different_future(exercise, monkeypatch):
    original = rehearsal_data._array

    def altered(opened, name, extra):
        value = original(opened, name, extra)
        if name == "oi/oi":
            value[-1, 0] = 123456789.0
        return value

    monkeypatch.setattr(rehearsal_data, "_array", altered)
    sealed = rehearsal_data.generation(
        exercise["mount"],
        exercise["root"] / "data/top40v8/gen",
        end=utc(POLICY.windows.catchup_start),
        repo=exercise["root"],
    )
    identity = snapshot.build_is_mount(
        sealed,
        exercise["root"] / "data/top40v8/mounts",
        cut=utc(POLICY.windows.holdout_start),
    )
    found = rehearsal_data.provenance_problems(
        sealed,
        exercise["root"] / "data/top40v8/mounts" / f"is-{identity}",
        repo=exercise["root"],
        cli_sha256=exercise["evidence"]["cli_sha256"],
    )
    assert len(found) == 1 and "not the fixed IS repetition" in found[0]


def test_the_bound_synthetic_source_receipt_cannot_change_after_a1(exercise):
    activate_exercise(exercise)
    assert activation.check_active(rounds.REHEARSAL_JOURNAL, kinds=("A1",))
    path = exercise["home"] / "SOURCE.json"
    path.write_text(path.read_text() + "\n")
    with pytest.raises(activation.ActivationError, match="SOURCE evidence changed"):
        activation.check_active(rounds.REHEARSAL_JOURNAL, kinds=("A1",))


def test_normal_committed_activation_rejects_an_is_only_calibration_generation(exercise):
    cut = store.CausalStore.open(exercise["mount"])
    generation = exercise["mount"].parent.parent / "gen" / cut.manifest["parent"]
    path = journal.initialize(exercise["home"] / "production-check.jsonl")
    journal.append(path, journal.INCIDENT, {"kind": "scoring_preflight_fixture"})
    before = path.read_bytes()
    out = exercise["home"] / "production-a1.json"
    with pytest.raises(activation.ActivationError, match="complete policy window"):
        activation.activate(
            "A1",
            path,
            out,
            files=activation.default_files("A1", exercise["root"]),
            receipts=exercise["receipts"],
            policy=POLICY,
            key=finals.KEY,
            previous=None,
            root=exercise["root"],
            src=exercise["root"] / "src",
            generation=generation,
            mount=exercise["mount"],
            toolchain=exercise["toolchain"],
            require_committed=True,
        )
    assert not out.exists() and path.read_bytes() == before


def test_strict_preflight_requires_full_scoring_generation_and_real_provenance(exercise):
    script = finals.ROOT / "scripts/top40v8_preflight.py"
    spec = importlib.util.spec_from_file_location("v8_scoring_preflight", script)
    preflight = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preflight)
    cut = store.CausalStore.open(exercise["mount"])
    generation = exercise["mount"].parent.parent / "gen" / cut.manifest["parent"]
    args = {"phase": "pre-a1", "strict": True, "mount": exercise["mount"]}
    assert preflight.check_generation(None, **args).status == "fail"
    assert preflight.check_generation(exercise["home"] / "missing", **args).status == "fail"
    check = preflight.check_generation(generation, **args)
    assert check.status == "fail" and "complete policy window" in check.detail
    check = preflight.check_generation(
        exercise["data"]["sealed"], **{**args, "mount": exercise["data"]["mount"]}
    )
    assert check.status == "fail" and "build manifest" in check.detail


def test_corrupt_generation_is_a_controlled_provenance_refusal(exercise):
    sealed = Path(exercise["data"]["sealed"])
    victim = sealed / "bars/close.npy"
    victim.chmod(0o600)
    with victim.open("r+b") as handle:
        handle.seek(-1, 2)
        previous = handle.read(1)
        handle.seek(-1, 2)
        handle.write(bytes([previous[0] ^ 1]))
    found = rehearsal_data.provenance_problems(
        sealed,
        exercise["data"]["mount"],
        repo=exercise["root"],
        cli_sha256=exercise["evidence"]["cli_sha256"],
    )
    assert len(found) == 1 and "provenance" in found[0]
    assert len(provenance.scoring_window_problems(sealed)) == 1


@pytest.mark.parametrize("offset", [-1, 1])
def test_scoring_window_refuses_shorter_and_post_selection_generations(exercise, offset):
    generation = rehearsal_data.generation(
        exercise["mount"],
        exercise["root"] / "data/top40v8/gen",
        end=utc(POLICY.windows.catchup_start) + offset * rehearsal_data.WEEK,
        repo=exercise["root"],
    )
    assert "complete policy window" in provenance.scoring_window_problems(generation)[0]
