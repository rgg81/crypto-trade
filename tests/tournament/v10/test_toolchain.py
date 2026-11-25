import json

import pytest

from crypto_trade.tournament.v9 import jail, runtime
from crypto_trade.tournament.v10 import toolchain
from crypto_trade.tournament.v10.policy import ENGINE_POLICY


def test_separate_runtime_preparation_reuses_exact_pin_and_refuses_drift(tmp_path, monkeypatch):
    root, calls = tmp_path / "stage", []
    cli = root / "bin" / f"codex-{ENGINE_POLICY.agents.cli_version}"

    def pin(version, *, stage_root):
        assert stage_root == root
        cli.parent.mkdir(parents=True)
        cli.write_bytes(b"organizer fixture; never executed")
        return cli, jail.sha256_file(cli)

    def build(venv, **options):
        calls.append(options)
        venv.mkdir()

    report = dict(path=str(root / "venv"), python="3.13.12", lock_sha256="fixture")
    monkeypatch.setattr(jail, "pin_cli", pin)
    monkeypatch.setattr(jail, "build_jail_venv", build)
    monkeypatch.setattr(jail, "venv_report", lambda venv: report.copy())
    monkeypatch.setattr(jail, "runtime_release_record", lambda cli, version: dict(helpers={}))
    first = toolchain.provision(root, synthetic=True)
    assert first["preparation_only"] and first["tool_inventory_sha256"] is None
    assert len(calls) == 1 and calls[0]["compile_workers"] == 1
    assert toolchain.provision(root, synthetic=True) == first
    assert len(calls) == 1
    report["python"] = "changed"
    with pytest.raises(ValueError, match="drifted"):
        toolchain.provision(root, synthetic=True)


def test_cli_verification_uses_the_explicit_v10_root(tmp_path):
    root = tmp_path / "v10-stage"
    cli = root / "bin/codex-0.166.0"
    cli.parent.mkdir(parents=True)
    cli.write_bytes(b"organizer fixture")
    record = root / "toolchain.json"
    record.write_text(
        json.dumps(dict(cli=dict(version="0.166.0", path=str(cli), sha256=jail.sha256_file(cli))))
    )
    assert jail.verify_pinned_cli(cli, version="0.166.0", toolchain=record, stage_root=root)
    with pytest.raises(jail.JailError, match="pinned copy"):
        jail.verify_pinned_cli(cli, version="0.166.0", toolchain=record)


def test_runtime_refuses_another_editions_toolchain_before_any_launch(tmp_path):
    from types import SimpleNamespace

    spec = SimpleNamespace(team="canary-01", namespace="t10", cpus=(18,), stage_root=tmp_path)
    req = SimpleNamespace(team="canary-01")
    with pytest.raises(runtime.SessionLaunchError, match="own pinned runtime"):
        runtime.launch(
            req,
            spec,
            policy=ENGINE_POLICY,
            cli=tmp_path / "bin/codex-0.166.0",
            venv=tmp_path / "venv",
            toolchain=tmp_path / "old-toolchain.json",
        )


def test_v10_native_team_activation_is_fenced_before_runtime_or_provider_access(tmp_path):
    from types import SimpleNamespace

    spec = SimpleNamespace(team="team-01", namespace="t10", cpus=(18,), stage_root=tmp_path)
    req = SimpleNamespace(team="team-01")
    with pytest.raises(runtime.SessionLaunchError, match="requires qualified authorization"):
        runtime.launch(
            req,
            spec,
            policy=ENGINE_POLICY,
            cli=tmp_path / "cli",
            venv=tmp_path / "venv",
            evaluation_service=object(),
        )
