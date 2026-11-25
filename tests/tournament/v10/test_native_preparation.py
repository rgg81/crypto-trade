import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from tests.tournament.v10.test_execution_layer import prepared_file

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9.broker import WorkerSpec, worker_command
from crypto_trade.tournament.v9.ipc_mailbox import MailboxEndpoint, prepare_mailbox
from crypto_trade.tournament.v9.sdk.rpc import week_rng
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.source_review import review
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v10.__main__ import main
from crypto_trade.tournament.v10.export import FILES, export_kit, verify_kit
from crypto_trade.tournament.v10.plan import Plan
from crypto_trade.tournament.v10.policy import (
    DATA_FEATURES,
    ENGINE_POLICY,
    OuterPolicy,
    ResearchLimits,
    policy_identity,
)
from crypto_trade.tournament.v10.readiness import status
from crypto_trade.tournament.v10.release import GATES, load_release
from crypto_trade.tournament.v10.workspace import prepare_stage, training_view


def test_v10_compaction_allows_progress_after_the_fixed_prefix(tmp_path):
    settings = codex_rpc.configuration(ENGINE_POLICY)
    assert settings["model_auto_compact_token_limit"] == 65536
    assert settings["model_auto_compact_token_limit_scope"] == "total"
    stage = tmp_path / "stage"
    for name in ("home", "lane"):
        (stage / name).mkdir(parents=True, exist_ok=True)
    runtime.write_cfg(stage / "cfg", ENGINE_POLICY, settings=settings, stage=stage)
    actual = json.loads((stage / "cfg/settings.json").read_bytes())
    assert codex_rpc.configuration_problems(actual, settings) == []
    actual["model_auto_compact_token_limit"] = 12288
    assert any(
        "model_auto_compact_token_limit" in problem
        for problem in codex_rpc.configuration_problems(actual, settings)
    )


def test_current_qualified_release_can_be_ready_without_granting_activation(tmp_path, monkeypatch):
    import crypto_trade.tournament.v10.readiness as module

    release = SimpleNamespace(
        verify=lambda: None,
        synthetic=False,
        identity="a" * 64,
        implementation="b" * 64,
        policy="c" * 64,
        plan=SimpleNamespace(identity="d" * 64),
    )
    monkeypatch.setattr(module, "private_root", lambda *a, **kw: tmp_path)
    monkeypatch.setattr(module, "executions", lambda *a: None)
    monkeypatch.setattr(module, "gate", lambda *a: None)
    for name in module.GATES:
        (tmp_path / (name + ".json")).write_text(
            json.dumps(
                dict(
                    schema=f"top40-v10-{name}-v1",
                    classification="actual_executed",
                    passed=True,
                    **module.binding(release),
                )
            )
        )
    result = module.status(release, tmp_path)
    assert set(result["evidence"].values()) == {"verified"}
    assert result["qualification_evidence_complete"]
    assert result["ready"] and result["native_execution_implemented"]
    assert not result["activation_authorized"]


def test_isolation_gate_uses_the_native_probes_actual_boundary_names(tmp_path, monkeypatch):
    from crypto_trade.tournament.v9.native_qualification import _expected_checks
    from crypto_trade.tournament.v10 import readiness
    from crypto_trade.tournament.v10.service import file_entry

    expected = _expected_checks(
        dict(
            forbidden=dict.fromkeys(
                (
                    "repository",
                    "git_history",
                    "credentials",
                    "other_team",
                    "sealed_data",
                    "host_skills",
                    "host_memory",
                )
            ),
            read_only=[jail.JAIL_KIT, jail.JAIL_DATA + "/training", jail.JAIL_CLOCK, jail.JAIL_CFG],
            network=[("network_relay", "127.0.0.1", 19408), ("network_external", "1.1.1.1", 443)],
        )
    )
    calls = []
    monkeypatch.setattr(readiness, "native_proof", lambda **values: calls.append(values))
    proof = tmp_path / "native-proof.json"
    proof.write_text(json.dumps(dict(expected_checks=sorted(expected))))
    receipt = dict(
        native_proofs=[
            dict(phase=phase, artifact=file_entry(proof))
            for phase in ("fresh", "resume", "compact")
        ]
    )
    readiness.gate("isolation", receipt, SimpleNamespace(synthetic=True))
    assert len(calls) == 3
    expected.remove("network_external")
    proof.write_text(json.dumps(dict(expected_checks=sorted(expected))))
    for entry in receipt["native_proofs"]:
        entry["artifact"] = file_entry(proof)
    with pytest.raises(ValueError, match="protected boundary"):
        readiness.gate("isolation", receipt, SimpleNamespace(synthetic=True))


