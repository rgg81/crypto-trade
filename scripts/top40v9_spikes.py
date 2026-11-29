#!/usr/bin/env python3
"""Bounded V9 native startup, inventory and OS qualification, without provider inference.

These checks never certify provider transport, native tool execution, resume, compaction,
worker feedback or a complete lifecycle. All artifacts and canary stages are retained.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import re
import secrets
import time
from pathlib import Path

from crypto_trade.tournament.v9 import codex_rpc, jail, probes, runtime, workspace
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.clock import BudgetClock
from crypto_trade.tournament.v9.export import export_kit
from crypto_trade.tournament.v9.policy import POLICY, policy_sha256
from crypto_trade.tournament.v9.verification import implementation_identity


def _canary(out: Path, python: Path):
    """A fresh allowlisted kit and empty data mount: no market observations are needed."""
    token = secrets.token_hex(24)
    stage = jail.STAGE_ROOT / token
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock"):
        (stage / name).mkdir(mode=0o700)
    kit = jail.STAGE_ROOT / "kits" / ("qualification-" + token)
    kit.parent.mkdir(mode=0o700, exist_ok=True)
    kit_id = export_kit(kit, python=python)
    training = jail.STAGE_ROOT / "training" / ("qualification-" + token)
    training.mkdir(parents=True, mode=0o700)
    runtime.write_cfg(stage / "cfg", POLICY, settings=codex_rpc.configuration(POLICY), stage=stage)
    spec = jail.JailSpec(
        "canary-01",
        stage,
        (18,),
        POLICY.host.team_memory_max,
        POLICY.host.team_cpu_quota,
        binds=(
            jail.Bind(stage / "home", jail.JAIL_HOME, True),
            jail.Bind(stage / "lane", jail.JAIL_LANE, True),
            jail.Bind(stage / "cfg", jail.JAIL_CFG, False),
            jail.Bind(stage / "clock", jail.JAIL_CLOCK, False),
            jail.Bind(kit, jail.JAIL_KIT, False),
            jail.Bind(training, jail.JAIL_DATA + "/training", False),
        ),
    )
    atomic_json(
        stage / "stage.json",
        dict(
            schema="top40-v9-qualification-stage-v1",
            team=spec.team,
            token=token,
            kit=kit_id,
            data="empty-organizer-canary-mount",
            policy=policy_sha256(),
        ),
    )
    payload = dataclasses.asdict(spec)
    payload.update(schema="top40-v9-jail-spec-v1", stage=str(stage))
    payload["binds"] = [
        dict(source=str(b.source), target=b.target, writable=b.writable) for b in spec.binds
    ]
    atomic_json(out / "spec.json", payload)
    return spec


def _capture(spec, *, pin: Path, record: dict, out: Path, timeout: float):
    account = BudgetClock(
        out / "clock-state.json", team=spec.team, round_id="qualification", budget_seconds=timeout
    )
    clock_root = next(b.source for b in spec.binds if b.target == jail.JAIL_CLOCK)
    account.start_segment("native-inventory", time.time())
    account.write_public(clock_root / "budget.json", time.time())
    capture = out / "inventory.json"
    request = runtime.SessionRequest(
        spec.team,
        "native-inventory",
        "No research or tool execution. This request only captures native tool schemas.",
        runtime.new_session_id(),
        False,
        "researcher",
        "max",
    )
    handle = None
    try:
        handle = runtime.launch(
            request,
            spec,
            policy=POLICY,
            cli=Path(record["cli"]["path"]),
            venv=Path(record["venv"]["path"]),
            toolchain=pin,
            confinement_probe=True,
            inventory_capture=capture,
            stream_log=out / "native.rpc.jsonl",
            stderr_log=out / "native.stderr",
        )
        deadline = time.monotonic() + timeout
        for _ in handle.events(heartbeat=0.1):
            if capture.is_file() or time.monotonic() >= deadline:
                break
    finally:
        if handle is not None:
            handle.kill()
            handle.wait(timeout=5)
        account.end_segment(time.time(), stall_seconds=0)
        account.write_public(clock_root / "budget.json", time.time())
    if not capture.is_file():
        raise RuntimeError("native runtime produced no qualified inventory before its bound")
    observed = json.loads(capture.read_text())
    if (
        observed.get("schema") != "top40-v9-native-inventory-capture-v1"
        or observed.get("implementation") != implementation_identity()
        or observed.get("policy") != policy_sha256()
        or observed.get("toolchain_sha256") != jail.sha256_file(pin)
        or observed.get("provider_inference") is not False
        or not observed.get("runtime_tools")
        or observed.get("tool_inventory_sha256") != digest(observed["runtime_tools"])
        or observed.get("offered_tools_sha256") != digest(observed["offered_tools"])
        or handle.poll() is None
    ):
        raise RuntimeError("incomplete, stale or unterminated native inventory capture")
    return dict(
        inventory=str(capture),
        tool_inventory_sha256=observed["tool_inventory_sha256"],
        runtime_exit_code=handle.returncode,
        stopped_after_capture=True,
        provider_inference=False,
    )


def _os_probe(spec, *, cli: Path, venv: Path, out: Path):
    def run(*args, **kwargs):
        completed = jail.run_in_jail(*args, **kwargs)
        for name, value in (("stdout", completed.stdout), ("stderr", completed.stderr)):
            path = out / ("os." + name)
            path.write_text(value or "")
            path.chmod(0o600)
        atomic_json(
            out / "os-process.json",
            dict(argv=completed.args, exit_code=completed.returncode),
        )
        return completed

    return probes.run_os_probe(spec, cli=cli, venv=venv, run=run)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("os", "inventory", "invalid-effort"):
        command = commands.add_parser(name)
        command.add_argument("--toolchain", type=Path, default=jail.TOOLCHAIN_RECORD)
        command.add_argument("--out", required=True, type=Path)
        if name != "invalid-effort":
            command.add_argument("--spec", type=Path)
        if name == "inventory":
            command.add_argument("--timeout", type=float, default=45)
            command.add_argument("--pin-inventory", action="store_true")
    args = parser.parse_args(argv)
    out, pin = args.out.absolute(), args.toolchain.absolute()
    if any(part in ("top40-v8", "top40v8", ".top40v8-stage") for part in out.parts):
        raise ValueError("V9 qualification cannot write into another edition")
    if args.command == "inventory" and not 5 <= args.timeout <= 120:
        raise ValueError("native inventory timeout must be between 5 and 120 seconds")
    record = jail.read_toolchain(pin)
    cli, venv = Path(record["cli"]["path"]), Path(record["venv"]["path"])
    if record.get("policy_sha256") != policy_sha256():
        raise ValueError("toolchain preparation is not bound to current V9 policy")
    jail.verify_pinned_cli(cli, version=POLICY.agents.cli_version, toolchain=pin)
    jail.verify_runtime_release(cli, version=POLICY.agents.cli_version, toolchain=pin)
    if jail.venv_report(venv) != record["venv"]:
        raise ValueError("participant Python or dependencies differ from the pinned toolchain")
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    began = dt.datetime.now(dt.UTC).isoformat()
    if args.command == "invalid-effort":
        result = probes.invalid_effort_probe(cli, out)
        passed = result["rejected_before_inference"]
    else:
        spec = workspace.read_spec(args.spec) if args.spec else _canary(out, venv / "bin/python")
        if re.fullmatch(r"canary-[0-9]{2}", spec.team) is None:
            raise ValueError("native qualification is restricted to organizer canaries")
        if args.command == "os":
            report = _os_probe(spec, cli=cli, venv=venv, out=out)
            result, passed = dataclasses.asdict(report), report.passed
        else:
            before = pin.read_bytes()
            (out / "toolchain.before.json").write_bytes(before)
            (out / "toolchain.before.json").chmod(0o600)
            result = _capture(spec, pin=pin, record=record, out=out, timeout=args.timeout)
            if pin.read_bytes() != before:
                raise ValueError("toolchain changed during native inventory qualification")
            if args.pin_inventory:
                record["tool_inventory_sha256"] = result["tool_inventory_sha256"]
                record["native_inventory_capture"] = dict(
                    path=result["inventory"],
                    sha256=jail.sha256_file(Path(result["inventory"])),
                    implementation=implementation_identity(),
                )
                jail.write_private_json(pin, record)
            result["inventory_pinned"] = args.pin_inventory
            passed = True
    receipt = dict(
        schema="top40-v9-bounded-native-qualification-v1",
        command=args.command,
        implementation=implementation_identity(),
        policy=policy_sha256(),
        started_at=began,
        completed_at=dt.datetime.now(dt.UTC).isoformat(),
        passed=bool(passed),
        result=result,
        complete_lifecycle=False,
        real_model_transport=False,
        activation_authorized=False,
    )
    atomic_json(out / "result.json", receipt)
    print(json.dumps(receipt, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
