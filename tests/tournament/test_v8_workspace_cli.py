"""Gap G2: ``scripts/top40v8_workspace.py`` -- provision, list, orphans, replace.

Every CLI test runs the real script as a subprocess under a fake ``$HOME`` (so ``STAGE_ROOT`` is
``<fake home>/.top40v8-stage``, as Task 28's tests have it), on a rehearsal or test journal; the
only seams patched in the subprocess are those Task 28's tests patch in process -- the kit build
(``kit_build.materialise`` copies a pre-built, clean reference kit: the shared worktree is rarely
clean) -- plus the organizer's fixed paths (``probes.JOURNAL``, ``round.STAGE_MAP`` and the
rehearsal's), pointed into ``tmp_path`` so the tournament's own files are never touched, and the
live-jail listing (no ``systemctl`` is called). ``top40v8_round.py open`` then finds the stage map
by default.

The tournament-journal gate after A1 (replace only under an amendment, R-A1-AMENDMENT) is tested in
process, on a journal holding a real, signed A1 and a real amendment (``finals.activate_scratch``,
``activation.amend``). Its toy mount is not the canonically calibrated IS data, so that one
test stands in numerical calibration after checking the actual bound mount; production
calibration gates run for real in test_v8_activation.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    activation,
    activation_check,
    decide,
    freeze_record,
    jail,
    journal,
    kit_build,
    probes,
    workspace,
)
from crypto_trade.tournament.v8 import round as rounds
from crypto_trade.tournament.v8.policy import POLICY

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "top40v8_workspace.py"
ROUND_SCRIPT = REPO / "scripts" / "top40v8_round.py"
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
REFERENCE_COMMIT = "1" * 40
REAL_STAGE_ROOT = jail.STAGE_ROOT


def _restamp(kit: Path, *, commit: str) -> None:
    """A kit's recorded ``source`` rewritten as a clean commit (Task 28's helper)."""

    path = kit / kit_build.MANIFEST
    manifest = json.loads(path.read_text())
    manifest["source"] = {"commit": commit, "dirty": []}
    manifest["kit_sha256"] = kit_build.kit_digest(manifest)
    kit.chmod(0o755)
    path.chmod(0o644)
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=True) + "\n")
    path.chmod(0o444)
    kit.chmod(0o555)
    assert kit_build.verify_kit(kit).kit_sha256 == manifest["kit_sha256"]


def _reference(root: Path, name: str, *, playbook: str = "# Playbook\n") -> Path:
    docs = root / f"{name}-docs"
    docs.mkdir()
    for doc in kit_build.DOC_NAMES:
        (docs / doc).write_text(f"# {doc}\n", encoding="utf-8")
    (docs / "PLAYBOOK.md").write_text(playbook, encoding="utf-8")
    kit = root / name
    kit_build.materialise(kit, docs=docs, allow_dirty=True)
    _restamp(kit, commit=REFERENCE_COMMIT)
    return kit


@pytest.fixture(scope="module")
def kits(tmp_path_factory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("ws-cli-kits")
    return _reference(root, "kit-a"), _reference(root, "kit-b", playbook="# Playbook, revised\n")


@pytest.fixture(scope="module")
def generation(tmp_path_factory) -> Path:
    return make_fixture_store(tmp_path_factory.mktemp("ws-cli-gen"), weeks=12)


@pytest.fixture(scope="module")
def mount(generation) -> Path:
    return make_fixture_mount(generation, "2021-03-01")


class Bench:
    """A fake HOME and the organizer's fixed paths under ``tmp_path``."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.home = tmp_path / "home" / "someone"
        self.home.mkdir(parents=True)
        self.stage_root = self.home / ".top40v8-stage"
        private = tmp_path / "organizer"
        private.mkdir(mode=0o700)
        self.tournament = private / "journal.jsonl"
        self.stage_map = private / "stage-map.json"
        self.rehearsal_dir = tmp_path / "rehearsal"
        self.rehearsal_dir.mkdir()
        self.rehearsal = self.rehearsal_dir / "journal.jsonl"
        self.rehearsal_map = self.rehearsal_dir / "stage-map.json"
        self.salts = private / "salts"

    def wrapper(self, script: Path, kit: Path | None) -> str:
        lines = [
            "import shutil, sys, importlib.util",
            "from pathlib import Path",
            "import crypto_trade.tournament.v8.loadguard  # first, as every organizer CLI",
            "from crypto_trade.tournament.v8 import kit_build, probes",
            "from crypto_trade.tournament.v8 import round as rounds",
            f"probes.JOURNAL = Path({str(self.tournament)!r})",
            f"rounds.STAGE_MAP = Path({str(self.stage_map)!r})",
            f"rounds.REHEARSAL_JOURNAL = Path({str(self.rehearsal)!r})",
            f"rounds.REHEARSAL_STAGE_MAP = Path({str(self.rehearsal_map)!r})",
            f"rounds.PRIORITY_SALTS = Path({str(self.salts)!r})",
            f"rounds.ROUNDS_DIR = Path({str(self.tmp / 'organizer' / 'rounds')!r})",
            f"rounds.WITNESS_OUT = Path({str(self.tmp / 'organizer' / 'witness')!r})",
            f"rounds.REHEARSAL_ROUNDS_DIR = Path({str(self.rehearsal_dir / 'rounds')!r})",
            f"rounds.REHEARSAL_WITNESS_OUT = Path({str(self.rehearsal_dir / 'witness')!r})",
            "rounds.system_live_jails = lambda: ()",
        ]
        if kit is not None:
            lines += [
                f"KIT = Path({str(kit)!r})",
                "def materialise(dest, *args, **kwargs):",
                "    shutil.copytree(KIT, dest)",
                "    return kit_build.verify_kit(dest)",
                "kit_build.materialise = materialise",
            ]
        lines += [
            f"spec = importlib.util.spec_from_file_location('cli', {str(script)!r})",
            "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)",
            "sys.exit(module.main(sys.argv[1:]))",
        ]
        return "\n".join(lines) + "\n"

    def run(self, *args: str, kit: Path | None = None, script: Path = SCRIPT):
        env = {
            **os.environ,
            **THREADS,
            "HOME": str(self.home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(REPO / "src"),
        }
        env.pop(jail.SECRETS_ENV, None)
        return subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, "-c", self.wrapper(script, kit), *args],
            capture_output=True,
            text=True,
            timeout=600,
            env=env,
            cwd=REPO,
            check=False,
        )

    def stages(self, stage_map: Path) -> dict[str, str]:
        mode = stage_map.stat().st_mode & 0o777
        assert mode == 0o600
        return json.loads(stage_map.read_text())