@pytest.fixture
def kit(tmp_path):
    root = tmp_path / "stages"
    destination = root / "kits/kit"
    limits, outer = ResearchLimits(rounds=2), OuterPolicy(14, 0.10, 0.0, bootstrap_samples=100)
    identity = export_kit(
        destination, python=Path(sys.executable), limits=limits, outer=outer, synthetic=True
    )
    return SimpleNamespace(
        root=root, path=destination, limits=limits, outer=outer, identity=identity
    )


def test_v10_kit_is_git_free_fixed_allowlist_and_usable_cli(kit, tmp_path):
    assert (
        verify_kit(kit.path, expected_policy=policy_identity(kit.limits, kit.outer), synthetic=True)
        == kit.identity
    )
    files = {str(path.relative_to(kit.path)) for path in kit.path.rglob("*") if path.is_file()}
    assert files == FILES | {"manifest.json"}
    rules = json.loads(
        (kit.path / "docs/RULES.md").read_text().split("```json\n")[1].split("\n```")[0]
    )
    assert rules["data_features"] == list(DATA_FEATURES)
    assert rules["open_interest"] == "not_collected"
    assert rules["outer_field_error"] == 0.01
    assert "Open interest is not collected" in (kit.path / "docs/WORKFLOW.md").read_text()
    for path in kit.path.rglob("*.py"):
        assert "crypto_trade" not in path.read_text()
        assert "V10-POSTMORTEM" not in path.read_text()
        if path.name != "rpc.py":
            assert "t9sdk" not in path.read_text()
    completed = subprocess.run(
        [str(kit.path / "t10"), "preregister", "--schema"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout)["title"] == "V10 preregistration contract"
    source = tmp_path / "strategy.py"
    subprocess.run([str(kit.path / "t10"), "init", str(source)], check=True, capture_output=True)
    assert "t10sdk" in source.read_text()
    worker = WorkerSpec(Path(sys.executable), kit.path, "plain", cpus=(18,), sdk_package="t10sdk")
    command = worker_command(worker, source, tmp_path, runtime=ENGINE_POLICY.runtime)
    assert "t10sdk.worker" in command.argv
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json;from t10sdk.rpc import week_rng;"
            "print(json.dumps(week_rng(7,()).integers(0,1000000,size=5).tolist()))",
        ],
        cwd=kit.path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == week_rng(7, ()).integers(0, 1000000, size=5).tolist()


@pytest.mark.parametrize(
    "source",
    [
        "from t10sdk.worker import Path",
        "import t10sdk; x=t10sdk.rpc",
        "import t10sdk as sdk; x=sdk.worker",
        "import t10sdk; x=t10sdk",
        "from t9sdk import Book",
        "import numpy as t9sdk",
    ],
)
def test_v10_source_review_preserves_the_sdk_security_boundary(source):
    assert review(source, asset_names=frozenset(), sdk_package="t10sdk")


def test_v10_source_review_keeps_public_imports_and_original_locations():
    assert review("from t10sdk import Book", asset_names=frozenset(), sdk_package="t10sdk") == []
    source = "from t10sdk import Book\n\nimport os\n"
    assert any(
        finding.line == 3
        for finding in review(source, asset_names=frozenset(), sdk_package="t10sdk")
    )


