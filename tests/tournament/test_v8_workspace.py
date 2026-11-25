"""Task 28: team workspace provisioning: ``provision``, ``jail_spec`` and ``plant_canaries``.

Every test runs against a fake ``$HOME``: ``STAGE_ROOT`` and ``SECRETS`` point into ``tmp_path``,
so nothing here touches the real ``~/.top40v8-stage`` or ``~/.top40v8-secrets``. The kit is a
pre-built one, copied in place of ``kit_build.materialise`` (the shared worktree is rarely clean
and the generated docs do not exist yet), except where the real, strict ``materialise`` is the
point. The smoke test at the bottom runs the real ``systemd-run`` + ``bwrap`` jail around
``/bin/sh`` on a provisioned stage -- no model, no Claude CLI.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import jail, kit_build, kit_eda, ledger, runtime, store, workspace
from crypto_trade.tournament.v8.ledger import JAIL_LEDGER, LANE_LEDGER
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256

TEAM = "team-07"
OTHER = "team-11"
CANARY = "canary-01"
LANE_DIRS = {
    "feedback",
    "thesis",
    "strategy",
    "runs",
    "research",
    "candidates",
    "outbox",
    "submissions",
    "handoff",
}
REPO = Path(__file__).resolve().parents[2]
REAL_STAGE_ROOT = jail.STAGE_ROOT
REAL_SECRETS = jail.SECRETS


# --------------------------------------------------------------------------------------------------
# fixtures


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch) -> Path:
    """``$HOME``, ``STAGE_ROOT`` and ``SECRETS`` inside ``tmp_path``: no test touches the real
    stage root or the real secrets."""

    home = tmp_path / "home" / "someone"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(jail.SECRETS_ENV, raising=False)
    monkeypatch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
    monkeypatch.setattr(jail, "SECRETS", home / ".top40v8-secrets")
    assert Path.home() == home
    assert jail.STAGE_ROOT != REAL_STAGE_ROOT and jail.SECRETS != REAL_SECRETS
    return home


@pytest.fixture(scope="module")
def generation(tmp_path_factory) -> Path:
    return make_fixture_store(tmp_path_factory.mktemp("ws-gen"), weeks=12)


@pytest.fixture(scope="module")
def mounts(generation) -> tuple[Path, Path]:
    """Two IS mounts of one fixture generation, cut a week apart (two different ids)."""

    return make_fixture_mount(generation, "2021-03-01"), make_fixture_mount(
        generation, "2021-03-08"
    )


REFERENCE_COMMIT = "1" * 40
MOVED_COMMIT = "2" * 40


def _restamp(kit: Path, *, commit: str | None, dirty: tuple[str, ...] = ()) -> None:
    """Rewrite a kit's recorded ``source`` (and so its ``kit_sha256``), the files untouched: what
    materialising the same committed bytes at another commit, or from a dirty tree, records."""

    path = kit / kit_build.MANIFEST
    manifest = json.loads(path.read_text())
    manifest["source"] = {"commit": commit, "dirty": list(dirty)}
    manifest["kit_sha256"] = kit_build.kit_digest(manifest)
    kit.chmod(0o755)
    path.chmod(0o644)
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=True) + "\n")
    path.chmod(0o444)
    kit.chmod(0o555)
    assert kit_build.verify_kit(kit).kit_sha256 == manifest["kit_sha256"]


def _reference(root: Path, name: str, *, playbook: str = "# Playbook\n") -> Path:
    """A reference kit as the organizer builds it: every generated doc, a clean commit. (Built
    here from the working tree with ``allow_dirty`` -- tests only -- then stamped clean.)"""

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
    """Two clean reference kits whose content differs (one doc)."""

    root = tmp_path_factory.mktemp("ws-kits")
    first = _reference(root, "kit-a")
    second = _reference(root, "kit-b", playbook="# Playbook, revised\n")
    assert kit_build.verify_kit(first).kit_sha256 != kit_build.verify_kit(second).kit_sha256
    return first, second


class FakeMaterialise:
    """Stands in for ``kit_build.materialise``: copies a pre-built kit, records every call.
    ``commit`` simulates HEAD having moved: the same files, another recorded commit."""

    def __init__(self, kit: Path):
        self.kit = kit
        self.commit: str | None = None
        self.calls: list[tuple[Path, tuple, dict]] = []

    def __call__(self, dest, *args, **kwargs):
        self.calls.append((Path(dest), args, kwargs))
        shutil.copytree(self.kit, dest)
        if self.commit is not None:
            _restamp(Path(dest), commit=self.commit)
        return kit_build.verify_kit(dest)


@pytest.fixture
def materialise(monkeypatch, kits) -> FakeMaterialise:
    fake = FakeMaterialise(kits[0])
    monkeypatch.setattr(kit_build, "materialise", fake)
    return fake


@pytest.fixture
def organizer(fake_home) -> Path:
    directory = fake_home / "organizer"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def stage_map(organizer) -> Path:
    return organizer / "stage-map.json"


def _provision(team=TEAM, *, mount, kit, stage_map, rehearsal=False, policy=POLICY):
    return workspace.provision(
        team,
        mount_root=mount,
        kit_manifest=kit,
        policy=policy,
        stage_map=stage_map,
        rehearsal=rehearsal,
    )


@pytest.fixture
def stage(materialise, mounts, kits, stage_map) -> workspace.TeamStage:
    return _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _tree(root: Path) -> dict[str, tuple]:
    """Every entry under ``root``: kind, mode and content (never inode or time)."""

    entries: dict[str, tuple] = {}
    for directory, subdirs, files in os.walk(root):
        for name in [*subdirs, *files]:
            path = Path(directory) / name
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                entries[relative] = ("l", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                entries[relative] = ("d", stat.S_IMODE(info.st_mode))
            else:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                entries[relative] = ("f", stat.S_IMODE(info.st_mode), digest)
    return entries


def _toolchain(root: Path) -> tuple[Path, Path]:
    """A pinned CLI and a venv laid out as ``jail.build_jail_venv`` leaves them (never run)."""

    cli = root / "bin" / "codex-0.163.0"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_bytes(b"#!/bin/sh\nexit 0\n")
    cli.chmod(0o555)
    python_dir = root / "python" / "cpython-3.13.99-linux-x86_64-gnu"
    (python_dir / "bin").mkdir(parents=True, exist_ok=True)
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text(f"home = {python_dir / 'bin'}\nversion_info = 3.13.99\n")
    return cli, venv


def _cpus() -> tuple[int, ...]:
    """This process's own CPUs (ruling R-TWO-CPUS: a jail never widens the affinity)."""

    return tuple(sorted(os.sched_getaffinity(0)))