@pytest.fixture
def bench(tmp_path) -> Bench:
    made = Bench(tmp_path)
    yield made
    assert jail.STAGE_ROOT == REAL_STAGE_ROOT  # nothing here moved the real one ...
    assert not str(made.stage_root).startswith(str(REAL_STAGE_ROOT))  # ... or wrote under it


def test_the_rehearsal_provisions_lists_and_the_round_opens_on_its_map(bench, kits, mount):
    journal.initialize(bench.rehearsal)
    journal.append(bench.rehearsal, "rehearsal_started", {"teams": ["canary-01", "canary-02"]})
    common = ["--mount", str(mount), "--kit", str(kits[0])]
    done = bench.run("provision", "--rehearsal", "--teams", "2", *common, kit=kits[0])
    assert done.returncode == 0, done.stderr
    first = bench.stages(bench.rehearsal_map)
    assert sorted(first.values()) == ["canary-01", "canary-02"]
    assert all((bench.stage_root / token / "stage.json").is_file() for token in first)
    again = bench.run("provision", "--rehearsal", "--teams", "2", *common, kit=kits[0])
    assert again.returncode == 0, again.stderr
    assert bench.stages(bench.rehearsal_map) == first  # idempotent: same tokens
    listed = bench.run("list", "--rehearsal")
    assert listed.returncode == 0 and "2 stage(s)" in listed.stdout
    assert "canary-01: kit" in listed.stdout and "canary-02: kit" in listed.stdout
    assert not any(token in listed.stdout + listed.stderr for token in first)  # never a token
    orphans = bench.run("orphans", "--rehearsal")
    assert orphans.returncode == 0 and "0 orphan(s)" in orphans.stdout
    stray = bench.stage_root / ("f" * 32)
    stray.mkdir()
    orphans = bench.run("orphans", "--rehearsal")
    assert (
        orphans.returncode == 0 and "1 orphan(s)" in orphans.stdout and str(stray) in orphans.stdout
    )
    assert stray.is_dir()  # reported, never removed
    stray.rmdir()
    # the round runner finds the stage map by default
    opened = bench.run(
        "open", "--round", "r1", "--kind", "research", "--rehearsal", script=ROUND_SCRIPT
    )
    assert opened.returncode == 0, opened.stderr
    (payload,) = [
        r.payload for r in journal.read(bench.rehearsal) if r.event_type == "round_opened"
    ]
    assert sorted(payload["order"]) == ["canary-01", "canary-02"]