@pytest.mark.parametrize("collected", [False, True])
def test_data_gate_checks_actual_open_interest_against_the_disclosed_scope(
    kit, tmp_path, collected
):
    from crypto_trade.tournament.v9.snapshot import build_generation
    from crypto_trade.tournament.v9.synthetic import fixture_frames
    from crypto_trade.tournament.v10.readiness import binding, gate
    from crypto_trade.tournament.v10.service import file_entry

    frames = fixture_frames(n_symbols=3, weeks=8, start="2019-01-07")
    if not collected:
        frames["open_interest_1h"] = frames["open_interest_1h"].iloc[:0]
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    for name, frame in frames.items():
        frame.to_parquet(canonical / (name + ".parquet"), index=False)
    identity = build_generation(
        canonical,
        tmp_path / "gen",
        start=pd.Timestamp("2019-01-07", tz="UTC"),
        end=pd.Timestamp("2019-03-04", tz="UTC"),
    )
    release = SimpleNamespace(
        synthetic=True,
        identity="a" * 64,
        implementation="b" * 64,
        policy=policy_identity(kit.limits, kit.outer),
        plan=SimpleNamespace(identity="c" * 64, data_sha256=identity),
        artifacts=dict(
            generation=file_entry(tmp_path / "gen" / identity / "manifest.json"),
            kit=file_entry(kit.path / "manifest.json"),
        ),
    )
    proof = tmp_path / "data-proof.json"
    proof.write_text(
        json.dumps(
            dict(
                schema="top40-v10-data-qualification-v1",
                **binding(release),
                data_features=list(DATA_FEATURES),
                open_interest="not_collected",
                checks={
                    name: True
                    for name in (
                        "availability",
                        "membership",
                        "funding",
                        "lineage",
                        "training_boundary",
                        "outer_boundary",
                        "final_boundary",
                        "exposure_completeness",
                        "calibration",
                    )
                },
                original_artifacts=[file_entry(kit.path / "manifest.json")],
            )
        )
    )
    if collected:
        with pytest.raises(ValueError, match="unavailable open interest"):
            gate("data-provenance", dict(data_proof=file_entry(proof)), release)
    else:
        gate("data-provenance", dict(data_proof=file_entry(proof)), release)


