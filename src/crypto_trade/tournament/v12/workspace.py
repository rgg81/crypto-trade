"""Prepare fresh V12 lanes from a verified kit and a strictly clipped training mount."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
from pathlib import Path

from crypto_trade.tournament.v9 import codex_rpc, jail, runtime
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.ipc_mailbox import prepare_mailbox
from crypto_trade.tournament.v9.store import CausalStore

from .export import verify_kit
from .paths import private_root
from .policy import ENGINE_POLICY, runtime_policy


def training_view(path, plan, *, synthetic=False):
    path = private_root(path, synthetic=synthetic)
    # Check the access boundary before opening any market array or table.
    manifest_path = path / "manifest.json"
    if manifest_path.is_symlink() or manifest_path.resolve() != manifest_path:
        raise ValueError("training manifest aliases are forbidden")
    fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not 0 < info.st_size <= 4_194_304
        ):
            raise ValueError("training manifest must be a bounded regular file")
        manifest = json.loads(stream.read(4_194_305))
    from .plan import utc

    if (
        manifest.get("kind") != "mount"
        or manifest.get("parent") != plan.data_sha256
        or utc(manifest.get("cut")) != plan.training.bounds[1]
    ):
        raise ValueError("a verified mount ending at the authorized training boundary is required")
    data = CausalStore.open(path)
    if data.end != plan.training.bounds[1] or data.start > plan.training.bounds[0]:
        raise ValueError("training mount coverage differs from the frozen plan")
    return data


def prepare_stage(
    team,
    *,
    token,
    stage_root,
    kit,
    training,
    plan,
    limits,
    outer,
    synthetic=False,
    round_number=1,
    roster=None,
):
    if (
        synthetic
        and re.fullmatch(r"canary-[0-9]{2}", team) is None
        or not synthetic
        and team not in ENGINE_POLICY.teams
    ):
        raise ValueError("synthetic fixtures require an organizer canary, never a participant")
    if re.fullmatch(r"[0-9a-f]{48}", token) is None:
        raise ValueError("fresh opaque V12 stage identity required")
    if type(round_number) is not int or not 1 <= round_number <= limits.rounds:
        raise ValueError("an authorized research round is required")
    root = private_root(stage_root, synthetic=synthetic)
    if not synthetic and root != Path.home() / ".top40v12-stage":
        raise ValueError("native V12 stages require their separate persistent root")
    kit, training = (
        private_root(kit, synthetic=synthetic),
        private_root(training, synthetic=synthetic),
    )
    if not kit.is_relative_to(root / "kits") or not training.is_relative_to(root / "training"):
        raise ValueError("kit and training must use the separate V12 shared stage roots")
    from .policy import policy_identity

    policy_id = policy_identity(limits, outer)
    kit_id = verify_kit(kit, expected_policy=policy_id, synthetic=synthetic)
    data = training_view(training, plan, synthetic=synthetic)
    if roster is None:
        if not synthetic:
            raise ValueError("freeze this team's provider before creating its participant lane")
        policy = runtime_policy(limits)
    else:
        roster.require_transport(team)
        policy = roster.team_policy(team, limits)
    stage = private_root(root / token, synthetic=synthetic)
    if stage.exists():
        raise ValueError("V12 stages are never silently reused")
    stage.mkdir(mode=0o700)
    for name in ("home", "lane", "clock"):
        (stage / name).mkdir(mode=0o700)
    for name in ("strategy", "research", "handoff", "reports"):
        (stage / "lane" / name).mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage, stage_root=root, namespace="t12")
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
        namespace="t12",
    )
    marker = dict(
        schema="top40-v12-stage-v1",
        participant=not synthetic,
        round=round_number,
        team=team,
        token=token,
        kit=kit_id,
        training=data.id,
        plan=plan.identity,
        policy=policy_id,
        provider=dataclasses.asdict(roster.assignments[team]) if roster is not None else None,
    )
    # Paths become strings only at the serialization boundary.
    marker["specification"] = digest(json.loads(json.dumps(dataclasses.asdict(spec), default=str)))
    atomic_json(stage / "stage.json", marker)
    return spec


def verify_stage(release, spec, number, expected=None):
    from .release import artifact
    from .service import file_entry

    if (
        type(spec) is not jail.JailSpec
        or spec.team not in ENGINE_POLICY.teams
        or spec.namespace != "t12"
        or spec.cpus != (18,)
        or spec.stage_root != Path.home() / ".top40v12-stage"
    ):
        raise ValueError("the qualified V12 team jail is required")
    stage = private_root(spec.stage, synthetic=release.synthetic)
    if (
        stage.parent != spec.stage_root
        or re.fullmatch(r"[0-9a-f]{48}", stage.name) is None
        or spec.memory_max != ENGINE_POLICY.host.team_memory_max
        or spec.cpu_quota != ENGINE_POLICY.host.team_cpu_quota
        or spec.workdir != jail.JAIL_LANE
    ):
        raise ValueError("stage location or resource profile differs from the V12 policy")
    marker = private_root(stage / "stage.json", synthetic=release.synthetic)
    entry = file_entry(marker) if expected is None else expected
    if entry["path"] != str(marker):
        raise ValueError("stage receipt path changed")
    saved = json.loads(artifact(entry, synthetic=release.synthetic).read_text())
    if (
        saved.get("schema") != "top40-v12-stage-v1"
        or saved.get("participant") is not True
        or saved.get("team") != spec.team
        or saved.get("round") != number
        or saved.get("token") != stage.name
        or saved.get("plan") != release.plan.identity
        or saved.get("policy") != release.policy
        or saved.get("provider") != dataclasses.asdict(release.roster.assignments[spec.team])
        or saved.get("specification")
        != digest(json.loads(json.dumps(dataclasses.asdict(spec), default=str)))
    ):
        raise ValueError("stage identity differs from the prepared release")
    kit = artifact(release.artifacts["kit"], synthetic=release.synthetic).parent
    training = [b.source for b in spec.binds if b.target == jail.JAIL_DATA + "/training"]
    if len(training) != 1:
        raise ValueError("exactly the authorized training mount is required")
    if not kit.is_relative_to(spec.stage_root / "kits") or not training[0].is_relative_to(
        spec.stage_root / "training"
    ):
        raise ValueError("V12 kit and training require their separate runtime roots")
    data = training_view(training[0], release.plan, synthetic=release.synthetic)
    if saved["training"] != data.id or saved["kit"] != verify_kit(
        kit, expected_policy=release.policy, synthetic=release.synthetic
    ):
        raise ValueError("prepared kit or training identity changed")
    from crypto_trade.tournament.v9.ipc_mailbox import MailboxEndpoint

    expected_binds = (
        jail.Bind(stage / "home", jail.JAIL_HOME, True),
        jail.Bind(stage / "lane", jail.JAIL_LANE, True),
        jail.Bind(stage / "cfg", jail.JAIL_CFG, False),
        jail.Bind(stage / "clock", jail.JAIL_CLOCK, False),
        jail.Bind(kit, jail.JAIL_KIT, False),
        jail.Bind(training[0], jail.JAIL_DATA + "/training", False),
        *MailboxEndpoint(stage, "t12").binds,
    )
    if tuple(spec.binds) != expected_binds:
        raise ValueError("stage contains an unauthorized data or host bind")
    return entry