def test_provision_refuses_a_bad_count_and_a_bad_kit(bench, kits, mount, tmp_path):
    journal.initialize(bench.rehearsal)
    common = ["--mount", str(mount), "--kit", str(kits[0])]
    for count in ("0", "100"):
        done = bench.run("provision", "--rehearsal", "--teams", count, *common, kit=kits[0])
        assert done.returncode == 3 and "--teams is a count" in done.stderr
    dirty = tmp_path / "dirty-kit"
    shutil.copytree(kits[0], dirty)
    _restamp(dirty, commit=None)  # type: ignore[arg-type]
    done = bench.run(
        "provision", "--rehearsal", "--teams", "1", "--mount", str(mount), "--kit", str(dirty),
        kit=kits[0],
    )  # fmt: skip
    assert done.returncode == 3 and "clean commit" in done.stderr
    assert not bench.rehearsal_map.exists()
    usage = bench.run("provision", "--rehearsal", *common)  # no --teams
    assert usage.returncode == 2


def test_the_rehearsal_replaces_every_stage_with_a_reason(bench, kits, mount):
    journal.initialize(bench.rehearsal)
    common = ["--mount", str(mount)]
    assert (
        bench.run(
            "provision", "--rehearsal", "--teams", "2", *common, "--kit", str(kits[0]), kit=kits[0]
        ).returncode
        == 0
    )
    reason = bench.tmp / "reason.txt"
    reason.write_bytes(b"A kit fix: the playbook's stop section, revised.\n")
    done = bench.run(
        "replace", "--rehearsal", *common, "--kit", str(kits[1]), "--reason-file", str(reason),
        kit=kits[1],
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    held = {
        json.loads((bench.stage_root / token / "stage.json").read_text())["kit"]["kit_sha256"]
        for token in bench.stages(bench.rehearsal_map)
    }
    assert held == {kit_build.verify_kit(kits[1]).kit_sha256}
    phases = [
        r.payload
        for r in journal.read(bench.rehearsal)
        if r.event_type == "repair_granted" and r.payload.get("action") == rounds.REPLACE_STAGES
    ]
    assert [p["phase"] for p in phases] == ["started", "completed"]
    assert phases[0]["reason"] == reason.read_text()  # byte for byte
    no_reason = bench.run("replace", "--rehearsal", *common, "--kit", str(kits[1]), kit=kits[1])
    assert no_reason.returncode == 2


def test_the_tournament_journal_provisions_before_a1_only(bench, kits, mount):
    common = ["--mount", str(mount), "--kit", str(kits[0])]
    refused = bench.run(
        "provision", "--teams", "1", *common, "--stage-map", str(bench.tmp / "elsewhere.json"),
        kit=kits[0],
    )  # fmt: skip
    assert refused.returncode == 3 and "--stage-map is refused" in refused.stderr
    done = bench.run("provision", "--teams", "2", *common, kit=kits[0])  # no journal yet: pre-A1
    assert done.returncode == 0, done.stderr
    assert sorted(bench.stages(bench.stage_map).values()) == ["team-01", "team-02"]
    journal.initialize(bench.tournament)
    early = bench.tmp / "early-reason.txt"
    early.write_text("a kit fix before A1")
    before_a1 = bench.run(
        "replace", "--mount", str(mount), "--kit", str(kits[1]), "--reason-file", str(early),
        kit=kits[1],
    )  # fmt: skip
    assert before_a1.returncode == 0, before_a1.stderr  # before A1: still provisioning
    journal.append(bench.tournament, journal.USER_DECISION, finals.GREEN_LIGHT)
    journal.append(bench.tournament, "activated_a1", {"record": "/nowhere/a1.json"})
    before = bench.stage_map.read_bytes()
    after = bench.run("provision", "--teams", "3", *common, kit=kits[0])
    assert after.returncode == 3 and "before A1 only" in after.stderr
    assert bench.stage_map.read_bytes() == before
    assert bench.run("list").returncode == 0 and bench.run("orphans").returncode == 0
    reason = bench.tmp / "reason.txt"
    reason.write_text("a kit fix")
    replaced = bench.run(
        "replace", "--mount", str(mount), "--kit", str(kits[1]), "--reason-file", str(reason),
        kit=kits[1],
    )  # fmt: skip
    assert (
        replaced.returncode == 3 and "only under an amendment (R-A1-AMENDMENT)" in replaced.stderr
    )
    mixed = bench.run(
        "provision", "--rehearsal", "--journal", str(bench.tournament), "--teams", "1", *common,
        kit=kits[0],
    )  # fmt: skip
    assert mixed.returncode == 3 and "never provisions against the tournament" in mixed.stderr


# --------------------------------------------------------------------------------------------------
# after A1: replace under an amendment, once per amendment (in process)


def _load_cli():
    spec = importlib.util.spec_from_file_location("ws_cli_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["ws_cli_under_test"] = module
    spec.loader.exec_module(module)
    return module


def test_after_a1_the_stages_are_replaced_only_under_an_amendment(
    tmp_path, kits, mount, generation, monkeypatch
) -> None:
    cli = _load_cli()
    monkeypatch.setattr(cli.loadguard, "check", lambda: None)  # pytest imported v8 first
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
    monkeypatch.setattr(jail, "SECRETS", home / ".top40v8-secrets")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    monkeypatch.setattr(rounds, "STAGE_MAP", private / "stage-map.json")
    monkeypatch.setattr(rounds, "REHEARSAL_STAGE_MAP", tmp_path / "absent" / "r.json")
    monkeypatch.setattr(rounds, "REHEARSAL_JOURNAL", tmp_path / "absent" / "r.jsonl")
    monkeypatch.setattr(rounds, "system_live_jails", lambda: ())
    monkeypatch.setattr(
        freeze_record, "DEFAULT_KEY_PATH", finals.write_key(private / "signing.key")
    )
    materialised = {"kit": kits[0]}

    def materialise(dest, *args, **kwargs):
        shutil.copytree(materialised["kit"], dest)
        return kit_build.verify_kit(dest)

    monkeypatch.setattr(kit_build, "materialise", materialise)
    common = ["--mount", str(mount)]
    assert cli.main(["provision", "--teams", "2", *common, "--kit", str(kits[0])]) == 0
    # A1, over a scratch checkout, on this (tournament) journal
    root = finals.use_checkout(tmp_path / "checkout", monkeypatch)
    mount_id = mount.name[3:]

    def fixture_calibration(bound_mount, policy):
        assert bound_mount == mount and policy is POLICY
        return []  # toy data; the real calibration gate runs in test_v8_activation

    monkeypatch.setattr(activation, "calibration_problems", fixture_calibration)
    journal.initialize(path)
    made = finals.activate_scratch(
        tmp_path / "act", path, generation_id="a" * 64, mount_id=mount_id
    )
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-1]))  # A1 alone: amendments come before A2
    reason = tmp_path / "reason.txt"
    reason.write_text("the kit fix of amendment 1")
    replace = ["replace", *common, "--kit", str(kits[1]), "--reason-file", str(reason)]
    assert cli.main(replace) == 3  # no amendment
    # the fix, the user's approval, the amendment
    made["a1_file"].write_text("BOUND_BY = 'A1, the kit fix'\n")
    # the kit fix re-renders a document the kit ships: the chain binds kit-b's PLAYBOOK
    playbook = root / activation_check.DOCS_RELATIVE / "PLAYBOOK.md"
    playbook.write_text("# Playbook, revised\n", encoding="utf-8")
    decide.record_decision(
        path, quote="Yes, amend.", decision={"action": "amend", "reason": "a kit fix"}
    )
    # the fixed checkout materialises kit-b: the chain binds its content (fix round 3, N3)
    materialised["kit"] = kits[1]
    activation.amend(
        path,
        tmp_path / "amendment-1.json",
        reason="the kit fix",
        policy=POLICY,
        key=None,
        root=root,
        src=activation_check.SRC_ROOT,
        require_committed=False,
        current_mount=mount,
    )
    # a reference kit that is not what the checkout materialises now (the amended code): refused
    materialised["kit"] = kits[0]
    with pytest.raises(cli.GateRefused, match="not what this checkout materialises now"):
        cli.replace_gate(cli._paths(cli.parse_args(replace)))
    # another IS mount than A1's: refused
    other = make_fixture_mount(generation, "2021-03-08")
    args = cli._paths(
        cli.parse_args(["replace", "--mount", str(other), "--kit", str(kits[1]), "--reason", "x"])
    )
    materialised["kit"] = kits[1]
    with pytest.raises(
        cli.GateRefused, match="not the one A1's chain binds .*a data or policy amendment rebinds"
    ):
        cli.replace_gate(args)
    # a replace that started and never completed (interrupted) consumes no amendment: it is run
    # again under the same one, and converges
    journal.append(
        path,
        "repair_granted",
        {"action": rounds.REPLACE_STAGES, "phase": "started", "replace_id": "0" * 32},
    )
    assert "under amendment 1" in cli.replace_gate(cli._paths(cli.parse_args(replace)))
    lock = root / "uv.lock"  # an A1-bound file no amendment rebound: A1 does not hold
    saved = lock.read_bytes()
    lock.write_bytes(saved + b"# drift\n")
    with pytest.raises(cli.GateRefused, match="A1 and its amendments do not hold"):
        cli.replace_gate(cli._paths(cli.parse_args(replace)))
    lock.write_bytes(saved)
    # R-AMEND-FORCES-REPLACE (fix round 2): the runner and the service refuse the old stages
    stages = workspace.load_stages(rounds.STAGE_MAP)
    assert rounds.amended_stage_problems(
        stages, activation_check.check_active(path, None, ("A1",))["A1"]
    )
    with pytest.raises(rounds.RoundRefused, match="R-AMEND-FORCES-REPLACE") as refused:
        rounds.activation_mode(path, stages)
    assert "its kit's PLAYBOOK.md is not the chain's" in str(refused.value)
    assert "top40v8_workspace.py replace" in str(refused.value)
    with pytest.raises(rounds.RoundRefused, match="R-AMEND-FORCES-REPLACE"):
        rounds.unit_gate(rehearsal=False)
    assert cli.main(replace) == 0  # under the amendment
    stages = workspace.load_stages(rounds.STAGE_MAP)
    assert rounds.activation_mode(path, stages) == rounds.ACTIVATED
    assert "A1 is active" in rounds.unit_gate(rehearsal=False)
    stage_map = rounds.STAGE_MAP
    held = {stage.mount_id for stage in workspace.load_stages(stage_map).values()}
    assert held == {mount_id}
    kits_held = {rounds.stage_kit(stage) for stage in workspace.load_stages(stage_map).values()}
    assert kits_held == {kit_build.verify_kit(kits[1]).kit_sha256}
    # once per amendment
    assert cli.main(replace) == 3
    with pytest.raises(cli.GateRefused, match="once per amendment"):
        cli.replace_gate(cli._paths(cli.parse_args(replace)))
    # a frozen field never replaces
    journal.append(path, "field_frozen", {"note": "test"})
    with pytest.raises(cli.GateRefused, match="field is frozen"):
        cli.replace_gate(cli._paths(cli.parse_args(replace)))