def test_kit_refuses_manifest_expansion_and_aliases(kit):
    manifest_path = kit.path / "manifest.json"
    manifest_path.chmod(0o644)
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["../../private/planning.md"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    manifest_path.chmod(0o444)
    with pytest.raises(ValueError, match="allowlist"):
        verify_kit(kit.path, synthetic=True)


def test_configuration_and_role_prompts_use_only_the_v10_profile(kit):
    configuration = codex_rpc.configuration(ENGINE_POLICY, stage_root=kit.root)
    env = configuration["shell_environment_policy"]["set"]
    assert "T9_HOST_MAILBOX" not in env
    assert env["T10_HOST_MAILBOX"] == "/work/lane/.t10-host"
    assert env["T10_PYTHON"] == str(kit.root / "venv/bin/python")
    assert configuration["model"] == "gpt-6.1-sol"
    assert configuration["model_reasoning_effort"] == "max"
    assert configuration["project_doc_max_bytes"] == 0
    assert configuration["skills"]["bundled"]["enabled"] is False
    for role in ("researcher", "engineer"):
        prompt = runtime.role_prompt(role, ENGINE_POLICY)
        assert "V10" in prompt and "t10" in prompt
        assert "V9" not in prompt and "postmortem" not in prompt
        assert "team-01" not in prompt


def test_training_boundary_is_checked_before_opening_any_market_arrays(
    tmp_path, proposal, monkeypatch
):
    root = tmp_path / "not-training"
    root.mkdir()
    (root / "manifest.json").write_text(
        json.dumps(dict(kind="generation", cut=proposal["final"]["end"]))
    )
    monkeypatch.setattr(
        CausalStore, "open", lambda *a, **k: pytest.fail("opened nontraining arrays")
    )
    with pytest.raises(ValueError, match="training boundary"):
        training_view(root, Plan.from_dict(proposal), synthetic=True)


def test_prepare_canary_uses_clipped_training_and_no_organizer_mounts(
    kit, tmp_path, proposal, monkeypatch
):
    parent = make_fixture_store(tmp_path / "fixture", n_symbols=3, weeks=72, start="2019-01-07")
    proposal["data_sha256"] = parent.name
    plan = Plan.from_dict(proposal)
    mounts = tmp_path / "mounts"
    identity = build_is_mount(parent, mounts, cut=plan.training.bounds[1])
    training = kit.root / "training" / ("is-" + identity)
    training.parent.mkdir()
    shutil.copytree(mounts / ("is-" + identity), training)
    spec = prepare_stage(
        "canary-01",
        token="a" * 48,
        stage_root=kit.root,
        kit=kit.path,
        training=training,
        plan=plan,
        limits=kit.limits,
        outer=kit.outer,
        synthetic=True,
    )
    assert spec.namespace == "t10" and spec.stage_root == kit.root and spec.cpus == (18,)
    marker = json.loads((spec.stage / "stage.json").read_text())
    assert marker["participant"] is False and marker["schema"] == "top40-v10-stage-v1"
    assert all(not bind.source.is_relative_to(Path.cwd()) for bind in spec.binds)
    assert {bind.target for bind in spec.binds} >= {"/work/lane/.t10-host", "/work/data/training"}
    assert all("private" not in bind.target and ".git" not in bind.target for bind in spec.binds)
    monkeypatch.setattr(jail, "venv_python_home", lambda _: kit.root / "python")
    argv = jail.jail_argv(
        spec, ["/usr/bin/true"], cli=kit.root / "bin/codex", venv=kit.root / "venv"
    )
    assert "AllowedCPUs=18" in argv and "--unshare-net" in argv
    assert str(kit.root / "blank/empty") in argv
    assert "/work/lane/.t10-host" in argv
    with pytest.raises(ValueError, match="never silently reused"):
        prepare_stage(
            "canary-01",
            token="a" * 48,
            stage_root=kit.root,
            kit=kit.path,
            training=training,
            plan=plan,
            limits=kit.limits,
            outer=kit.outer,
            synthetic=True,
        )
    with pytest.raises(ValueError, match="never a participant"):
        prepare_stage(
            "team-01",
            token="b" * 48,
            stage_root=kit.root,
            kit=kit.path,
            training=training,
            plan=plan,
            limits=kit.limits,
            outer=kit.outer,
            synthetic=True,
        )


def test_v10_namespace_cannot_implicitly_use_legacy_roots_or_widen_cpus(tmp_path):
    for change in (dict(stage_root=None), dict(cpus=(18, 19))):
        values = dict(
            team="canary-01",
            stage=tmp_path / "stage",
            cpus=(18,),
            memory_max="12G",
            cpu_quota="100%",
            binds=(),
            namespace="t10",
            stage_root=tmp_path,
        )
        with pytest.raises(ValueError):
            jail.JailSpec(**(values | change))
    with pytest.raises(RuntimeError, match="explicit stage root"):
        prepare_mailbox(tmp_path / "stage", namespace="t10")
    assert MailboxEndpoint(tmp_path / "stage").target == "/work/lane/.t9-host"


def test_readiness_refuses_missing_old_stale_and_synthetic_receipts(tmp_path, proposal):
    release = load_release(prepared_file(tmp_path, proposal))
    evidence = tmp_path / "evidence"
    assert set(status(release, evidence)["evidence"].values()) == {"missing"}
    assert not evidence.exists()
    evidence.mkdir()
    for name in GATES:
        (evidence / (name + ".json")).write_text(
            json.dumps(
                dict(schema=f"top40-v9-{name}-v1", classification="actual_executed", passed=True)
            )
        )
    result = status(release, evidence)
    assert not result["ready"] and set(result["evidence"].values()) == {"invalid"}
    for name in GATES:
        (evidence / (name + ".json")).write_text(
            json.dumps(
                dict(
                    schema=f"top40-v10-{name}-v1",
                    release=release.identity,
                    implementation=release.implementation,
                    policy=release.policy,
                    plan=release.plan.identity,
                    classification="actual_executed",
                    passed=True,
                )
            )
        )
    result = status(release, evidence)
    assert not result["ready"] and set(result["evidence"].values()) == {"unqualified"}


def test_cli_builds_only_an_explicit_v10_kit_policy(tmp_path, capsys):
    limits, outer = ResearchLimits(), OuterPolicy(14, 0.1, 0.0, bootstrap_samples=100)
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            dict(
                schema="top40-v10-kit-policy-v1",
                research=dataclasses.asdict(limits),
                outer_policy=dataclasses.asdict(outer),
            )
        )
    )
    destination = tmp_path / "kit"
    assert (
        main(
            [
                "kit-build",
                "--policy",
                str(path),
                "--python",
                sys.executable,
                "--out",
                str(destination),
                "--synthetic",
            ]
        )
        == 0
    )
    built = json.loads(capsys.readouterr().out)
    assert main(["kit-verify", str(destination), "--synthetic"]) == 0
    assert json.loads(capsys.readouterr().out)["kit"] == built["kit"]


