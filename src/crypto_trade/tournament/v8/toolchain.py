"""Provision a fresh V8 toolchain without installing the organizer project in team Python."""

from __future__ import annotations

import argparse
import datetime as dt
import os
from pathlib import Path

from crypto_trade.tournament.v8 import jail
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256


def refresh_preparation() -> None:
    """Refresh reviewed helpers only before activation and before any stage is provisioned."""
    from crypto_trade.tournament.v8 import journal, probes

    if not jail.TOOLCHAIN_RECORD.exists():
        return
    held = jail.read_toolchain()
    changes = {
        name: Path(__file__).parent / name
        for name in held["cli"]["helpers"]
        if jail.sha256_file(Path(__file__).parent / name) != held["cli"]["helpers"][name]
    }
    policy_changed = held.get("policy_sha256") != policy_sha256()
    if not changes and not policy_changed:
        return
    if any(jail.STAGE_ROOT.glob("*/stage.json")):
        raise jail.JailError("toolchain preparation cannot change while participant stages exist")
    if probes.JOURNAL.exists() and any(
        r.event_type in ("activated_a1", "round_opened", "sealed_observed")
        for r in journal.read(probes.JOURNAL)
    ):
        raise jail.JailError("an activated toolchain changes only through the amendment workflow")
    cli = Path(held["cli"]["path"])
    jail.verify_pinned_cli(cli, version=POLICY.agents.cli_version)
    jail.verify_runtime_release(cli, version=POLICY.agents.cli_version)
    # Keep the previous preparation receipt; it is never presented as current qualification.
    history = jail.TOOLCHAIN_RECORD.with_name(
        "toolchain-preparation-" + dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%f") + ".json"
    )
    jail.write_private_json(history, held)
    for name, source in changes.items():
        target = cli.parent / name
        temporary = target.with_name("." + name + ".preparing")
        with temporary.open("xb") as handle:
            handle.write(source.read_bytes())
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    held["cli"].update(jail.runtime_release_record(cli, POLICY.agents.cli_version))
    held["policy_sha256"] = policy_sha256()
    held["prepared_at"] = dt.datetime.now(dt.UTC).isoformat()
    jail.write_private_json(jail.TOOLCHAIN_RECORD, held)


def provision() -> dict:
    refresh_preparation()
    version = POLICY.agents.cli_version
    cli, digest = jail.pin_cli(version)
    jail.ensure_blanks()
    venv = jail.STAGE_ROOT / "venv"
    if not venv.exists():
        jail.build_jail_venv(venv)
    report = jail.venv_report(venv)
    if jail.TOOLCHAIN_RECORD.exists():
        jail.verify_pinned_cli(cli, version=version)
        jail.verify_runtime_release(cli, version=version)
        held = jail.read_toolchain()["venv"]
        if report != held:
            raise jail.JailError("the existing V8 Python toolchain drifted")
        return jail.read_toolchain()
    record = {
        "schema": "top40-v8-toolchain-v1",
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
        "policy_sha256": policy_sha256(),
        "cli": {
            "version": version,
            "path": str(cli),
            "sha256": digest,
            **jail.runtime_release_record(cli, version),
        },
        "venv": report,
    }
    jail.write_private_json(jail.TOOLCHAIN_RECORD, record)
    return record


def main(argv=None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    record = provision()
    print(f"Pinned Codex {record['cli']['version']} and isolated Python {record['venv']['python']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
