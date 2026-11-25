"""Fresh V13 OS-jail stages from a reviewed kit and an exactly clipped training mount."""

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
        raise ValueError("participant data must be the exact authorized V13 training-only mount")
    store = CausalStore.open(path)
    if store.end != cutoff or store.start > interval(design["calendar"]["training"])[0]:
        raise ValueError("participant training coverage differs from the frozen V13 calendar")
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
        raise ValueError("unknown V13 participant")
    if type(number) is not int or not 1 <= number <= design["research_budget"]["rounds"]:
        raise ValueError("unknown V13 research round")
    root = private_root(Path(stage_root) / "anchor", synthetic=synthetic).parent
    if not synthetic and root != Path.home() / ".top40v13-stage":
        raise ValueError("V13 participants require their separate native stage root")
    kit, training = (
        private_root(kit, synthetic=synthetic),
        private_root(training, synthetic=synthetic),
    )
    if not kit.is_relative_to(root / "kits") or not training.is_relative_to(root / "training"):
        raise ValueError("kit and training require V13-owned isolated shared stage roots")
    kit_identity = verify_kit(kit, design=design)
    data = training_view(training, design=design, synthetic=synthetic)
    policy = engine_policy(design, team=None if canary else team)
    stage = root / secrets.token_hex(24)
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock"):
        (stage / name).mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage, stage_root=root, namespace="t13")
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
        (18,),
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
        namespace="t13",
    )
    marker = dict(
        schema="top40-v13-stage-v1",
        team=team,
        round=number,
        participant=not synthetic and not canary,
        classification="synthetic" if synthetic else "actual_isolated_participant",
        design=digest(design),
        kit=kit_identity,
        training=data.id,
        token=stage.name,
        policy=digest(dataclasses.asdict(policy)),
        specification=digest(json.loads(json.dumps(dataclasses.asdict(spec), default=str))),
    )
    atomic_json(stage / "stage.json", marker)
    return spec


def verify_stage(spec, *, design, number, synthetic=False):
    if (
        type(spec) is not jail.JailSpec
        or spec.namespace != "t13"
        or spec.cpus != (18,)
        or spec.stage.parent != spec.stage_root
        or re.fullmatch(r"[a-f0-9]{48}", spec.stage.name) is None
    ):
        raise ValueError("a fresh V13-only CPU18 OS jail is required")
    stage = private_root(spec.stage, synthetic=synthetic)
    marker_path = stage / "stage.json"
    if marker_path.resolve() != marker_path or marker_path.stat().st_nlink != 1:
        raise ValueError("stage marker aliases are forbidden")
    marker = json.loads(marker_path.read_text())
    policy = engine_policy(design, team=spec.team)
    expected = dict(
        schema="top40-v13-stage-v1",
        team=spec.team,
        round=number,
        participant=not synthetic,
        classification="synthetic" if synthetic else "actual_isolated_participant",
        design=digest(design),
        token=stage.name,
        policy=digest(dataclasses.asdict(policy)),
        specification=digest(json.loads(json.dumps(dataclasses.asdict(spec), default=str))),
    )
    if any(marker.get(key) != value for key, value in expected.items()):
        raise ValueError("V13 stage source, policy, team, round or resource identity changed")
    binds = {bind.target: bind for bind in spec.binds}
    expected_targets = {
        jail.JAIL_HOME,
        jail.JAIL_LANE,
        jail.JAIL_CFG,
        jail.JAIL_CLOCK,
        jail.JAIL_KIT,
        jail.JAIL_DATA + "/training",
        "/work/lane/.t13-host",
        "/work/lane/.t13-host/inbox",
        "/work/lane/.t13-host/outbox",
    }
    writable = {jail.JAIL_HOME, jail.JAIL_LANE, "/work/lane/.t13-host/inbox"}
    if set(binds) != expected_targets or any(
        bind.writable != (target in writable) for target, bind in binds.items()
    ):
        raise ValueError("V13 jail exposes an unreviewed bind or wrong write boundary")
    for target, name in (
        (jail.JAIL_HOME, "home"),
        (jail.JAIL_LANE, "lane"),
        (jail.JAIL_CFG, "cfg"),
        (jail.JAIL_CLOCK, "clock"),
    ):
        if binds[target].source != stage / name:
            raise ValueError("a V13 jail bind crosses its own stage boundary")
    if marker["kit"] != verify_kit(binds[jail.JAIL_KIT].source, design=design):
        raise ValueError("V13 kit changed after stage preparation")
    data = training_view(
        binds[jail.JAIL_DATA + "/training"].source, design=design, synthetic=synthetic
    )
    if marker["training"] != data.id:
        raise ValueError("V13 training mount changed after stage preparation")
    if json.loads((stage / "cfg/settings.json").read_text()) != codex_rpc.configuration(
        policy, stage_root=spec.stage_root
    ):
        raise ValueError("V13 native settings drifted")
    return marker
