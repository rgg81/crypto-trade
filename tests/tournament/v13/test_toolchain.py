import json

import pytest

from crypto_trade.tournament.v13 import toolchain
from crypto_trade.tournament.v13.synthetic import fixture_design


def setup_runtime(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    design = fixture_design("a" * 64)
    design["execution"]["native_cli_version"] = "0.166.0"
    built = []
    monkeypatch.setattr(
        toolchain.jail, "pin_cli", lambda version, stage_root: (stage_root / "cli", "b" * 64)
    )
    monkeypatch.setattr(toolchain.jail, "ensure_blanks", lambda root: None)
    monkeypatch.setattr(toolchain.jail, "runtime_release_record", lambda *args: {})
    monkeypatch.setattr(toolchain, "verify", lambda *args, **kwargs: None)

    def build(destination, **kwargs):
        built.append(destination)
        destination.mkdir()
        (destination / "completed").write_text("retained original build")

    def report(root):
        if not (root / "venv/completed").exists():
            raise ValueError("incomplete runtime")
        return dict(path=str(root / "venv"), original=True)

    monkeypatch.setattr(toolchain.jail, "build_jail_venv", build)
    monkeypatch.setattr(toolchain, "_runtime_report", report)
    return root, design, built


def test_toolchain_receipt_crash_reuses_original_finished_runtime(tmp_path, monkeypatch):
    root, design, built = setup_runtime(tmp_path, monkeypatch)
    write = toolchain.atomic_json

    def crash(path, value):
        if path.name == "toolchain.json":
            raise OSError("original receipt interruption")
        return write(path, value)

    monkeypatch.setattr(toolchain, "atomic_json", crash)
    with pytest.raises(OSError, match="receipt interruption"):
        toolchain.provision(root, design=design, synthetic=True)
    started = (root / "toolchain-started.json").read_bytes()
    inode = (root / "venv/completed").stat().st_ino
    monkeypatch.setattr(toolchain, "atomic_json", write)
    record = toolchain.provision(root, design=design, synthetic=True)
    assert len(built) == 1
    assert (root / "venv/completed").stat().st_ino == inode
    assert (root / "toolchain-started.json").read_bytes() == started
    assert record["preparation_admission"] == json.loads(started)


def test_partial_toolchain_is_preserved_under_original_preparation(tmp_path, monkeypatch):
    root, design, built = setup_runtime(tmp_path, monkeypatch)
    build = toolchain.jail.build_jail_venv

    def crash(destination, **kwargs):
        destination.mkdir()
        (destination / "partial").write_text("preserve failure evidence")
        raise OSError("interrupted package build")

    monkeypatch.setattr(toolchain.jail, "build_jail_venv", crash)
    with pytest.raises(OSError, match="package build"):
        toolchain.provision(root, design=design, synthetic=True)
    started = (root / "toolchain-started.json").read_bytes()
    inode = (root / "venv/partial").stat().st_ino
    monkeypatch.setattr(toolchain.jail, "build_jail_venv", build)
    record = toolchain.provision(root, design=design, synthetic=True)
    archived = next(root.glob("toolchain-partial-*/venv/partial"))
    assert archived.read_text() == "preserve failure evidence"
    assert archived.stat().st_ino == inode
    assert len(built) == 1
    assert record["preparation_admission"] == json.loads(started)
    assert (root / "toolchain-started.json").read_bytes() == started


def test_unadmitted_runtime_is_not_silently_replaced(tmp_path, monkeypatch):
    root, design, built = setup_runtime(tmp_path, monkeypatch)
    (root / "venv").mkdir(parents=True)
    with pytest.raises(ValueError, match="no original preparation"):
        toolchain.provision(root, design=design, synthetic=True)
    assert not built