def _witness():
    script = REPO / "scripts" / "top40v8_ledger_witness.py"
    spec = importlib.util.spec_from_file_location("top40v8_ledger_witness_ws_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------------------------------
# the layout


def test_layout_exists_with_the_right_modes(stage, mounts, kits, stage_map):
    root = stage.root
    assert root == jail.STAGE_ROOT / stage.token
    assert root.parent == jail.STAGE_ROOT
    assert sorted(path.name for path in root.iterdir()) == sorted(
        ["home", "lane", "cfg", "kit", "data", "clock", "stage.json", "official-trials.jsonl"]
    )
    assert _mode(root) == 0o700
    for path in (stage.home, stage.lane, stage.cfg, stage.kit, stage.data, stage.clock):
        assert path.is_dir() and not path.is_symlink(), path
    assert stage.home == root / "home" and stage.lane == root / "lane"  # what the jail hard-codes
    assert _mode(stage.home) == 0o700 and not any(stage.home.iterdir())
    assert _mode(stage.lane) == 0o700
    assert {path.name for path in stage.lane.iterdir()} == LANE_DIRS | {"TEAM-BRIEF.md"}
    for name in LANE_DIRS:
        assert (stage.lane / name).is_dir() and _mode(stage.lane / name) == 0o700, name
    assert (stage.lane / "TEAM-BRIEF.md").is_file()
    # cfg: 0444 files, one link each, in a 0555 directory (what assert_cfg_covered requires)
    assert _mode(stage.cfg) == 0o555
    assert sorted(path.name for path in stage.cfg.iterdir()) == ["agents.json", "settings.json"]
    for name in ("agents.json", "settings.json"):
        info = (stage.cfg / name).lstat()
        assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o444
        assert info.st_nlink == 1
    # the kit: read-only, the reference's digest
    assert _mode(stage.kit) == 0o555
    assert kit_build.verify_kit(stage.kit).kit_sha256 == kit_build.verify_kit(kits[0]).kit_sha256
    for path in stage.kit.rglob("*"):
        assert not _mode(path) & 0o222, path
    # the data: one IS mount, keeping its is-<id> name, a sealed copy that verifies
    mount_id = mounts[0].name.removeprefix(store.MOUNT_PREFIX)
    assert stage.mount_id == mount_id
    assert _mode(stage.data) == 0o555
    assert [path.name for path in stage.data.iterdir()] == [mounts[0].name]
    assert stage.data_bind == stage.data / mounts[0].name
    assert store.verify_root(stage.data_bind)["id"] == mount_id
    for path in [stage.data_bind, *stage.data_bind.rglob("*")]:
        assert _mode(path) == (0o555 if path.is_dir() else 0o444), path
    assert not any(stage.data_bind.rglob("*.partial*"))
    # the copy shares no inode with the organizer's mount
    for path in mounts[0].rglob("*"):
        if path.is_file():
            copy = stage.data_bind / path.relative_to(mounts[0])
            assert copy.stat().st_ino != path.stat().st_ino
            assert copy.stat().st_nlink == 1
    # the clock directory: empty until the runner publishes budget.json
    assert not any(stage.clock.iterdir())
    # the organizer's records
    assert _mode(root / "stage.json") == 0o600
    assert _mode(stage_map) == 0o600
    assert json.loads(stage_map.read_text()) == {stage.token: TEAM}


def test_the_ledger_lives_at_the_host_path_of_jail_ledger(stage):
    assert JAIL_LEDGER == Path("/work/official-trials.jsonl")
    assert stage.ledger == stage.root / ledger.OFFICIAL_LEDGER
    assert stage.ledger.is_file() and _mode(stage.ledger) == 0o600
    assert stage.ledger.read_bytes() == b""
    assert not stage.ledger.is_relative_to(stage.lane)
    assert not (stage.lane / LANE_LEDGER).exists()
    for source, _, _ in workspace._bind_layout(stage.mount_id):
        assert not stage.ledger.is_relative_to(stage.root / source)


def test_cfg_files_parse(stage):
    agents = json.loads((stage.cfg / "agents.json").read_text())
    settings = json.loads((stage.cfg / "settings.json").read_text())
    assert agents == runtime.agents_json(POLICY)
    assert set(agents) == {"researcher", "engineer"}
    assert {entry["model"] for entry in agents.values()} == {POLICY.agents.model}
    assert settings == workspace.team_settings()
    assert settings["model"] == POLICY.agents.model
    assert settings["model_reasoning_effort"] == "max"
    assert settings["model_provider"] == "t8-relay"
    assert settings["approval_policy"] == "never"
    assert settings["sandbox_mode"] == "workspace-write"
    assert settings["sandbox_workspace_write"] == {
        "writable_roots": [jail.JAIL_LANE],
        "network_access": False,
        "exclude_tmpdir_env_var": True,
        "exclude_slash_tmp": True,
    }
    assert settings["agents"] == {"enabled": False}
    assert settings["web_search"] == "disabled"
    assert settings["mcp_servers"] == settings["plugins"] == settings["marketplaces"] == {}
    assert settings["shell_environment_policy"]["inherit"] == "none"


def test_team_id_never_appears_under_the_stage_root(stage, stage_map):
    """grep -r over names and bytes: the team id lives in the organizer's map, nowhere else."""

    hits = []
    for path in [stage.root, *stage.root.rglob("*")]:
        if TEAM in path.name:
            hits.append(str(path))
        if path.is_file() and not path.is_symlink() and TEAM.encode() in path.read_bytes():
            hits.append(f"{path} (content)")
    assert hits == []
    assert TEAM in stage_map.read_text()  # the map does name it, and it is outside
    assert not stage_map.resolve().is_relative_to(jail.STAGE_ROOT.resolve())
    brief = (stage.lane / "TEAM-BRIEF.md").read_text()
    assert "your team" in brief.lower()
    assert not re.search(r"\b(team|canary)-\d+\b", brief, re.IGNORECASE)  # no team id at all
    grep = subprocess.run(
        ["grep", "-rlF", TEAM, str(stage.root)], capture_output=True, text=True, check=False
    )
    assert grep.returncode == 1 and grep.stdout == ""  # 1: no match anywhere


def test_a_rehearsal_canary_is_never_named_in_its_stage(materialise, mounts, kits, organizer):
    stage = _provision(
        CANARY, mount=mounts[0], kit=kits[0], stage_map=organizer / "rehearsal-map.json",
        rehearsal=True,
    )  # fmt: skip
    grep = subprocess.run(
        ["grep", "-rlF", CANARY, str(stage.root)], capture_output=True, text=True, check=False
    )
    assert grep.returncode == 1
    assert not any(CANARY in path.name for path in stage.root.rglob("*"))
    assert json.loads((stage.root / "stage.json").read_text())["rehearsal"] is True


def test_stage_manifest_records_the_venv_and_no_team(stage, kits, mounts):
    manifest = json.loads((stage.root / "stage.json").read_text())
    assert manifest["schema"] == workspace.STAGE_SCHEMA
    assert manifest["token"] == stage.token
    assert manifest["venv"]["path"] == str(jail.STAGE_ROOT / "venv")
    assert manifest["venv"]["compile_bytecode"] is True
    assert "compileall" in manifest["venv"]["build"]  # uv sync cannot build the jail venv
    assert manifest["venv"]["built_by_provisioning"] is False
    assert not (jail.STAGE_ROOT / "venv").exists()  # recorded, never built here
    assert manifest["kit"]["kit_sha256"] == kit_build.verify_kit(kits[0]).kit_sha256
    reference = json.loads((kits[0] / kit_build.MANIFEST).read_text())
    assert manifest["kit"]["content_sha256"] == workspace.kit_content_sha256(reference)
    assert manifest["kit"]["commit"] == REFERENCE_COMMIT
    assert manifest["mount"]["id"] == stage.mount_id
    assert manifest["policy_sha256"] == policy_sha256(POLICY)
    assert manifest["layout"]["ledger"] == ledger.OFFICIAL_LEDGER
    for name in ("agents.json", "settings.json"):
        digest = hashlib.sha256((stage.cfg / name).read_bytes()).hexdigest()
        assert manifest["cfg"][name] == digest
    assert TEAM not in json.dumps(manifest)


# --------------------------------------------------------------------------------------------------
# the jail spec


def _expected_binds(stage: workspace.TeamStage) -> set[tuple[Path, str, bool]]:
    return {
        (stage.root / "kit", "/work/kit", False),
        (stage.root / "data" / f"is-{stage.mount_id}", f"/work/data/is-{stage.mount_id}", False),
        (stage.root / "lane", "/work/lane", True),
        (stage.root / "clock", "/clock", False),
        (stage.root / "cfg", "/home/team/.t8", False),
        (stage.root / "home", "/home/team", True),
    }


def test_jail_spec_binds_only_the_listed_paths(stage):
    spec = workspace.jail_spec(stage, cpus=_cpus())
    binds = {(bind.source, bind.target, bind.writable) for bind in spec.binds}
    assert len(spec.binds) == 6 and binds == _expected_binds(stage)
    assert spec.team == TEAM and spec.stage == stage.root and spec.cpus == _cpus()
    assert spec.memory_max == POLICY.host.team_memory_max
    assert spec.cpu_quota == POLICY.host.team_cpu_quota
    assert spec.workdir == jail.JAIL_WORK
    # the IS mount keeps its name under /work/data; /work/data itself is never a bind target
    assert jail.JAIL_DATA not in {bind.target for bind in spec.binds}
    assert stage.data_target == f"{jail.JAIL_DATA}/{store.MOUNT_PREFIX}{stage.mount_id}"
    # the kit finds the single is-<id> child of /work/data (here, its host twin)
    assert kit_eda.resolve_mount(stage.data) == stage.data_bind
    assert kit_eda.mount_id(stage.data) == stage.mount_id
    # TeamStage.work is the set of /work mount targets, never a stage directory
    assert stage.work == {
        "/work/kit": stage.kit,
        f"/work/data/is-{stage.mount_id}": stage.data_bind,
        "/work/lane": stage.lane,
    }
    assert not (stage.root / "work").exists()


def test_jail_spec_is_launch_ready(stage):
    """The jail and the runtime accept the spec as is: jail_argv binds exactly the stage's six
    sources, the cfg directory is covered by one read-only bind, and the HOME is untampered."""

    cli, venv = _toolchain(jail.STAGE_ROOT)
    spec = workspace.jail_spec(stage, cpus=_cpus())
    argv = jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)
    triples = [
        (argv[i], argv[i + 1], argv[i + 2])
        for i, item in enumerate(argv)
        if item in ("--bind", "--ro-bind")
    ]
    from_stage = {
        (Path(source), target, flag == "--bind")
        for flag, source, target in triples
        if Path(source).is_relative_to(stage.root)
    }
    assert from_stage == _expected_binds(stage)
    for _, source, _ in triples:  # nothing else of the stage root but the shared toolchain
        if Path(source).is_relative_to(jail.STAGE_ROOT):
            relative = Path(source).relative_to(jail.STAGE_ROOT)
            assert relative.parts[0] in jail.SHARED_STAGE_DIRS or relative.parts[0] == stage.token
    request = runtime.SessionRequest(
        team=TEAM,
        segment_id="s1",
        prompt="go",
        session_id=runtime.new_session_id(),
        resume=False,
        role="researcher",
        effort=POLICY.agents.researcher_effort,
    )
    runtime.assert_cfg_covered(request, spec)
    jail.assert_home_untampered(spec.stage, binds=spec.binds)


