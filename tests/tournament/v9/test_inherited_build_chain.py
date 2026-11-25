"""Executed receipt mechanics, independent of synthetic activation prerequisites."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from crypto_trade.tournament.v9 import build_chain, provenance


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def commit(repo: Path) -> None:
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@invalid",
        "commit",
        "-qm",
        "fixture",
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "src/input.py").write_text("VALUE = 1\n")
    (root / "uv.lock").write_text("version = 1\n")
    (root / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    (root / "scripts/top40v9_build.py").write_text("# synthetic builder\n")
    git(root, "init", "-q")
    commit(root)
    return root


def full_chain(repo: Path, tmp_path: Path) -> tuple[build_chain.BuildChain, Path]:
    chain = build_chain.BuildChain(tmp_path / "chain.jsonl", repo=repo)
    previous = repo / "src/input.py"
    for name in build_chain.STAGES:
        output = tmp_path / name

        def execute(output: Path = output, name: str = name) -> int:
            output.write_text("executed " + name)
            return 0

        chain.run_stage(
            name,
            [previous],
            [output],
            execute,
            parameters={
                "argv": ["synthetic", name],
                "effective": {"synthetic": True},
                "plan_sha256": build_chain.digest("one fixture plan"),
            },
        )
        previous = output
    return chain, previous


def test_complete_executed_chain_binds_frozen_identity_and_snapshot(repo, tmp_path):
    chain, generation = full_chain(repo, tmp_path)
    proof = build_chain.verify(chain.path, generation=generation, identity=chain.identity)
    assert proof["head"] == chain.entries[-1]["digest"]
    assert len(chain.entries) == len(build_chain.STAGES)


@pytest.mark.parametrize("relative", ["src/input.py", "uv.lock", "pyproject.toml"])
def test_committing_changed_build_input_cannot_continue_old_chain(repo, tmp_path, relative):
    chain = build_chain.BuildChain(tmp_path / "chain.jsonl", repo=repo)
    target = repo / relative
    target.write_text(target.read_text() + "\n# changed\n")
    commit(repo)
    with pytest.raises(build_chain.BuildChainError, match="identity changed"):
        chain.run_stage("bars_raw", [target], [tmp_path / "out"], lambda: 0)
    assert not chain.path.read_bytes()


def test_dirty_closure_cannot_start_a_build(repo, tmp_path):
    (repo / "src/uncommitted.py").write_text("VALUE = 2\n")
    with pytest.raises(build_chain.BuildChainError, match="must be committed"):
        build_chain.BuildChain(tmp_path / "chain.jsonl", repo=repo)


def test_failed_stage_grants_no_receipt(repo, tmp_path):
    chain = build_chain.BuildChain(tmp_path / "chain.jsonl", repo=repo)
    with pytest.raises(build_chain.BuildChainError, match="status 7"):
        chain.run_stage("bars_raw", [repo / "uv.lock"], [tmp_path / "out"], lambda: 7)
    assert not chain.entries and not chain.path.read_bytes()


def test_existing_snapshot_cannot_be_restamped_without_executed_chain(repo, tmp_path):
    with pytest.raises(provenance.ProvenanceError, match="complete executed stage chain"):
        provenance.record_build(tmp_path / "old-generation", src=repo / "src")


def test_snapshot_mutation_invalidates_complete_chain(repo, tmp_path):
    chain, generation = full_chain(repo, tmp_path)
    generation.write_text("changed after snapshot")
    with pytest.raises(build_chain.BuildChainError, match="actual bytes"):
        build_chain.verify(chain.path, generation=generation)


def test_stage_receipt_mutation_is_rejected(repo, tmp_path):
    chain, generation = full_chain(repo, tmp_path)
    entries = [json.loads(line) for line in chain.path.read_text().splitlines()]
    entries[3]["parameters"]["effective"]["forged"] = True
    chain.path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    with pytest.raises(build_chain.BuildChainError, match="stage or its frozen"):
        build_chain.verify(chain.path, generation=generation)


def test_partial_stage_chain_cannot_certify_a_generation(repo, tmp_path):
    chain = build_chain.BuildChain(tmp_path / "chain.jsonl", repo=repo)
    with pytest.raises(build_chain.BuildChainError, match="every data stage"):
        build_chain.verify(chain.path, generation=tmp_path / "old-generation")


def pipeline_plan(tmp_path):
    commands = (
        "bars",
        "lifecycle",
        "bars",
        "lifecycle",
        "funding",
        "lives",
        "universe",
        "events",
        "oi",
        "lives",
        "snapshot",
    )
    plan = []
    for stage, command in zip(build_chain.STAGES, commands, strict=True):
        argv = [command]
        if command in ("bars", "funding", "oi"):
            argv += ["--root", str(tmp_path / "raw"), "--out", str(tmp_path / "canonical")]
        else:
            argv += ["--canonical", str(tmp_path / "canonical")]
        if command in ("lifecycle", "events"):
            argv += ["--raw", str(tmp_path / "raw")]
        if command in ("bars", "funding", "oi", "universe", "snapshot"):
            argv += ["--end", "2026-09-28T00:00Z"]
        if command == "bars":
            argv += ["--no-oracle"]
        if stage == "bars_raw":
            argv += ["--no-settlements"]
        if command == "universe":
            argv += ["--no-v6"]
        if command == "snapshot":
            argv += ["--out", str(tmp_path / "generations")]
        plan.append({"stage": stage, "argv": argv})
    return plan


@pytest.mark.parametrize("index,flag", [(0, "--no-oracle"), (6, "--no-v6")])
def test_pipeline_refuses_implicit_external_comparison_inputs(tmp_path, index, flag):
    from scripts import top40v9_build as build

    plan = pipeline_plan(tmp_path)
    plan[index]["argv"].remove(flag)
    with pytest.raises(ValueError, match="explicit"):
        build.pipeline_steps(plan, None)


def test_pipeline_records_explicit_external_comparison_inputs(tmp_path):
    from scripts import top40v9_build as build

    plan = pipeline_plan(tmp_path)
    plan[0]["argv"].remove("--no-oracle")
    plan[0]["argv"] += ["--oracle", str(tmp_path / "oracle")]
    plan[6]["argv"].remove("--no-v6")
    plan[6]["argv"] += ["--v6", str(tmp_path / "membership")]
    steps = build.pipeline_steps(plan, None)
    assert tmp_path / "oracle" in steps[0].pipeline_inputs
    assert tmp_path / "membership" in steps[6].pipeline_inputs
