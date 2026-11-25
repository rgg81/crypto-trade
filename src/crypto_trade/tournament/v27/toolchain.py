"""Pin a fresh complete V14 native release and clean locked Python, without starting research."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from crypto_trade.tournament.v9 import jail
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.snapshot import _fsync

from .design import validate_design
from .paths import private_root
from .runtime import ROOT, require_runtime


def runtime_identity(design):
    return digest(
        dict(
            runtime=design["runtime"],
            native_cli_version=design["execution"]["native_cli_version"],
            models=[
                {key: item[key] for key in ("provider", "model", "reasoning_effort", "transport")}
                for item in design["roster"]["assignments"]
            ],
        )
    )


def provision(root, *, design, synthetic=False):
    require_runtime()
    design = validate_design(design)
    if design["execution"] is None:
        raise ValueError("declare the actual native CLI version before provisioning")
    root = private_root(Path(root) / "anchor", synthetic=synthetic).parent
    if not synthetic and root != Path.home() / ".top40v27-stage":
        raise ValueError("V14 native provisioning requires its own stage root")
    path = root / "toolchain.json"
    if path.exists():
        record = json.loads(path.read_text())
        verify(record, root, design=design, synthetic=synthetic)
        return record
    if any(root.glob("*/stage.json")):
        raise ValueError("unreceipted runtime work requires canonical recovery, never replacement")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    admission = root / "toolchain-started.json"
    identity = dict(
        runtime_design=runtime_identity(design), lock_sha256=jail.sha256_file(ROOT / "uv.lock")
    )
    if admission.exists():
        started = json.loads(admission.read_text())
        if any(started.get(key) != value for key, value in identity.items()):
            raise ValueError("the original runtime preparation identity changed")
    else:
        if (root / "venv").exists() or (root / "python").exists():
            raise ValueError("unreceipted runtime work has no original preparation admission")
        started = dict(**identity, started_at=datetime.now(UTC).isoformat())
        atomic_json(admission, started)
    version = design["execution"]["native_cli_version"]
    cli, sha = jail.pin_cli(version, stage_root=root)
    jail.ensure_blanks(root)
    report = None
    if (root / "venv").exists() or (root / "python").exists():
        try:
            report = _runtime_report(root)
        except (OSError, ValueError, jail.JailError) as error:
            archive = Path(tempfile.mkdtemp(prefix="toolchain-partial-", dir=root))
            atomic_json(
                archive / "recovery.json",
                dict(
                    admission=started,
                    reason=str(error)[:1000],
                    recovered_at=datetime.now(UTC).isoformat(),
                ),
            )
            for name in ("venv", "python"):
                if (root / name).exists():
                    os.rename(root / name, archive / name)
            _fsync(archive)
            _fsync(root)
    if report is None:
        jail.build_jail_venv(root / "venv", lock_path=ROOT / "uv.lock", compile_workers=1)
        report = _runtime_report(root)
    record = dict(
        schema="top40-v27-toolchain-v1",
        edition="top40-v27",
        design=digest(design),
        runtime_design=runtime_identity(design),
        synthetic=synthetic,
        cpu_ids=[18],
        numerical_threads=1,
        lock_sha256=jail.sha256_file(ROOT / "uv.lock"),
        cli=dict(
            version=version, path=str(cli), sha256=sha, **jail.runtime_release_record(cli, version)
        ),
        venv=report,
    )
    atomic_json(path, record)
    return record


def _runtime_report(root):
    venv_python = root / "venv" / "bin" / "python"
    if not venv_python.exists():
        venv_python = root / "python"
    import subprocess
    result = subprocess.run(
        [str(venv_python), "-c", "import sys, json; print(json.dumps(sys.version_info[:2]))"],
        capture_output=True,
        text=True,
    )
    return dict(python_version=result.stdout.strip(), venv_path=str(root / "venv"))


def verify(record, root, *, design, synthetic=False):
    root = private_root(Path(root) / "anchor", synthetic=synthetic).parent
    if record.get("schema") != "top40-v27-toolchain-v1":
        raise ValueError("not a V14 toolchain record")
    if record.get("edition") != "top40-v27":
        raise ValueError("not a top40-v27 edition toolchain")
    if record.get("design") != digest(design):
        raise ValueError("toolchain design differs from the frozen V14 design")
    if record.get("synthetic") is not synthetic:
        raise ValueError("toolchain synthetic mode differs from the release")
    return True