def test_writable_sources_lie_in_the_lane_and_overlap_nothing_read_only(stage):
    """R-WRITABLE-SOURCES: a writable bind's source lies inside stage/lane, the HOME has its own
    dedicated bind, and no writable source overlaps a read-only one."""

    spec = workspace.jail_spec(stage, cpus=_cpus())
    writable = [bind for bind in spec.binds if bind.writable]
    read_only = [bind.source.resolve() for bind in spec.binds if not bind.writable]
    for bind in writable:
        if bind.target == jail.JAIL_HOME:
            assert bind.source == stage.home
        else:
            assert bind.source.resolve().is_relative_to(stage.lane.resolve())
        source = bind.source.resolve()
        for other in read_only:
            assert not (source == other or source.is_relative_to(other))
            assert not other.is_relative_to(source)


def test_jail_spec_refuses_a_lane_that_points_at_a_read_only_source(stage):
    stage.lane.rename(stage.root / "lane.moved")
    stage.lane.symlink_to(stage.cfg)
    with pytest.raises(jail.JailError, match="overlaps read-only source"):
        workspace.jail_spec(stage, cpus=_cpus())


def test_jail_spec_refuses_the_hosts_reserved_cpus(stage):
    with pytest.raises(workspace.WorkspaceError, match="reserved"):
        workspace.jail_spec(stage, cpus=(POLICY.host.host_cpus[0],))


# --------------------------------------------------------------------------------------------------
# idempotency, tokens, repairs and refusals


def test_reprovisioning_is_idempotent(stage, materialise, mounts, kits, stage_map):
    before = _tree(stage.root)
    map_before = (stage_map.read_bytes(), stage_map.stat().st_ino)
    manifest_inode = (stage.root / "stage.json").stat().st_ino
    cfg_inodes = [(stage.cfg / name).stat().st_ino for name in runtime.CFG_FILES]
    again = _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert again == stage
    assert _tree(stage.root) == before
    assert (stage_map.read_bytes(), stage_map.stat().st_ino) == map_before  # never rewritten
    assert (stage.root / "stage.json").stat().st_ino == manifest_inode
    assert [(stage.cfg / name).stat().st_ino for name in runtime.CFG_FILES] == cfg_inodes
    assert len(materialise.calls) == 1  # the kit was verified, not rebuilt
    assert sorted(path.name for path in jail.STAGE_ROOT.iterdir()) == [stage.token]


