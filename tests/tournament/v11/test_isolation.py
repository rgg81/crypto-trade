import dataclasses
import hashlib
import json
import subprocess

import pandas as pd
import pytest

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9.ipc_mailbox import MailboxEndpoint, MailboxError, prepare_mailbox
from crypto_trade.tournament.v9.snapshot import build_is_mount
from crypto_trade.tournament.v9.source_review import review
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v11.export import FILES, export_kit, verify_kit
from crypto_trade.tournament.v11.paths import private_root
from crypto_trade.tournament.v11.plan import Interval, Plan
from crypto_trade.tournament.v11.policy import ENGINE_POLICY, ROOT, OuterPolicy, ResearchLimits
from crypto_trade.tournament.v11.workspace import training_view


@pytest.fixture
def kit(tmp_path):
    path = tmp_path / "kit"
    export_kit(
        path,
        python=ROOT / ".venv/bin/python",
        limits=ResearchLimits(),
        outer=OuterPolicy(),
        synthetic=True,
    )
    return path


def test_git_free_kit_has_only_allowlisted_files_and_new_checkpoint_cli(kit):
    assert verify_kit(kit, synthetic=True)
    actual = {str(p.relative_to(kit)) for p in kit.rglob("*") if p.is_file()}
    assert actual == FILES | {"manifest.json", "documentation.json"}
    assert not any(".git" in p.parts or p.name == "AGENTS.md" for p in kit.rglob("*"))
    completed = subprocess.run(
        [str(ROOT / ".venv/bin/python"), str(kit / "t11"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "checkpoint" in completed.stdout
    rules = (kit / "docs/WORKFLOW.md").read_text()
    assert "24 distinct" in rules and "either round" in rules
    assert "75%" in rules and "15%" in rules


def test_documentation_revision_preserves_execution_identity_but_requires_compatibility(kit):
    original = verify_kit(kit, synthetic=True)
    doc = kit / "docs/API.md"
    doc.chmod(0o600)
    doc.write_text(doc.read_text() + "\nClarification of the same public interface.\n")
    doc.chmod(0o444)
    path = kit / "documentation.json"
    manifest = json.loads(path.read_text())
    manifest["files"]["docs/API.md"] = hashlib.sha256(doc.read_bytes()).hexdigest()
    path.chmod(0o600)
    path.write_text(json.dumps(manifest))
    path.chmod(0o444)
    assert verify_kit(kit, synthetic=True) == original
    manifest["runtime"] = "f" * 64
    path.chmod(0o600)
    path.write_text(json.dumps(manifest))
    path.chmod(0o444)
    with pytest.raises(ValueError, match="compatibility"):
        verify_kit(kit, synthetic=True)


def test_rules_cannot_change_through_a_documentation_only_revision(kit):
    doc = kit / "docs/RULES.md"
    doc.chmod(0o600)
    text = doc.read_text()
    before, structured = text.split("```json\n", 1)
    raw, after = structured.split("\n```", 1)
    rules = json.loads(raw)
    rules["research"]["tickets"] = 999
    doc.write_text(before + "```json\n" + json.dumps(rules) + "\n```" + after)
    doc.chmod(0o444)
    path = kit / "documentation.json"
    manifest = json.loads(path.read_text())
    manifest["files"]["docs/RULES.md"] = hashlib.sha256(doc.read_bytes()).hexdigest()
    path.chmod(0o600)
    path.write_text(json.dumps(manifest))
    path.chmod(0o444)
    with pytest.raises(ValueError, match="executable rules"):
        verify_kit(kit, synthetic=True)


@pytest.mark.parametrize(
    "source",
    [
        "import os\n",
        "from t9sdk import Book\n",
        "from t10sdk import Book\n",
        "import socket\n",
        "from pathlib import Path\n",
    ],
)
def test_source_review_refuses_host_and_prior_edition_imports(source):
    assert review(source, asset_names=frozenset(), sdk_package="t11sdk")


def test_source_review_accepts_only_the_current_sdk_and_keeps_line_numbers():
    assert not review("from t11sdk import Book\n", asset_names=frozenset(), sdk_package="t11sdk")
    result = review(
        "from t11sdk import Book\nimport os\n", asset_names=frozenset(), sdk_package="t11sdk"
    )
    assert any(f.line == 2 for f in result)


def test_native_namespace_and_configuration_do_not_fall_back_to_legacy_roots(tmp_path):
    config = codex_rpc.configuration(ENGINE_POLICY)
    env = config["shell_environment_policy"]["set"]
    assert env["T11_HOST_MAILBOX"] == "/work/lane/.t11-host"
    assert not any(name.startswith(("T9_", "T10_")) for name in env)
    assert config["model_reasoning_effort"] == "max"
    assert config["features"]["memories"] is False and not config["mcp_servers"]
    assert config["model_auto_compact_token_limit"] == 65536
    assert runtime.session_env(ENGINE_POLICY)["T11_HOST_MAILBOX"] == env["T11_HOST_MAILBOX"]
    with pytest.raises(ValueError):
        jail.JailSpec("team-01", tmp_path / "stage", (18,), "8G", "100%", (), namespace="t11")
    with pytest.raises(ValueError):
        private_root(ROOT.parent / "quant-portfolio-blind-top40-v10/state/top40v10")
    stage = tmp_path / "stages" / ("a" * 48)
    stage.mkdir(parents=True, mode=0o700)
    (stage / "lane").mkdir(mode=0o700)
    with pytest.raises(MailboxError):
        prepare_mailbox(stage, namespace="t11")
    endpoint = prepare_mailbox(stage, stage_root=stage.parent, namespace="t11")
    assert endpoint == MailboxEndpoint(stage, "t11")


def test_training_boundary_is_checked_before_any_sealed_arrays_open(tmp_path, monkeypatch):
    path = tmp_path / "mount"
    path.mkdir()
    plan = Plan.default(data_sha256="a" * 64)
    (path / "manifest.json").write_text(
        json.dumps(
            dict(
                kind="mount",
                parent=plan.data_sha256,
                cut=plan.holdout.end,
            )
        )
    )
    monkeypatch.setattr(CausalStore, "open", lambda *a, **k: pytest.fail("opened sealed arrays"))
    with pytest.raises(ValueError, match="training boundary"):
        training_view(path, plan, synthetic=True)


def test_clipped_mount_cannot_serve_development_or_holdout_rows(tmp_path):
    generation = make_fixture_store(tmp_path / "fixture", start="2024-06-03", weeks=10, n_symbols=3)
    store = CausalStore.open(generation)
    plan = dataclasses.replace(
        Plan.default(data_sha256=store.id),
        training=Interval("2024-06-03T00:00:00Z", "2024-07-08T00:00:00Z"),
    )
    target = tmp_path / "training"
    mount_id = build_is_mount(generation, target, cut=plan.training.bounds[1])
    mount = training_view(target / ("is-" + mount_id), plan, synthetic=True)
    assert mount.end == pd.Timestamp("2024-07-08T00:00:00Z")
    assert mount.hours.max() < plan.inner.bounds[0]
    assert mount.id != store.id
