"""Pin a fresh complete V13 native release and clean locked Python, without starting research."""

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
    if not synthetic and root != Path.home() / ".top40v13-stage":
        raise ValueError("V13 native provisioning requires its own stage root")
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
        schema="top40-v13-toolchain-v1",
        edition="top40-v13",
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
        preparation_admission=started,
        tool_inventory_sha256=None,
        preparation_only=True,
        readiness_evidence=False,
    )
    atomic_json(path, record)
    return record


def _runtime_report(root):
    """Reuse a finished unreceipted build only after checking the original locked runtime."""
    venv = root / "venv"
    home = jail.venv_python_home(venv)
    if not home.is_relative_to(root / "python") or home.resolve() != home:
        raise ValueError("copied Python must remain inside its own V13 preparation root")
    for tree in (venv, home):
        if any(
            path.stat().st_mode & 0o222
            for path in [tree, *tree.rglob("*")]
            if not path.is_symlink()
        ):
            raise ValueError("runtime build is incomplete: writable files remain")
    report = jail.venv_report(venv)
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    pinned = {
        item["name"].lower().replace("_", "-") + "==" + item["version"] for item in lock["package"]
    }
    if any(line.lower().replace("_", "-") not in pinned for line in report["freeze"]):
        raise ValueError("unreceipted runtime contains packages outside the current lock")
    roots = json.dumps([str(venv / "lib/python3.13/site-packages"), str(home / "lib/python3.13")])
    checked = json.loads(
        jail._checked(
            jail.subprocess.run,
            [
                str(venv / "bin/python"),
                "-I",
                "-c",
                jail.BYTECODE_CHECK,
                roots,
                jail.BYTECODE_EXCLUDE,
            ],
            "recovered V13 runtime bytecode check",
            env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        )
    )
    if checked["missing"] or checked["stale"]:
        raise ValueError("unreceipted runtime has incomplete bytecode")
    return report


def verify(record, root, *, design, synthetic=False):
    design = validate_design(design)
    root = private_root(Path(root) / "anchor", synthetic=synthetic).parent
    version = design["execution"]["native_cli_version"]
    if (
        record.get("schema") != "top40-v13-toolchain-v1"
        or record.get("edition") != "top40-v13"
        or record.get("synthetic") is not synthetic
        or record.get("runtime_design") != runtime_identity(design)
        or record.get("cpu_ids") != [18]
        or record.get("numerical_threads") != 1
        or record.get("lock_sha256") != jail.sha256_file(ROOT / "uv.lock")
        or record["cli"]["version"] != version
        or record["cli"]["path"] != str(root / "bin" / ("codex-" + version))
        or record["venv"]["path"] != str(root / "venv")
    ):
        raise ValueError("fresh V13 toolchain identity changed")
    cli = Path(record["cli"]["path"])
    jail.verify_cli(cli, record["cli"]["sha256"])
    expected = dict(
        version=version,
        path=str(cli),
        sha256=jail.sha256_file(cli),
        **jail.runtime_release_record(cli, version),
    )
    if record["cli"] != expected or record["venv"] != jail.venv_report(root / "venv"):
        raise ValueError("native release helpers, copied Python or locked dependencies drifted")
    return record