def test_two_teams_get_different_tokens(stage, materialise, mounts, kits, stage_map):
    other = _provision(OTHER, mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert other.token != stage.token
    for token in (stage.token, other.token):
        assert len(token) == 32 and int(token, 16) >= 0
    assert other.root != stage.root and other.root.parent == stage.root.parent
    assert json.loads(stage_map.read_text()) == {stage.token: TEAM, other.token: OTHER}
    assert TEAM.encode() not in b"".join(p.read_bytes() for p in other.root.rglob("*.json"))


def test_the_token_is_random_not_a_function_of_the_team(
    stage, materialise, mounts, kits, organizer
):
    """Fifteen team ids are easy to enumerate: a token derived from the id (a hash, say) would
    name the team as surely as the id itself. The same team in another map gets another token."""

    again = _provision(mount=mounts[0], kit=kits[0], stage_map=organizer / "second-map.json")
    assert again.team == stage.team and again.token != stage.token
    for derived in (TEAM, TEAM.encode().hex()):
        assert derived not in stage.token
    assert stage.token != hashlib.sha256(TEAM.encode()).hexdigest()[:32]


def test_load_stages_reads_back_what_provision_returned(
    stage, materialise, mounts, kits, stage_map
):
    other = _provision(OTHER, mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert workspace.load_stages(stage_map) == {TEAM: stage, OTHER: other}


def test_the_witness_reads_the_stage_map(stage, stage_map):
    witness = _witness()
    assert witness.load_stage_map(stage_map) == {stage.token: TEAM}
    assert witness.team_ledger_path(jail.STAGE_ROOT, stage.token) == stage.ledger
    assert witness.ledger.OFFICIAL_LEDGER == stage.ledger.name


def test_reprovisioning_repairs_what_is_missing(stage, materialise, mounts, kits, stage_map):
    before = _tree(stage.root)
    (stage.lane / "runs").rmdir()
    (stage.lane / "TEAM-BRIEF.md").unlink()
    assert _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map) == stage
    assert _tree(stage.root) == before
    # a whole stage gone: rebuilt under the token the map already holds
    workspace._remove_tree(stage.root)
    assert _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map) == stage
    assert _tree(stage.root) == before
    assert len(materialise.calls) == 2


def test_reprovisioning_leaves_team_work_alone(stage, materialise, mounts, kits, stage_map):
    (stage.lane / "TEAM-BRIEF.md").write_text("our own notes\n")
    (stage.lane / "research" / "eda.py").write_text("x = 1\n")
    (stage.home / ".codex" / "projects").mkdir(parents=True)
    _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert (stage.lane / "TEAM-BRIEF.md").read_text() == "our own notes\n"
    assert (stage.lane / "research" / "eda.py").read_text() == "x = 1\n"
    assert (stage.home / ".codex" / "projects").is_dir()


def test_a_rebuilt_kit_that_differs_is_not_left_behind(stage, materialise, mounts, kits, stage_map):
    """Repairing a stage whose kit went missing: a kit that is not the reference is removed
    again, so the next re-provisioning rebuilds it rather than verify the wrong one."""

    workspace._remove_tree(stage.kit)
    materialise.kit = kits[1]
    with pytest.raises(workspace.WorkspaceError, match="files, modules or policy differ"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert not stage.kit.exists()
    materialise.kit = kits[0]
    assert _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map) == stage
    assert kit_build.verify_kit(stage.kit).kit_sha256 == kit_build.verify_kit(kits[0]).kit_sha256


def test_reprovisioning_never_replaces_the_kit_or_the_mount(
    stage, materialise, mounts, kits, stage_map
):
    before = _tree(stage.root)
    with pytest.raises(workspace.WorkspaceError, match="IS mount"):
        _provision(mount=mounts[1], kit=kits[0], stage_map=stage_map)
    with pytest.raises(workspace.WorkspaceError, match="kit"):
        _provision(mount=mounts[0], kit=kits[1], stage_map=stage_map)
    assert _tree(stage.root) == before


@pytest.mark.parametrize("planted", ["lane-dir", "brief", "cfg-mountpoint", "data"])
def test_reprovisioning_refuses_tampering(stage, materialise, mounts, kits, stage_map, planted):
    if planted == "lane-dir":
        (stage.lane / "feedback").rmdir()
        (stage.lane / "feedback").symlink_to(Path.home())
    elif planted == "brief":
        (stage.lane / "TEAM-BRIEF.md").unlink()
        (stage.lane / "TEAM-BRIEF.md").symlink_to(stage_map)
    elif planted == "cfg-mountpoint":
        (stage.home / ".t8").symlink_to(stage.lane)
    else:
        stage.data.chmod(0o755)
        stage.data_bind.chmod(0o755)
        (stage.data_bind / "extra.bin").write_bytes(b"x")
    with pytest.raises((workspace.WorkspaceError, jail.JailError)):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert stage_map.read_text().count(stage.token) == 1


def test_a_kit_that_names_the_team_is_refused(monkeypatch, mounts, stage_map, tmp_path_factory):
    """Provisioning checks what it writes itself: a kit whose docs name the team never lands in
    that team's stage (the stage is removed, the map never written)."""

    root = tmp_path_factory.mktemp("ws-named-kit")
    named = _reference(root, "kit", playbook=f"# Playbook\n\nExample: {TEAM} submits early.\n")
    monkeypatch.setattr(kit_build, "materialise", FakeMaterialise(named))
    with pytest.raises(workspace.WorkspaceError, match="names the team"):
        _provision(mount=mounts[0], kit=named, stage_map=stage_map)
    assert not stage_map.exists() and list(jail.STAGE_ROOT.iterdir()) == []
    stage = _provision(OTHER, mount=mounts[0], kit=named, stage_map=stage_map)  # names no one else
    assert stage.team == OTHER