def test_amended_stage_problems_check_the_mount_the_kit_code_and_the_kit_documents(
    tmp_path, kits
) -> None:
    """R-AMEND-FORCES-REPLACE (fix round 2), case by case on one stage."""

    from crypto_trade.tournament.v8 import evaluate

    token = "a" * 32
    root = tmp_path / "stages" / token
    root.mkdir(parents=True)
    shutil.copytree(kits[0], root / "kit")
    stage = workspace.TeamStage(team="team-01", token=token, root=root, mount_id="c" * 64)
    docs = activation_check.DOCS_RELATIVE

    def digest(name: str) -> str:
        return hashlib.sha256((root / "kit" / "docs" / name).read_bytes()).hexdigest()

    effective = {
        "amendments": ["e" * 64],
        "bindings": {
            "mount_id": "c" * 64,
            "kit_closure_sha256": evaluate.closure_fingerprint(
                kit_build.ROOTS, root / "kit" / "lib"
            ),
        },
        "files": {(docs / name).as_posix(): digest(name) for name in kit_build.DOC_NAMES},
    }
    stages = {"team-01": stage}
    assert rounds.amended_stage_problems(stages, effective) == []
    moved = {**effective, "bindings": {**effective["bindings"], "mount_id": "d" * 64}}
    assert rounds.amended_stage_problems(stages, moved) == [
        f"team-01: its IS mount {'c' * 12} is not the chain's {'d' * 12}"
    ]
    other = {**effective, "bindings": {**effective["bindings"], "kit_closure_sha256": "f" * 64}}
    assert rounds.amended_stage_problems(stages, other) == [
        "team-01: its kit's code is not the chain's kit closure"
    ]
    files = dict(effective["files"])
    files[(docs / "DATA.md").as_posix()] = "0" * 64
    assert rounds.amended_stage_problems(stages, {**effective, "files": files}) == [
        "team-01: its kit's DATA.md is not the chain's"
    ]
    unbound = {k: v for k, v in effective["files"].items() if not k.endswith("RULES.md")}
    assert rounds.amended_stage_problems(stages, {**effective, "files": unbound}) == []
    # the kit's whole content, the commit stamp aside (fix round 3, N3)
    manifest = json.loads((root / "kit" / kit_build.MANIFEST).read_text(encoding="utf-8"))
    content = workspace.kit_content_sha256(manifest)
    bound = {**effective, "bindings": {**effective["bindings"], "kit_content_sha256": content}}
    assert rounds.amended_stage_problems(stages, bound) == []
    shifted = {**effective, "bindings": {**effective["bindings"], "kit_content_sha256": "f" * 64}}
    assert rounds.amended_stage_problems(stages, shifted) == [
        "team-01: its kit's content is not the chain's"
    ]
    # the modes are content too (gaps fix round 4, R5): bin/t8's executable bit
    modes = {**manifest["modes"], "bin/t8": "0444"}
    assert workspace.kit_content_sha256({**manifest, "modes": modes}) != content
    shim = root / "kit" / "bin" / "t8"
    shim.chmod(0o444)
    assert rounds.amended_stage_problems(stages, bound) == [
        "team-01: its kit's content is not the chain's"
    ]
    shim.chmod(0o555)
    assert rounds.amended_stage_problems(stages, bound) == []
    # before any amendment nothing is compared: A1's own check stands alone
    assert rounds.amended_stage_problems(stages, {**moved, "amendments": []}) == []
    with pytest.raises(rounds.RoundRefused, match="R-AMEND-FORCES-REPLACE"):
        rounds.refuse_unreplaced_stages(stages, moved)
    rounds.refuse_unreplaced_stages(stages, effective)
