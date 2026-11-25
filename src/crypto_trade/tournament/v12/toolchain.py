"""Prepare a separate immutable V12 runtime; this does not admit a participant."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from crypto_trade.tournament.v9 import jail
from crypto_trade.tournament.v9.artifacts import atomic_json

from .paths import private_root
from .policy import ENGINE_POLICY, ROOT, require_runtime
from .release import artifact


def provision(root, *, synthetic=False):
    require_runtime()
    root = private_root(root, synthetic=synthetic)
    if not synthetic and root != Path.home() / ".top40v12-stage":
        raise ValueError("V12 runtime requires its separate persistent stage root")
    record_path = root / "toolchain.json"
    if record_path.exists():
        entry = dict(path=str(record_path), sha256=jail.sha256_file(record_path))
        held = json.loads(artifact(entry, synthetic=synthetic).read_text())
        verify(held, root, synthetic=synthetic)
        return held
    if any(root.glob("*/stage.json")):
        raise ValueError("runtime provisioning cannot replace an existing participant environment")
    version = ENGINE_POLICY.agents.cli_version
    cli, digest = jail.pin_cli(version, stage_root=root)
    jail.ensure_blanks(root)
    venv = root / "venv"
    if venv.exists():
        raise ValueError("unreceipted V12 Python environment requires explicit recovery")
    jail.build_jail_venv(venv, lock_path=ROOT / "uv.lock", compile_workers=1)
    record = dict(
        schema="top40-v12-toolchain-v1",
        model=ENGINE_POLICY.agents.model,
        reasoning_effort="max",
        cpu_ids=[18],
        numeric_threads=1,
        preparation_only=True,
        synthetic=synthetic,
        tool_inventory_sha256=None,
        lock_sha256=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        cli=dict(
            version=version,
            path=str(cli),
            sha256=digest,
            **jail.runtime_release_record(cli, version),
        ),
        venv=jail.venv_report(venv),
        files=[],
    )
    record["files"] = [dict(path=str(cli), sha256=digest)]
    atomic_json(record_path, record)
    return record


def verify(record, root, *, synthetic=False):
    root = private_root(root, synthetic=synthetic)
    if (
        record.get("schema") != "top40-v12-toolchain-v1"
        or record.get("synthetic") is not synthetic
        or record.get("model") != ENGINE_POLICY.agents.model
        or record.get("reasoning_effort") != "max"
        or record.get("cpu_ids") != [18]
        or record.get("numeric_threads") != 1
        or record.get("lock_sha256") != jail.sha256_file(ROOT / "uv.lock")
        or record["cli"]["version"] != ENGINE_POLICY.agents.cli_version
        or record["cli"]["path"] != str(root / "bin" / f"codex-{ENGINE_POLICY.agents.cli_version}")
        or record["venv"]["path"] != str(root / "venv")
    ):
        raise ValueError("prepared V12 runtime binding changed")
    cli = Path(record["cli"]["path"])
    jail.verify_cli(cli, record["cli"]["sha256"])
    if record["cli"] != dict(
        version=ENGINE_POLICY.agents.cli_version,
        path=str(cli),
        sha256=jail.sha256_file(cli),
        **jail.runtime_release_record(cli, ENGINE_POLICY.agents.cli_version),
    ):
        raise ValueError("prepared V12 native release or helper source changed")
    if record["venv"] != jail.venv_report(root / "venv"):
        raise ValueError("prepared V12 Python runtime drifted")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args(argv)
    record = provision(args.root)
    print(
        json.dumps(
            dict(
                schema=record["schema"],
                cli_version=record["cli"]["version"],
                python=record["venv"]["python"],
                preparation_only=True,
                ready=False,
                activation_authorized=False,
            ),
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