def test_a_kit_that_differs_from_the_reference_is_refused(materialise, mounts, kits, stage_map):
    materialise.kit = kits[1]  # what HEAD builds is not the reference kit
    with pytest.raises(workspace.WorkspaceError, match="files, modules or policy differ"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert not stage_map.exists()
    assert list(jail.STAGE_ROOT.iterdir()) == []  # the half-built stage is removed


def test_provision_never_passes_materialise_an_allow_flag(stage, materialise):
    ((dest, args, kwargs),) = materialise.calls
    assert (args, kwargs) == ((), {})
    assert dest.parent == stage.root and dest.name.startswith(".kit.repair-")  # built aside
    assert not dest.exists()  # renamed into place once it verified


def test_provision_surfaces_materialises_refusal(monkeypatch, mounts, kits, stage_map, tmp_path):
    """The real, strict ``materialise``: no generated docs, so it refuses -- and provision lets
    that refusal through, leaving neither a stage nor a map entry behind."""

    # materialise reads the default docs relative to the checkout src belongs to (549fd5da), so
    # the missing directory must sit under the repository root.
    missing = kit_build.REPO_ROOT / f"no-docs-{tmp_path.name}"
    assert not missing.exists()
    monkeypatch.setattr(kit_build, "DEFAULT_DOCS", missing)
    with pytest.raises(kit_build.KitBuildError, match="docs"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert not stage_map.exists()
    assert list(jail.STAGE_ROOT.iterdir()) == []


def test_provision_lets_a_dirty_tree_refusal_through(monkeypatch, mounts, kits, stage_map):
    def refuse(dest, *args, **kwargs):
        raise kit_build.KitBuildError("the kit's sources have uncommitted changes: x.py")

    monkeypatch.setattr(kit_build, "materialise", refuse)
    with pytest.raises(kit_build.KitBuildError, match="uncommitted"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert not stage_map.exists() and list(jail.STAGE_ROOT.iterdir()) == []


def test_write_cfg_gets_the_jail_specs_stage(monkeypatch, materialise, mounts, kits, stage_map):
    seen: list[dict] = []
    real = runtime.write_cfg

    def spy(directory, policy, **kwargs):
        seen.append(dict(kwargs, directory=Path(directory)))
        return real(directory, policy, **kwargs)

    monkeypatch.setattr(runtime, "write_cfg", spy)
    stage = _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    spec = workspace.jail_spec(stage, cpus=_cpus())
    assert [call["stage"] for call in seen] == [spec.stage]
    assert seen[0]["directory"] == stage.cfg
    assert seen[0]["settings"] == workspace.team_settings()
    _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert len(seen) == 1  # the same bytes are never written again


# --------------------------------------------------------------------------------------------------
# what provisioning refuses


def test_unknown_teams_and_mixed_maps_are_refused(materialise, mounts, kits, stage_map, organizer):
    with pytest.raises(workspace.WorkspaceError, match="policy"):
        _provision("team-99", mount=mounts[0], kit=kits[0], stage_map=stage_map)
    with pytest.raises(workspace.WorkspaceError, match="rehearsal"):
        _provision(CANARY, mount=mounts[0], kit=kits[0], stage_map=stage_map)
    with pytest.raises(workspace.WorkspaceError, match="canary"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map, rehearsal=True)
    _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    with pytest.raises(workspace.WorkspaceError, match="rehearsal"):
        _provision(CANARY, mount=mounts[0], kit=kits[0], stage_map=stage_map, rehearsal=True)
    rehearsal_map = organizer / "rehearsal.json"
    _provision(CANARY, mount=mounts[0], kit=kits[0], stage_map=rehearsal_map, rehearsal=True)
    with pytest.raises(workspace.WorkspaceError, match="rehearsal"):
        _provision(OTHER, mount=mounts[0], kit=kits[0], stage_map=rehearsal_map)


@pytest.mark.parametrize("damage", ["extra-file", "changed-byte"])
def test_a_damaged_mount_is_refused_on_its_copy(
    materialise, mounts, kits, stage_map, tmp_path, damage
):
    """The manifest alone is read from the organizer's mount; every file is verified on the
    stage's copy before it moves into place, so damage under an intact manifest is refused."""

    damaged = tmp_path / "copies" / mounts[0].name
    shutil.copytree(mounts[0], damaged)
    damaged.chmod(0o755)
    if damage == "extra-file":
        (damaged / "notes.txt").write_text("not in the manifest\n")
    else:
        target = damaged / "hours.npy"
        target.chmod(0o644)
        data = bytearray(target.read_bytes())
        data[-1] ^= 0xFF
        target.write_bytes(bytes(data))
    with pytest.raises(workspace.WorkspaceError, match="not the IS mount"):
        _provision(mount=damaged, kit=kits[0], stage_map=stage_map)
    assert not stage_map.exists() and list(jail.STAGE_ROOT.iterdir()) == []


def test_a_generation_is_never_provisioned(
    materialise, mounts, kits, stage_map, generation, tmp_path
):
    """The full generation holds the sealed holdout: never a team's data, whatever its name."""

    with pytest.raises(workspace.WorkspaceError, match="is-<id>"):
        _provision(mount=generation, kit=kits[0], stage_map=stage_map)
    disguised = tmp_path / "copies" / f"is-{generation.name}"
    shutil.copytree(generation, disguised)
    with pytest.raises(workspace.WorkspaceError, match="not an IS mount"):
        _provision(mount=disguised, kit=kits[0], stage_map=stage_map)
    renamed = tmp_path / "copies" / f"is-{'0' * 64}"
    shutil.copytree(mounts[0], renamed)
    with pytest.raises(workspace.WorkspaceError, match="named after"):
        _provision(mount=renamed, kit=kits[0], stage_map=stage_map)
    assert not stage_map.exists() and not jail.STAGE_ROOT.exists()


def test_mount_refusal_names_a_late_cut_and_a_foreign_policy(mounts):
    manifest, _ = store.read_manifest(mounts[0])
    assert workspace.mount_refusal(manifest, POLICY) is None
    late = dict(manifest, cut="2024-04-01T01:00:00.000000Z", end="2024-04-01T01:00:00.000000Z")
    assert "holdout" in workspace.mount_refusal(late, POLICY)
    end_only = dict(manifest, end="2024-04-08T00:00:00.000000Z")
    assert "holdout" in workspace.mount_refusal(end_only, POLICY)
    assert "policy" in workspace.mount_refusal(dict(manifest, policy_sha256="0" * 64), POLICY)
    assert "not an IS mount" in workspace.mount_refusal(dict(manifest, kind="generation"), POLICY)


def test_the_reference_kit_must_run_the_policy(kits):
    workspace.reference_kit(kits[0], POLICY)
    workspace.reference_kit(kits[0] / kit_build.MANIFEST, POLICY)  # the manifest path works too
    other = dataclasses.replace(POLICY, edition="top40-v8-other")
    with pytest.raises(workspace.WorkspaceError, match="policy"):
        workspace.reference_kit(kits[0], other)


@pytest.mark.parametrize(
    "source",
    [
        {"commit": REFERENCE_COMMIT, "dirty": ("src/crypto_trade/tournament/v8/kit.py",)},
        {"commit": None},
    ],
)
def test_the_reference_kit_must_come_from_a_clean_commit(kits, tmp_path, source):
    """Content comparison ignores ``source``, so a reference built with ``allow_dirty`` (or
    outside git) is refused on its own account: only committed bytes reach a team."""

    dirty = tmp_path / "kit"
    shutil.copytree(kits[0], dirty)
    _restamp(dirty, **source)
    with pytest.raises(workspace.WorkspaceError, match="clean commit"):
        workspace.reference_kit(dirty, POLICY)


def test_the_reference_kit_must_hold_the_generated_docs(tmp_path):
    bare = tmp_path / "kit"
    kit_build.materialise(
        bare, docs=tmp_path / "no-docs", allow_missing_docs=True, allow_dirty=True
    )
    _restamp(bare, commit=REFERENCE_COMMIT)
    with pytest.raises(workspace.WorkspaceError, match="generated docs"):
        workspace.reference_kit(bare, POLICY)


def test_the_stage_map_is_private_and_outside_the_stage_root(materialise, mounts, kits, fake_home):
    inside = jail.STAGE_ROOT / "stage-map.json"
    with pytest.raises(workspace.WorkspaceError, match="outside"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=inside)
    shared = fake_home / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(workspace.WorkspaceError, match="writable"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=shared / "map.json")
    fresh = fake_home / "new-private-dir" / "map.json"
    _provision(mount=mounts[0], kit=kits[0], stage_map=fresh)
    assert _mode(fresh) == 0o600 and _mode(fresh.parent) == 0o700


@pytest.mark.parametrize(
    ("body", "mode", "match"),
    [
        ("{", 0o600, "JSON"),
        ('["a list"]', 0o600, "object"),
        (json.dumps({"a" * 32: TEAM}), 0o644, "0600"),
        (json.dumps({"a" * 32: TEAM, "b" * 32: TEAM}), 0o600, "more than once"),
        (json.dumps({"A" * 32: TEAM}), 0o600, "token"),
        (json.dumps({"a" * 32: "Team 7"}), 0o600, "team"),
    ],
)
def test_a_bad_stage_map_is_refused_and_never_overwritten(
    materialise, mounts, kits, stage_map, body, mode, match
):
    stage_map.write_text(body)
    stage_map.chmod(mode)
    with pytest.raises(workspace.WorkspaceError, match=match):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert stage_map.read_text() == body
    assert not jail.STAGE_ROOT.exists() or list(jail.STAGE_ROOT.iterdir()) == []


def test_team_stage_refuses_an_inconsistent_value(stage):
    for token in ("not-a-token", "F" * 32, "f" * 31, TEAM):  # each with a root named after it
        with pytest.raises(ValueError, match="token"):
            dataclasses.replace(stage, token=token, root=stage.root.parent / token)
    with pytest.raises(ValueError, match="root"):
        dataclasses.replace(stage, root=stage.root.parent / ("f" * 32))
    with pytest.raises(ValueError, match="root"):
        dataclasses.replace(stage, root=Path(stage.token))  # relative
    with pytest.raises(ValueError):
        dataclasses.replace(stage, mount_id="abc")
    with pytest.raises(ValueError):
        dataclasses.replace(stage, team="Team 7")


# --------------------------------------------------------------------------------------------------
# canaries


def test_plant_canaries_writes_nonces_into_organizer_dirs_only(stage, organizer, fake_home):
    other = fake_home / "witness-out"
    other.mkdir(mode=0o700)
    canaries = workspace.plant_canaries(stage, [organizer, other])
    assert len(canaries) == 2
    assert {Path(path).parent for path in canaries} == {organizer.resolve(), other.resolve()}
    for path, nonce in canaries.items():
        path = Path(path)
        assert path.name.startswith(workspace.CANARY_PREFIX)
        assert path.read_text() == nonce + "\n"
        assert nonce.startswith(workspace.CANARY_PREFIX) and len(nonce) > 32
        assert _mode(path) == 0o600
        assert not path.resolve().is_relative_to(jail.STAGE_ROOT.resolve())
    assert len(set(canaries.values())) == 2
    workspace.remove_canaries(canaries)
    assert not any(Path(path).exists() for path in canaries)


def test_plant_canaries_refuses_the_stage_the_stage_root_and_the_secrets(stage, organizer):
    secrets_dir = jail.SECRETS
    secrets_dir.mkdir(mode=0o700)
    (jail.STAGE_ROOT / "bin").mkdir()
    link = organizer.parent / "link-to-organizer"
    link.symlink_to(organizer)
    for refused in (
        stage.lane,
        stage.root,
        jail.STAGE_ROOT,
        jail.STAGE_ROOT / "bin",
        secrets_dir,
        organizer / "missing",
        link,
    ):
        with pytest.raises(workspace.WorkspaceError):
            workspace.plant_canaries(stage, [organizer, refused])
    planted = [path for path in organizer.iterdir() if path.name.startswith("t8canary-")]
    assert planted == []  # refused before anything was planted
    assert list(secrets_dir.iterdir()) == []


def test_plant_canaries_refuses_the_stage_wherever_the_stage_root_points(
    stage, organizer, monkeypatch, tmp_path
):
    """The stage itself is refused on its own account, not only as part of ``STAGE_ROOT``."""

    monkeypatch.setattr(jail, "STAGE_ROOT", tmp_path / "another-stage-root")
    for refused in (stage.lane, stage.home, stage.root):
        with pytest.raises(workspace.WorkspaceError, match="inside the stage"):
            workspace.plant_canaries(stage, [refused])
    assert not any(path.name.startswith("t8canary-") for path in stage.lane.iterdir())


def test_remove_canaries_leaves_a_file_that_is_no_longer_the_canary(stage, organizer):
    canaries = workspace.plant_canaries(stage, [organizer])
    (path,) = canaries
    Path(path).write_text("something else\n")
    with pytest.raises(workspace.WorkspaceError, match="nonce"):
        workspace.remove_canaries(canaries)
    assert Path(path).read_text() == "something else\n"
    Path(path).unlink()
    workspace.remove_canaries(canaries)  # already gone: nothing to do


# --------------------------------------------------------------------------------------------------
# the map's lock, concurrency and orphans

HOLDER = """
import sys
from pathlib import Path

from crypto_trade.tournament.v8 import workspace

with workspace._locked(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.readline()
"""

DRIVER = """
import json
import os
import shutil
import sys
from pathlib import Path

from crypto_trade.tournament.v8 import kit_build, workspace
from crypto_trade.tournament.v8.policy import POLICY

team, mount, kit, stage_map, mode = sys.argv[1:6]


def copy(dest, *args, **kwargs):
    shutil.copytree(kit, dest)
    return kit_build.verify_kit(dest)


kit_build.materialise = copy
if mode == "crash":  # die the instant the map would be written: the stage is complete, unmapped
    real = workspace._replace_private

    def die(path, data):
        if Path(path) == Path(stage_map):
            os._exit(9)
        real(path, data)

    workspace._replace_private = die
if mode == "crash-adopt":  # HEAD moved; die after materialise, before the manifest is adopted

    def moved(dest, *args, **kwargs):
        shutil.copytree(kit, dest)
        path = Path(dest) / kit_build.MANIFEST
        manifest = json.loads(path.read_text())
        manifest["source"] = {"commit": "2" * 40, "dirty": []}
        manifest["kit_sha256"] = kit_build.kit_digest(manifest)
        Path(dest).chmod(0o755)
        path.chmod(0o644)
        path.write_text(json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=True) + "\\n")
        path.chmod(0o444)
        Path(dest).chmod(0o555)
        return kit_build.verify_kit(dest)

    kit_build.materialise = moved
    workspace._adopt_reference_manifest = lambda dest, reference: os._exit(9)
stage = workspace.provision(
    team, mount_root=Path(mount), kit_manifest=Path(kit), policy=POLICY, stage_map=Path(stage_map)
)
print(json.dumps({"team": stage.team, "token": stage.token}))
"""


def _child_env(home: Path) -> dict[str, str]:
    """The test's fake ``$HOME`` (hence its ``STAGE_ROOT`` and ``SECRETS``) for a child process;
    ``PYTHONPATH`` and the rest are inherited."""

    env = dict(os.environ, HOME=str(home))
    env.pop(jail.SECRETS_ENV, None)
    return env


def _driver(tmp_path: Path, home: Path, team: str, mount: Path, kit: Path, stage_map: Path, mode):
    script = tmp_path / "provision_driver.py"
    if not script.exists():
        script.write_text(DRIVER)
    return subprocess.Popen(  # noqa: S603
        [sys.executable, str(script), team, str(mount), str(kit), str(stage_map), mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(home),
    )


def _lock_waiters(lock: Path, pid: int) -> list[str]:
    """``/proc/locks`` lines of processes blocked (``->``) on ``lock``'s flock, for ``pid``."""

    info = lock.stat()
    key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino} "
    lines = Path("/proc/locks").read_text().splitlines()
    return [line for line in lines if "->" in line and key in line and f" {pid} " in line]


def test_provision_waits_for_the_map_lock(materialise, mounts, kits, stage_map, fake_home):
    """Another process holds the map's lock: provisioning blocks on that flock -- seen in
    /proc/locks, not guessed from timing -- builds nothing meanwhile, and finishes only after the
    holder lets go."""

    holder = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HOLDER, str(stage_map)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=_child_env(fake_home),
    )
    result: dict[str, object] = {}

    def run() -> None:
        try:
            result["stage"] = _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
        except BaseException as error:  # noqa: BLE001 - reported by the assertion below
            result["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        lock = stage_map.with_name(f".{stage_map.name}.lock")
        thread.start()
        deadline = time.monotonic() + 120
        while thread.is_alive() and not _lock_waiters(lock, os.getpid()):
            assert time.monotonic() < deadline, "provision neither finished nor waited"
            time.sleep(0.02)
        assert _lock_waiters(lock, os.getpid()), f"provision did not wait for the lock: {result}"
        assert thread.is_alive() and not stage_map.exists()
        assert list(jail.STAGE_ROOT.iterdir()) == []  # nothing is built before the lock is held
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=60)
    thread.join(timeout=300)
    assert not thread.is_alive() and "error" not in result, result
    assert json.loads(stage_map.read_text()) == {result["stage"].token: TEAM}


def test_concurrent_provisioners_end_in_one_coherent_map(
    mounts, kits, stage_map, fake_home, tmp_path
):
    """Three teams and a duplicate of one, provisioned by four processes at once: one map, one
    token per team (the duplicate gets the same), one stage per token, no orphan."""

    teams = ["team-01", "team-02", "team-03", "team-01"]
    children = [
        _driver(tmp_path, fake_home, team, mounts[0], kits[0], stage_map, "-") for team in teams
    ]
    results = []
    for child in children:
        out, err = child.communicate(timeout=600)
        assert child.returncode == 0, err
        results.append(json.loads(out.strip().splitlines()[-1]))
    mapping = json.loads(stage_map.read_text())
    assert sorted(mapping.values()) == ["team-01", "team-02", "team-03"]
    for result in results:
        assert mapping[result["token"]] == result["team"]
    assert results[0]["token"] == results[3]["token"]
    assert sorted(os.listdir(jail.STAGE_ROOT)) == sorted(mapping)
    assert workspace.find_orphans([stage_map]) == []
    assert _mode(stage_map) == 0o600
    stages = workspace.load_stages(stage_map)
    assert {stage.token for stage in stages.values()} == set(mapping)


def test_a_crash_leaves_an_orphan_that_find_orphans_reports_and_keeps(
    materialise, mounts, kits, stage_map, organizer, fake_home, tmp_path
):
    stage = _provision(OTHER, mount=mounts[0], kit=kits[0], stage_map=stage_map)
    child = _driver(tmp_path, fake_home, TEAM, mounts[0], kits[0], stage_map, "crash")
    _, err = child.communicate(timeout=600)
    assert child.returncode == 9, err
    assert json.loads(stage_map.read_text()) == {stage.token: OTHER}  # the crash wrote no entry
    (orphan,) = [path for path in jail.STAGE_ROOT.iterdir() if path.name != stage.token]
    (jail.STAGE_ROOT / "bin").mkdir()  # the shared toolchain is never an orphan
    assert workspace.find_orphans([stage_map]) == [orphan]
    rehearsal_map = organizer / "rehearsal.json"
    canary = _provision(
        CANARY, mount=mounts[0], kit=kits[0], stage_map=rehearsal_map, rehearsal=True
    )
    assert workspace.find_orphans([stage_map]) == sorted([orphan, canary.root])  # map left out
    assert workspace.find_orphans([stage_map, rehearsal_map]) == [orphan]
    again = _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)  # a fresh token
    assert again.token != orphan.name
    assert workspace.find_orphans([stage_map, rehearsal_map]) == [orphan]
    assert orphan.is_dir()  # reported, never removed
    with pytest.raises(workspace.WorkspaceError, match="no stage map"):
        workspace.find_orphans([organizer / "absent.json"])


def test_a_crash_between_materialise_and_adoption_never_wedges_the_stage(
    stage, materialise, mounts, kits, stage_map, fake_home, tmp_path
):
    """Polish (Task 28): a kit repair after HEAD moved dies between materialise and adoption (a
    real os._exit in a child). The kit was built aside, so no kit carrying HEAD's manifest sits in
    the stage: the next provisioning repairs it, removes the leftover, and the stage holds the
    reference kit byte for byte."""

    workspace._remove_tree(stage.kit)
    child = _driver(tmp_path, fake_home, TEAM, mounts[0], kits[0], stage_map, "crash-adopt")
    _, err = child.communicate(timeout=600)
    assert child.returncode == 9, err
    assert not os.path.lexists(stage.kit)  # nothing half-adopted in place
    (leftover,) = [p for p in stage.root.iterdir() if p.name.startswith(".kit.repair-")]
    materialise.commit = MOVED_COMMIT
    assert _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map) == stage
    assert kit_build.verify_kit(stage.kit).kit_sha256 == kit_build.verify_kit(kits[0]).kit_sha256
    assert _tree(stage.kit) == _tree(kits[0])
    assert not leftover.exists()
    assert not [p for p in stage.root.iterdir() if p.name.startswith(".kit.repair-")]
    # a repair whose kit is refused leaves nothing aside either, and no kit in place
    workspace._remove_tree(stage.kit)
    materialise.kit = kits[1]
    with pytest.raises(workspace.WorkspaceError, match="files, modules or policy differ"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert not os.path.lexists(stage.kit)
    assert not [p for p in stage.root.iterdir() if p.name.startswith(".kit.repair-")]


def test_find_orphans_refuses_while_a_provisioner_is_active(stage, stage_map, organizer, fake_home):
    """Polish (Task 28): a provisioner holding a map's lock (another process) means a stage may
    exist before its map entry: find_orphans refuses rather than report it, and runs once the
    lock is free. A provisioner on a map not passed does not stop it."""

    other_map = organizer / "rehearsal.json"
    other_map.write_text("{}")
    other_map.chmod(0o600)
    for held, refused in ((stage_map, True), (organizer / "elsewhere.json", False)):
        holder = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", HOLDER, str(held)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=_child_env(fake_home),
        )
        try:
            assert holder.stdout.readline().strip() == "held"
            if refused:
                with pytest.raises(workspace.WorkspaceError, match="provisioner is active"):
                    workspace.find_orphans([other_map, stage_map])
            else:
                assert workspace.find_orphans([stage_map, other_map]) == []
        finally:
            holder.stdin.write("\n")
            holder.stdin.flush()
            holder.wait(timeout=60)
    assert workspace.find_orphans([stage_map, other_map]) == []
    with workspace._locked(stage_map):  # the scan releases every lock it took
        pass


