"""Fresh V9 stages over one shared, immutable kit and one clipped training view."""

from __future__ import annotations

import json
from pathlib import Path

from . import codex_rpc, jail, runtime
from .artifacts import atomic_json
from .export import verify_kit
from .ipc_mailbox import prepare_mailbox
from .policy import POLICY, policy_sha256
from .store import CausalStore


class WorkspaceError(ValueError):
    pass


def prepare_team(team, *, token, kit, training, windows):
    if team not in POLICY.teams and not team.startswith("canary-"):
        raise WorkspaceError("unknown edition team")
    if not token.isalnum() or len(token) < 16:
        raise WorkspaceError("a fresh opaque stage token is required")
    root = Path(jail.STAGE_ROOT)
    if (
        not root.is_absolute()
        or root.resolve() != root
        or any(
            (root / name).is_symlink() or (root / name).resolve() != root / name
            for name in ("kits", "training")
        )
    ):
        raise WorkspaceError("V9 shared stage roots must be real directories")
    kit, training = Path(kit).resolve(), Path(training).resolve()
    if not kit.is_relative_to(root / "kits") or not training.is_relative_to(root / "training"):
        raise WorkspaceError("kit and training mounts must be in V9 shared roots")
    kit_id = verify_kit(kit)
    data = CausalStore.open(training)
    if data.kind != "mount" or data.end != windows.edges["development"]:
        raise WorkspaceError("the participant mount must end before development")
    stage = root / token
    if stage.exists():
        raise WorkspaceError("stages are never silently reused")
    stage.mkdir(parents=True, mode=0o700)
    for name in ("home", "lane", "clock"):
        (stage / name).mkdir(mode=0o700)
    for name in ("strategy", "research", "handoff", "reports"):
        (stage / "lane" / name).mkdir(mode=0o700)
    endpoint = prepare_mailbox(stage)
    jail.ensure_blanks()
    runtime.write_cfg(stage / "cfg", POLICY, settings=codex_rpc.configuration(POLICY), stage=stage)
    spec = jail.JailSpec(
        team,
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
            *endpoint.binds,
        ),
        workdir=jail.JAIL_LANE,
    )
    atomic_json(
        stage / "stage.json",
        dict(
            schema="top40-v9-stage-v2",
            team=team,
            token=token,
            kit=kit_id,
            training=data.id,
            policy=policy_sha256(),
        ),
    )
    return spec


def read_spec(path):
    data = json.loads(Path(path).read_text())
    if data.get("schema") != "top40-v9-jail-spec-v1":
        raise WorkspaceError("invalid V9 jail specification")
    if "workdir" not in data:
        raise WorkspaceError("a serialized V9 jail specification needs an explicit workdir")
    return jail.JailSpec(
        data["team"],
        Path(data["stage"]),
        tuple(data["cpus"]),
        data["memory_max"],
        data["cpu_quota"],
        tuple(jail.Bind(Path(b["source"]), b["target"], b["writable"]) for b in data["binds"]),
        workdir=data["workdir"],
    )
