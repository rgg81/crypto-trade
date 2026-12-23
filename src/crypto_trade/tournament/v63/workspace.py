"""Fresh V14 OS-jail stages from a reviewed kit and an exactly clipped training mount."""

from __future__ import annotations

import dataclasses
import json
import re
import secrets
from pathlib import Path

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.ipc_mailbox import prepare_mailbox
from crypto_trade.tournament.v9.store import CausalStore

from .design import interval, utc, validate_design
from .export import verify_kit
from .paths import private_root
from .policy import engine_policy
from .runtime import require_runtime


def training_view(path, *, design, synthetic=False):
    path = private_root(path, synthetic=synthetic)
    manifest_path = path / "manifest.json"
    if (
        manifest_path.resolve() != manifest_path
        or not manifest_path.is_file()
        or manifest_path.stat().st_nlink != 1
    ):
        raise ValueError("a regular real clipped training manifest is required")
    manifest = json.loads(manifest_path.read_text())
    cutoff = interval(design["calendar"]["training"])[1]
    if (
        manifest.get("kind") != "mount"
        or manifest.get("parent") != design["data"]["identity"]
        or utc(manifest.get("cut")) != cutoff
    ):
        raise ValueError("participant data must be the exact authorized V14 training-only mount")
    store = CausalStore.open(path)
    if store.end != cutoff or store.start > interval(design["calendar"]["training"])[0]:
        raise ValueError("participant training coverage differs from the frozen V14 calendar")
    return store


def prepare_stage(
    team, *, design, stage_root, kit, training, number, synthetic=False, canary=False
):
    require_runtime()
    design = validate_design(design, require_frozen=not synthetic)
    if not synthetic and canary:
        raise ValueError("organizer diagnostic stages use a separately declared synthetic context")
    if canary:
        if team != "canary-01":
            raise ValueError("organizer canaries require their diagnostic actor identity")
    elif team not in {entry["team"] for entry in design["roster"]["assignments"]}:
        raise ValueError("unknown V14 participant")
    if type(number) is not int or not 1 <= number <= design["research_budget"]["rounds"]:
        raise ValueError("unknown V14 research round")
    root = private_root(Path(stage_root) / "anchor", synthetic=synthetic).parent
    if not synthetic and root != Path.home() / ".top40v63-stage":
        raise ValueError("V14 participants require their separate native stage root")
    kit, training = (
        private_root(kit, synthetic=synthetic),
        private_root(training, synthetic=synthetic),
    )
    if not kit.is_relative_to(root / "kits") or not training.is_relative_to(root / "training"):
        raise ValueError("kit and training require V14-owned isolated shared stage roots")
    kit_identity = verify_kit(kit, design=design)
    data = training_view(training, design=design, synthetic=synthetic)
    policy = engine_policy(design, team=None if canary else team)
    stage = root / secrets.token_hex(24)
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock"):
        (stage / name).mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage, stage_root=root, namespace="t36")
    jail.ensure_blanks(root)
    runtime.write_cfg(
        stage / "cfg",
        policy,
        settings=codex_rpc.configuration(policy, stage_root=root),
        stage=stage,
    )
    spec = jail.JailSpec(
        team,
        stage,
        tuple(policy.host.organizer_cpus),
        policy.host.team_memory_max,
        policy.host.team_cpu_quota,
        binds=(
            jail.Bind(stage / "home", jail.JAIL_HOME, True),
            jail.Bind(stage / "lane", jail.JAIL_LANE, True),
            jail.Bind(stage / "cfg", jail.JAIL_CFG, False),
            jail.Bind(stage / "clock", jail.JAIL_CLOCK, False),
            jail.Bind(kit, jail.JAIL_KIT, False),
            jail.Bind(training, jail.JAIL_DATA + "/training", False),
            *endpoint.binds,
        ),
        workdir=jail.JAIL_LANE,
        stage_root=root,
        namespace="t36",
    )
    return spec


def verify_stage(spec, *, design, number, synthetic=False):
    """Verify a stage specification matches the declared V14 design."""
    design = validate_design(design)
    if spec.team not in {entry["team"] for entry in design["roster"]["assignments"]}:
        raise ValueError("stage team not in V14 roster")
    if spec.cpus != tuple(design["runtime"]["cpu_ids"]):
        raise ValueError("V63 stages must run on the design runtime CPUs only")
    # Compare memory as string format (systemd format: "8192M")
    expected_memory = f"{design['execution']['strategy_runtime']['max_memory_mb']}M"
    if spec.memory_max != expected_memory:
        raise ValueError(f"stage memory limit must match design: expected {expected_memory}, got {spec.memory_max}")
    # CPU quota is a systemd quota string (e.g., "100%"), not cpu_seconds_per_decision
    expected_cpu_quota = "100%"
    if spec.cpu_quota != expected_cpu_quota:
        raise ValueError(f"stage CPU quota must match design: expected {expected_cpu_quota}, got {spec.cpu_quota}")
    # Blinding lives in the mount table: a stage must expose its own lane, the kit and the
    # clipped training window, and nothing else. Without this check a stage carrying an extra
    # bind to the raw generation still verifies, and the participant sees the future.
    expected_targets = {
        jail.JAIL_HOME,
        jail.JAIL_LANE,
        jail.JAIL_CFG,
        jail.JAIL_CLOCK,
        jail.JAIL_KIT,
        jail.JAIL_DATA + "/training",
    }
    for bind in spec.binds:
        if bind.target in expected_targets:
            continue
        # The mailbox socket lives inside the lane (or the home tree); a nested path there is
        # part of the declared layout. Anything else under the work tree is not.
        if bind.target.startswith((jail.JAIL_LANE + "/", jail.JAIL_HOME + "/")):
            continue
        if (
            bind.target.startswith("/work")
            or bind.target.startswith("/home/team")
            or bind.target == "/clock"
        ):
            raise ValueError("V14 stage bind target is outside the declared layout")
    for bind in spec.binds:
        if bind.target in (jail.JAIL_HOME, jail.JAIL_LANE, jail.JAIL_CFG, jail.JAIL_CLOCK):
            if not Path(bind.source).is_relative_to(Path(spec.stage_root)):
                raise ValueError("V14 stage exposes a path from outside its own stage root")