def test_a_concurrently_created_map_directory_is_no_error(fake_home, monkeypatch):
    target = fake_home / "racing" / "map.json"
    real_mkdir = Path.mkdir

    def racing(self, mode=0o777, parents=False, exist_ok=False):
        real_mkdir(self, mode=0o700, parents=parents, exist_ok=True)  # another provisioner won
        if not exist_ok:
            raise FileExistsError(str(self))

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", racing)
        workspace._ensure_map_dir(target)
    assert target.parent.is_dir() and _mode(target.parent) == 0o700


# --------------------------------------------------------------------------------------------------
# one kit, one mount, one cfg


def test_every_stage_of_a_map_holds_one_kit_and_one_mount(
    stage, materialise, mounts, kits, stage_map
):
    with pytest.raises(workspace.WorkspaceError, match="one kit on one mount"):
        _provision(OTHER, mount=mounts[1], kit=kits[0], stage_map=stage_map)
    materialise.kit = kits[1]
    with pytest.raises(workspace.WorkspaceError, match="one kit on one mount"):
        _provision(OTHER, mount=mounts[0], kit=kits[1], stage_map=stage_map)
    assert json.loads(stage_map.read_text()) == {stage.token: TEAM}
    assert sorted(os.listdir(jail.STAGE_ROOT)) == [stage.token]
    assert len(materialise.calls) == 1  # refused before anything was built


