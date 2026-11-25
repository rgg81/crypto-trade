"""Real stage-chain receipts with typed CLI paths and inert temporary stage actions."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pytest
from tests.tournament.v9.test_inherited_build_chain import commit, git, pipeline_plan

from crypto_trade.tournament.v9 import build_chain, provenance


@pytest.fixture
def receipt_case(tmp_path, monkeypatch):
    from scripts import top40v9_build as build

    repo = tmp_path / "source-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "src/input.py").write_text("VALUE = 1\n")
    (repo / "uv.lock").write_text("version = 1\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "receipt-fixture"\n')
    (repo / "scripts/top40v9_build.py").write_text("# inert receipt fixture\n")
    git(repo, "init", "-q")
    commit(repo)
    work = tmp_path / "pipeline"
    raw = work / "raw"
    raw.mkdir(parents=True)
    inputs = {}
    for name in (
        "candidates",
        "notices",
        "adjudications",
        "pool",
        "archive",
        "catalog",
        "metadata-new",
        "metadata-old",
        "identity-review",
        "identity-approval",
        "inactive-review",
        "inactive-approval",
    ):
        path = raw / (name + ".json")
        path.write_text(json.dumps({"entries": []} if name == "identity-review" else {}))
        inputs[name] = path
    plan = pipeline_plan(work)
    for step in plan:
        command = step["argv"][0]
        if command in ("bars", "funding", "oi"):
            step["argv"] += ["--symbols-file", str(inputs["candidates"])]
        if command == "lifecycle":
            for flag, name in (
                ("notices", "notices"),
                ("adjudications", "adjudications"),
                ("pool", "pool"),
                ("archive-symbols", "archive"),
                ("identity-reviews", "identity-review"),
                ("identity-review-approval", "identity-approval"),
            ):
                step["argv"] += ["--" + flag, str(inputs[name])]
            for name in ("metadata-new", "metadata-old"):
                step["argv"] += ["--exchange-info", str(inputs[name])]
        if command == "funding":
            step["argv"] += [
                "--inactive-funding-review",
                str(inputs["inactive-review"]),
                "--inactive-funding-approval",
                str(inputs["inactive-approval"]),
            ]
        if command == "oi":
            step["argv"] += [
                "--scope-canonical",
                str(work / "canonical"),
                "--scope-catalog",
                str(inputs["catalog"]),
            ]
        if command == "universe":
            step["argv"] += ["--candidates", str(inputs["candidates"])]
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan))
    receipt = tmp_path / "chain.jsonl"
    actual_chain = build_chain.BuildChain
    chains = []

    def create_chain(path):
        chain = actual_chain(path, repo=repo)
        chains.append(chain)
        return chain

    monkeypatch.setattr(build_chain, "BuildChain", create_chain)
    calls, finalizations = [], []

    def stage_action(part):
        calls.append(part)
        if part.command == "lifecycle":
            assert isinstance(part.identity_reviews, Path)
            assert isinstance(part.identity_review_approval, Path)
        if part.command == "funding":
            assert type(part.inactive_funding_review) is str
            assert type(part.inactive_funding_approval) is str
        if part.command == "oi":
            assert type(part.scope_canonical) is str
            assert type(part.scope_catalog) is str
        (work / "canonical" / (part.stage + ".json")).write_text(
            json.dumps({"stage": part.stage, "fixture": "receipt mechanics only"})
        )
        if hasattr(part, "nested_paths"):
            assert isinstance(part.nested_paths["inputs"][0], Path)
            part.nested_paths["inputs"].append(Path("changed-by-handler"))
        if part.command == "snapshot":
            generation = Path(part.out) / "inert-receipt-output"
            generation.mkdir(parents=True)
            (generation / "payload.json").write_text('{"synthetic":true}')
            part.generation_built = generation
        return 0

    monkeypatch.setattr(
        build,
        "COMMANDS",
        {
            name: (summary, add_arguments, stage_action)
            for name, (summary, add_arguments, _) in build.COMMANDS.items()
        },
    )

    def finalize(generation, *, chain):
        finalizations.append(
            build_chain.verify(chain, generation=generation, identity=chains[0].identity)
        )

    monkeypatch.setattr(provenance, "record_build", finalize)
    return argparse.Namespace(
        build=build,
        inputs=inputs,
        work=work,
        plan=plan,
        plan_path=plan_path,
        receipt=receipt,
        chains=chains,
        calls=calls,
        finalizations=finalizations,
    )


def run_pipeline(case):
    return case.build.main(
        ["pipeline", "--plan", str(case.plan_path), "--receipt", str(case.receipt)]
    )


def test_actual_pipeline_receipts_preserve_typed_paths_flags_and_exact_parameters(
    receipt_case, monkeypatch
):
    case = receipt_case
    original_steps = case.build.pipeline_steps
    lexical = Path("relative") / ".." / "review.json"

    def steps(*args):
        parsed = original_steps(*args)
        parsed[0].nested_paths = {
            "inputs": [lexical, {"value": None, "enabled": True, "count": 3, "fraction": 0.25}]
        }
        return parsed

    monkeypatch.setattr(case.build, "pipeline_steps", steps)
    assert run_pipeline(case) == 0
    assert [part.stage for part in case.calls] == list(build_chain.STAGES)
    assert len(case.finalizations) == 1
    entries = [json.loads(line) for line in case.receipt.read_text().splitlines()]
    assert len(entries) == len(build_chain.STAGES)
    wanted_sha = hashlib.sha256(case.plan_path.read_bytes()).hexdigest()
    for step, entry in zip(case.plan, entries, strict=True):
        assert entry["parameters"]["argv"] == step["argv"]
        assert entry["parameters"]["plan_sha256"] == wanted_sha
        assert entry["digest"] == build_chain.digest(
            {key: value for key, value in entry.items() if key != "digest"}
        )
        assert "handler" not in entry["parameters"]["effective"]
    for index in (1, 3):
        effective = entries[index]["parameters"]["effective"]
        assert effective["identity_reviews"] == str(case.inputs["identity-review"])
        assert effective["identity_review_approval"] == str(case.inputs["identity-approval"])
        assert effective["exchange_info"] == [
            str(case.inputs["metadata-new"]),
            str(case.inputs["metadata-old"]),
        ]
        actual_inputs = {reference["path"] for reference in entries[index]["inputs"]}
        assert str(case.inputs["identity-review"]) in actual_inputs
        assert str(case.inputs["identity-approval"]) in actual_inputs
    funding = entries[4]["parameters"]["effective"]
    assert funding["inactive_funding_review"] == str(case.inputs["inactive-review"])
    assert funding["inactive_funding_approval"] == str(case.inputs["inactive-approval"])
    funding_inputs = {reference["path"] for reference in entries[4]["inputs"]}
    assert str(case.inputs["inactive-review"]) in funding_inputs
    assert str(case.inputs["inactive-approval"]) in funding_inputs
    interest = entries[8]["parameters"]["effective"]
    assert interest["scope_canonical"] == str(case.work / "canonical")
    assert interest["scope_catalog"] == str(case.inputs["catalog"])
    nested = entries[0]["parameters"]["effective"]["nested_paths"]
    assert nested == {
        "inputs": [str(lexical), {"value": None, "enabled": True, "count": 3, "fraction": 0.25}]
    }
    assert len(case.calls[0].nested_paths["inputs"]) == 3
    assert isinstance(case.calls[0].nested_paths["inputs"][0], Path)


@pytest.mark.parametrize(
    "bad",
    [
        object(),
        b"unsupported",
        ("tuple",),
        {Path("key"): "value"},
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_bad_final_stage_parameter_refuses_before_any_action_or_receipt(
    receipt_case, monkeypatch, capsys, bad
):
    case = receipt_case
    original_steps = case.build.pipeline_steps

    def steps(*args):
        parsed = original_steps(*args)
        parsed[-1].nested_parameters = {"after_valid_paths": [Path("relative.json"), bad]}
        return parsed

    monkeypatch.setattr(case.build, "pipeline_steps", steps)
    assert run_pipeline(case) == 3
    assert not case.calls and not case.chains and not case.finalizations
    assert not case.receipt.exists()
    assert not any((case.work / "canonical").iterdir())
    assert not (case.work / "generations").exists()
    diagnostic = capsys.readouterr().err
    assert "REFUSED pipeline: snapshot.nested_parameters.after_valid_paths[1]" in diagnostic