def test_public_qualification_rules_match_executable_boundaries(kit):
    import dataclasses
    import json

    from crypto_trade.tournament.v9.qualification import Scenario, check_robustness, qualify

    rules = json.loads(
        (kit.path / "docs/RULES.md").read_text().split("```json\n")[1].split("\n```")[0]
    )["qualification"]
    scenario = Scenario(0.1, 0.1, 0.02, 0, 0, 1, -0.01)

    def verdict(normal, stressed=None):
        return qualify(
            "team-01",
            "a" * 64,
            normal,
            normal if stressed is None else stressed,
            stage="development",
            integrity_ok=True,
            provenance_ok=True,
        )

    main = verdict(scenario)
    assert main.passed
    assert main.score == 0.1 / max(scenario.drawdown, rules["ranking_drawdown_floor"])
    assert not verdict(dataclasses.replace(scenario, drawdown=rules["governor_drawdown"])).passed
    assert verdict(dataclasses.replace(scenario, turnover=rules["annual_turnover"])).passed
    assert not verdict(
        dataclasses.replace(scenario, turnover=rules["annual_turnover"] + 1e-6)
    ).passed
    normal = dataclasses.replace(scenario, cost_drag=rules["annual_fill_cost_1x"])
    stressed = dataclasses.replace(scenario, cost_drag=rules["annual_fill_cost_2x"])
    assert verdict(normal, stressed).passed
    assert not verdict(
        dataclasses.replace(normal, cost_drag=normal.cost_drag + 1e-6), stressed
    ).passed
    assert not verdict(
        normal, dataclasses.replace(stressed, cost_drag=stressed.cost_drag + 1e-6)
    ).passed
    assert not verdict(dataclasses.replace(scenario, growth=0)).passed
    assert not verdict(dataclasses.replace(scenario, halted=True)).passed
    assert not verdict(dataclasses.replace(scenario, invalid_weeks=1)).passed
    ratio = rules["minimum_robustness_score_ratio"]
    variants = [dataclasses.replace(main, score=ratio * main.score)] * 4
    ids = ["a", "b", "c", "d"]
    assert check_robustness(main, variants, configuration_identities=ids)
    variants[0] = dataclasses.replace(variants[0], score=variants[0].score - 1e-6)
    assert not check_robustness(main, variants, configuration_identities=ids)
    workflow = (kit.path / "docs/WORKFLOW.md").read_text()
    assert all(word in workflow for word in ("75%", "15%", "3%", "6%", "at most 12"))