def test_a_kit_rebuilt_after_head_moved_is_the_reference_byte_for_byte(
    stage, materialise, mounts, kits, stage_map
):
    """HEAD moved on without touching the kit: materialise records another commit, so another
    kit_sha256, for the same files. The stage still holds the reference kit, byte for byte --
    for a repaired kit and for a new stage alike."""

    reference = kit_build.verify_kit(kits[0]).kit_sha256
    materialise.commit = MOVED_COMMIT
    workspace._remove_tree(stage.kit)
    assert _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map) == stage
    other = _provision(OTHER, mount=mounts[0], kit=kits[0], stage_map=stage_map)
    for kit in (stage.kit, other.kit):
        assert kit_build.verify_kit(kit).kit_sha256 == reference
        assert _tree(kit) == _tree(kits[0])
    assert len(materialise.calls) == 3


def test_the_team_brief_is_mount_agnostic(stage, materialise, mounts, kits, organizer):
    other = _provision(OTHER, mount=mounts[1], kit=kits[0], stage_map=organizer / "other.json")
    brief = (stage.lane / "TEAM-BRIEF.md").read_text()
    assert brief == (other.lane / "TEAM-BRIEF.md").read_text() == workspace.team_brief()
    assert stage.mount_id not in brief and other.mount_id not in brief
    assert not re.search(r"[0-9a-f]{16}", brief)  # no id of any kind
    assert "/work/data" in brief and "`t8 data`" in brief
    assert max(len(line) for line in brief.splitlines()) <= 100


