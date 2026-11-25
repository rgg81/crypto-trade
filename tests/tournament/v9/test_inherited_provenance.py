"""Ruling R-REBUILD-PROVENANCE (gaps fix round 3, N2): a rebuilt generation's build manifest.

A data or policy amendment rebinds the generation; ``top40v9_activate.py amend`` takes it only
with a build manifest beside it naming the commit it was built from, a commit in this branch that
holds the policy in force (``provenance.provenance_problems``). Here on a tiny git checkout of
its own (a ``policy.py`` that moves between commits) and copies of the fixture generation; the
amend path itself is tested in ``test_v9_amendment.py`` (in process and through the CLIs).
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest
from tests.tournament.v9_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v9 import build_chain, oi_scope, provenance
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256

OTHER = dataclasses.replace(
    POLICY, scoring=dataclasses.replace(POLICY.scoring, divergence_sharpe=2.5)
)


@pytest.fixture(autouse=True)
def isolate_git_and_stage_provenance_from_oi_coverage(monkeypatch):
    # These units exercise temp Git branches, stage chains and source identities. Actual
    # local-archive OI receipts and the missing-proof refusal are tested in test_oi_scope.
    # Keep this explicit component seam so missing OI cannot hide their original branches.
    monkeypatch.setattr(oi_scope, "metadata_problems", lambda *args, **kwargs: [])


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path) -> Path:
    """A checkout holding the build code: the v9 package's ``policy.py`` and another module, and
    the build script, committed once."""

    root = tmp_path / "repo"
    package = root / provenance.POLICY_FILE.parent
    package.mkdir(parents=True)
    (package / "policy.py").write_text("POLICY = 'the policy before the fix'\n")
    (package / "snapshot.py").write_text("STAMP = 1\n")
    (root / provenance.BUILD_SCRIPT).parent.mkdir(parents=True)
    (root / provenance.BUILD_SCRIPT).write_text("print('build')\n")
    (root / "uv.lock").write_text("version = 1\n")
    (root / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    git(root, "init", "-q", "-b", "main")
    commit(root, "the build code")
    return root


def generation(tmp_path: Path, name: str) -> Path:
    """A fresh copy of the fixture generation (a build manifest is written once beside it)."""

    return make_fixture_store(tmp_path / name)


def git_and_manifest_problems(generation: Path, **kwargs) -> list[str]:
    # These legacy unit cases isolate Git/manifest constraints. Their manually written stamp
    # intentionally lacks a stage chain and can NEVER qualify a production generation.
    # Complete executed-chain qualification and tampering are exercised in test_v9_build_chain.
    return [
        problem
        for problem in provenance.provenance_problems(generation, **kwargs)
        if problem != "stage provenance: missing complete stage chain"
    ]


def executed_fixture_chain(repo: Path, gen: Path) -> Path:
    chain = build_chain.BuildChain(gen.with_suffix(".chain.jsonl"), repo=repo)
    previous = repo / "uv.lock"
    for name in build_chain.STAGES:
        output = gen if name == "snapshot" else gen.parent / (gen.name + "-" + name)

        def execute(output=output, name=name):
            if name != "snapshot":
                output.write_text("executed fixture stage " + name)
            # The fixture snapshot is made by make_fixture_store, never used as real data.
            return 0

        chain.run_stage(
            name,
            [previous],
            [output],
            execute,
            parameters={
                "argv": ["fixture", name],
                "effective": {"fixture": True},
                "plan_sha256": build_chain.digest("fixture plan"),
            },
        )
        previous = output
    return chain.path


def test_no_build_manifest_no_provenance(tmp_path, repo) -> None:
    gen = generation(tmp_path, "g")
    (problem,) = provenance.provenance_problems(gen, repo=repo)
    assert f"{gen.name} has no build manifest" in problem and "R-REBUILD-PROVENANCE" in problem


def test_the_commit_must_hold_the_policy_in_force(tmp_path, repo) -> None:
    before = git(repo, "rev-parse", "HEAD")
    old = generation(tmp_path, "old")
    provenance.write_build_manifest(old, commit=before)
    assert provenance.provenance_problems(old, repo=repo) == [
        "stage provenance: missing complete stage chain",
    ]
    assert git_and_manifest_problems(old, repo=repo) == []
    # the policy fix lands: a generation built before it no longer holds
    (repo / provenance.POLICY_FILE).write_text("POLICY = 'the fixed policy'\n")
    fixed = commit(repo, "the policy fix")
    policy, code = git_and_manifest_problems(old, repo=repo)
    assert f"the build commit {before[:12]} does not contain the policy in force" in policy
    assert "rebuild at or after the policy change" in policy
    assert code == (
        f"the build code changed since the build commit {before[:12]} -- "
        f"{provenance.POLICY_FILE.as_posix()}: rebuild the generation at HEAD"
    )
    # built at the fix: it holds, and still holds after a change outside the build code
    new = generation(tmp_path, "new")
    provenance.write_build_manifest(new, commit=fixed)
    assert git_and_manifest_problems(new, repo=repo) == []
    (repo / "NOTES.md").write_text("not build code\n")
    commit(repo, "a change outside the build code")
    assert git_and_manifest_problems(new, repo=repo) == []
    # gaps fix round 4, R4: a builder fix after the build (no policy change) -- rebuild at HEAD
    package = provenance.POLICY_FILE.parent
    (repo / package / "snapshot.py").write_text("STAMP = 2\n")
    (repo / provenance.BUILD_SCRIPT).write_text("print('build, fixed')\n")
    commit(repo, "a builder fix, not to the policy")
    (problem,) = git_and_manifest_problems(new, repo=repo)
    assert f"the build code changed since the build commit {fixed[:12]}" in problem
    assert f"{provenance.BUILD_SCRIPT.as_posix()}, {(package / 'snapshot.py').as_posix()}" in (
        problem
    )
    # the git checks are skipped only when asked (a scratch tree that is no checkout: tests)
    assert git_and_manifest_problems(old, repo=repo, check_commit=False) == []


def test_the_commit_must_be_in_this_branch(tmp_path, repo) -> None:
    base = git(repo, "rev-parse", "HEAD")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    side = git(repo, "commit-tree", tree, "-p", base, "-m", "a side commit, never merged")
    gen = generation(tmp_path, "side")
    provenance.write_build_manifest(gen, commit=side)
    (problem,) = git_and_manifest_problems(gen, repo=repo)
    assert f"the build commit {side[:12]} is not in this branch" in problem
    unknown = generation(tmp_path, "unknown")
    provenance.write_build_manifest(unknown, commit="0" * 40)
    (problem,) = git_and_manifest_problems(unknown, repo=repo)
    assert f"the build commit {'0' * 12} is not in this repository" in problem


def test_the_manifest_the_generation_and_the_policy_agree(tmp_path, repo) -> None:
    gen = generation(tmp_path, "g")
    provenance.write_build_manifest(gen, commit=git(repo, "rev-parse", "HEAD"))
    (problem,) = git_and_manifest_problems(gen, policy=OTHER, repo=repo)
    assert "do not agree on the policy" in problem
    # a build manifest claiming the policy in force for a generation stamped with another
    path = provenance.manifest_path(gen)
    body = json.loads(path.read_text())
    path.chmod(0o644)
    path.write_text(json.dumps({**body, "policy_sha256": policy_sha256(OTHER)}))
    (problem,) = git_and_manifest_problems(gen, policy=OTHER, repo=repo)
    assert "do not agree on the policy" in problem
    path.write_text(json.dumps(body))
    # a manifest naming another generation, or another policy than the generation's
    for field, problem in (
        ("generation_id", "the build manifest names another generation"),
        ("policy_sha256", "do not agree on the policy"),
    ):
        path.write_text(json.dumps({**body, field: "f" * 64}))
        found = git_and_manifest_problems(gen, repo=repo)
        assert len(found) == 1 and problem in found[0]
    path.write_text(json.dumps({**body, "extra": 1}))
    (found,) = git_and_manifest_problems(gen, repo=repo)
    assert "is not a top40-v9-build-v2 build manifest" in found
    path.write_text(json.dumps({**body, "commit": "HEAD"}))
    (found,) = git_and_manifest_problems(gen, repo=repo)
    assert "names no commit" in found
    path.write_text("{")
    (found,) = git_and_manifest_problems(gen, repo=repo)
    assert "does not read" in found


def test_a_generation_that_does_not_verify_has_no_provenance(tmp_path, repo) -> None:
    gen = generation(tmp_path, "g")
    provenance.write_build_manifest(gen, commit=git(repo, "rev-parse", "HEAD"))
    victim = next(path for path in sorted(gen.rglob("*")) if path.is_file() and path.suffix)
    victim.parent.chmod(0o755)
    victim.chmod(0o644)
    victim.write_bytes(victim.read_bytes() + b"\n")
    (problem,) = provenance.provenance_problems(gen, repo=repo)
    assert "does not verify" in problem


def test_the_build_manifest_is_written_once_for_a_generation_that_verifies(tmp_path) -> None:
    gen = generation(tmp_path, "g")
    with pytest.raises(provenance.ProvenanceError, match="40 lowercase hex"):
        provenance.write_build_manifest(gen, commit="HEAD")
    with pytest.raises(provenance.ProvenanceError, match="does not verify"):
        provenance.write_build_manifest(tmp_path / "nothing", commit="a" * 40)
    mount = make_fixture_mount(gen, "2021-03-08")  # verifies, but is no generation
    with pytest.raises(provenance.ProvenanceError, match="not a generation"):
        provenance.write_build_manifest(mount, commit="a" * 40)
    path = provenance.write_build_manifest(gen, commit="a" * 40, built_at="2026-10-06T00:00:00Z")
    assert path == gen.with_name(gen.name + ".build.json")
    assert path.stat().st_mode & 0o777 == 0o444
    assert json.loads(path.read_text()) == {
        "schema": provenance.SCHEMA,
        "generation_id": gen.name,
        "policy_sha256": provenance.read_build_manifest(gen)["policy_sha256"],
        "commit": "a" * 40,
        "built_at": "2026-10-06T00:00:00Z",
        "stage_chain": None,
    }
    with pytest.raises(provenance.ProvenanceError, match="written once"):
        provenance.write_build_manifest(gen, commit="b" * 40)


def test_record_build_names_the_clean_commit_and_refuses_a_dirty_build(tmp_path, repo) -> None:
    src = repo / "src"
    gen = generation(tmp_path, "g")
    path = provenance.record_build(gen, src=src, chain=executed_fixture_chain(repo, gen))
    assert provenance.read_build_manifest(gen)["commit"] == git(repo, "rev-parse", "HEAD")
    assert path == provenance.manifest_path(gen)
    assert provenance.provenance_problems(gen, repo=repo) == []
    # a build code change not committed: the commit would not name the bytes that ran
    snapshot = repo / provenance.POLICY_FILE.parent / "snapshot.py"
    saved = snapshot.read_bytes()

    def modified() -> None:
        snapshot.write_text("STAMP = 'dirty'\n")

    def untracked() -> None:
        (snapshot.parent / "lifecycle.py").write_text("STAMP = 'new'\n")

    def script() -> None:
        (repo / provenance.BUILD_SCRIPT).write_text("print('dirty')\n")

    def deleted() -> None:  # gaps fix round 4, R4: a tracked module gone from the tree
        snapshot.unlink()

    def staged() -> None:  # ... and a change staged, the tree as staged
        snapshot.write_text("STAMP = 'staged'\n")
        git(repo, "add", str(snapshot))

    for name, make, line in (
        ("modified", modified, " M src/"),
        ("untracked", untracked, "?? src/"),
        ("script", script, " M scripts/top40v9_build.py"),
        ("deleted", deleted, " D src/"),
        ("staged", staged, "M  src/"),
    ):
        make()
        other = generation(tmp_path, f"dirty-{name}")
        with pytest.raises(
            provenance.ProvenanceError, match="the build code is not committed"
        ) as refused:
            provenance.record_build(other, src=src)
        assert line in str(refused.value)
        assert not provenance.manifest_path(other).exists()
        git(repo, "reset", "-q", "--hard")  # the tiny checkout only
        git(repo, "clean", "-q", "-fd")
        assert snapshot.read_bytes() == saved
    # a file outside the build code may be dirty: it is not what a build runs
    (repo / "NOTES.md").write_text("draft\n")
    outside = generation(tmp_path, "outside")
    provenance.record_build(outside, src=src, chain=executed_fixture_chain(repo, outside))
    assert provenance.provenance_problems(outside, repo=repo) == []


def test_the_record_command(tmp_path, capsys) -> None:
    assert provenance.main(["record"]) == 2
    assert "usage" in capsys.readouterr().out
    assert provenance.main(["record", str(tmp_path / "nothing"), str(tmp_path / "chain")]) == 3
    assert "REFUSED" in capsys.readouterr().err