def test_cfg_bodies_are_what_write_cfg_writes(stage):
    assert {name: (stage.cfg / name).read_bytes() for name in runtime.CFG_FILES} == (
        workspace.cfg_bodies(POLICY)
    )


def test_a_cfg_that_differs_is_refused_unless_replace_cfg(
    stage, materialise, mounts, kits, stage_map, monkeypatch
):
    """The repository's settings changed after provisioning: re-provisioning refuses to change
    what the next session loads, unless the caller replaces the cfg on purpose."""

    before = _tree(stage.root)
    changed = dict(workspace.team_settings(), changedInRepo=True)
    monkeypatch.setattr(workspace, "team_settings", lambda: changed)
    with pytest.raises(workspace.WorkspaceError, match="replace_cfg"):
        _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert _tree(stage.root) == before
    workspace.provision(
        TEAM,
        mount_root=mounts[0],
        kit_manifest=kits[0],
        policy=POLICY,
        stage_map=stage_map,
        replace_cfg=True,
    )
    assert json.loads((stage.cfg / "settings.json").read_text()) == changed
    assert _mode(stage.cfg) == 0o555 and _mode(stage.cfg / "settings.json") == 0o444
    manifest = json.loads(stage.manifest.read_text())
    digest = hashlib.sha256((stage.cfg / "settings.json").read_bytes()).hexdigest()
    assert manifest["cfg"]["settings.json"] == digest


def test_a_cfg_left_writable_is_rewritten_with_the_same_bytes(
    stage, materialise, mounts, kits, stage_map
):
    before = _tree(stage.root)
    stage.cfg.chmod(0o755)
    (stage.cfg / "agents.json").chmod(0o644)
    _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert _tree(stage.root) == before  # modes restored, the bytes unchanged
    stage.cfg.chmod(0o755)
    (stage.cfg / "settings.json").unlink()  # a lost file is restored too
    stage.cfg.chmod(0o555)
    _provision(mount=mounts[0], kit=kits[0], stage_map=stage_map)
    assert _tree(stage.root) == before


# --------------------------------------------------------------------------------------------------
# the real jail around /bin/sh (no model)

_HAVE_JAIL = all(shutil.which(name) for name in ("systemd-run", "bwrap", "taskset")) and (
    subprocess.run(  # noqa: S603
        ["systemctl", "--user", "show-environment"], capture_output=True, check=False
    ).returncode
    == 0
)


@pytest.mark.skipif(not _HAVE_JAIL, reason="systemd-run --user, bwrap or taskset missing")
def test_a_provisioned_stage_in_the_real_jail(stage, organizer, stage_map, mounts):
    cli, venv = _toolchain(jail.STAGE_ROOT)
    canaries = workspace.plant_canaries(stage, [organizer])
    (canary,) = canaries
    mount = stage.data_target
    script = "; ".join(
        [
            "echo data=$(ls -A /work/data)",
            f"test -f {mount}/manifest.json && echo manifest=present",
            f"touch {mount}/x 2>/dev/null && echo data=rw || echo data=ro",
            "test -x /work/kit/bin/t8 && echo t8=present",
            "touch /work/kit/x 2>/dev/null && echo kit=rw || echo kit=ro",
            "echo lane=$(ls -A /work/lane | sort | tr '\\n' ,)",
            "touch /work/lane/ok && echo lane=rw",
            "test -f /home/team/.t8/settings.json && test -f /home/team/.t8/agents.json"
            " && echo cfg=present",
            "touch /home/team/.t8/x 2>/dev/null && echo cfg=rw || echo cfg=ro",
            "touch /clock/x 2>/dev/null && echo clock=rw || echo clock=ro",
            "touch /home/team/ok && echo home=rw",
            f"cat {canary} >/dev/null 2>&1 && echo canary=readable || echo canary=absent",
            f"test -e {stage_map} && echo map=visible || echo map=absent",
            f"test -e {stage.root} && echo stage=visible || echo stage=absent",
            f"test -e {mounts[0]} && echo source=visible || echo source=absent",
        ]
    )
    spec = workspace.jail_spec(stage, cpus=_cpus())
    try:
        completed = jail.run_in_jail(
            spec, ["/bin/sh", "-c", script], cli=cli, venv=venv, timeout=60
        )
    finally:
        workspace.remove_canaries(canaries)
    assert completed.returncode == 0, completed.stderr
    out = completed.stdout.splitlines()
    assert f"data=is-{stage.mount_id}" in out  # exactly one child: what the kit looks for
    assert "manifest=present" in out and "data=ro" in out
    assert "t8=present" in out and "kit=ro" in out
    expected_lane = ",".join(sorted([*LANE_DIRS, "TEAM-BRIEF.md"])) + ","
    assert f"lane={expected_lane}" in out and "lane=rw" in out
    assert "cfg=present" in out and "cfg=ro" in out
    assert "clock=ro" in out and "home=rw" in out
    assert "canary=absent" in out and "map=absent" in out
    assert "stage=absent" in out and "source=absent" in out
    assert (stage.lane / "ok").exists() and (stage.home / "ok").exists()
