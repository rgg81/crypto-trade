"""Team workspace provisioning for Top-40 V8 (plan Task 28): one private stage per team.

A team works in ``STAGE_ROOT/<token>/``, its *stage*. Its jail binds parts of the stage and
nothing else of the host. The token is random (``secrets.token_hex(16)``). The token -> team map
is the organizer's alone: 0600, outside every stage, and the only place that pairs the two. No
path, file name or byte under the stage root names the team, and the lane's brief says "your
team".

Layout (``root`` is ``STAGE_ROOT/<token>``, mode 0700)::

    home/            the private HOME, writable                   -> /home/team
    lane/            the team's lane, writable                    -> /work/lane
                     TEAM-BRIEF.md, feedback/, thesis/, strategy/, runs/, research/,
                     candidates/, outbox/, submissions/, handoff/
    official-trials.jsonl  organizer-owned trial records, 0600, never bound into a participant jail
    cfg/             agents.json + settings.json, 0444, dir 0555  -> /home/team/.t8 (JAIL_CFG)
    kit/             the team kit, read-only                      -> /work/kit
    data/is-<id>/    a sealed copy of the IS mount                -> /work/data/is-<id>
    clock/           budget.json, published by the round runner  -> /clock
    stage.json       the stage manifest (organizer-side, never bound)

``home`` and ``lane`` sit side by side directly under the root. The jail hard-codes them
(``jail_argv``'s R-WRITABLE-SOURCES check, ``assert_home_untampered``), and so does
``runtime.write_cfg``. There is no ``work`` directory: :attr:`TeamStage.work` maps the jail's
``/work`` mount targets to their host sources. The IS mount keeps its ``is-<id>`` name under
``/work/data``, so the kit finds the single child there (``kit_eda.resolve_mount``). ``/work/data``
itself is never bound.

What provisioning guarantees, each pinned by a test:

- **The kit is built from committed bytes.** ``kit_build.materialise(dest)`` is called with no
  allow flag: a dirty tree or missing generated docs make it refuse, and that refusal propagates
  unchanged. The *reference* kit (``kit_manifest``, the kit the organizer built and A1 binds)
  must itself record a clean commit and hold the generated docs.
- **Every stage holds the reference kit, byte for byte.** The new kit must have the reference's
  *content* -- its files and their modes, modules, schema and policy (:func:`kit_content_sha256`) --
  whatever commit HEAD has moved to since. The only other difference a later commit can make is
  ``source.commit``, so the stage kit then carries the reference's own ``MANIFEST.json``: every file
  is verified to be the reference's, and every stage reports the one ``kit_sha256`` A1 binds.
  A kit whose content differs is refused; replacing a kit is a deliberate step
  (:func:`replace_stages`, which the round runner guards and journals).
- **Only an IS mount enters a stage.** Refused: a full generation (it holds the sealed holdout),
  a mount whose cut lies past the IS end, a mount frozen under another policy, and a directory not
  named after its own manifest. The mount is *copied*, not linked: no inode, and so no link count,
  is shared with the organizer's mount or another team's stage. The copy is sealed (files 0444,
  directories 0555) and verified against the mount's id before it is moved into place.
- **The cfg is the runtime's.** ``runtime.write_cfg(..., stage=root)``, where ``root`` is exactly
  :func:`jail_spec`'s ``JailSpec.stage``. It leaves the files 0444 in a 0555 directory, which is
  what ``runtime.assert_cfg_covered`` checks before every launch. A cfg already holding the bytes
  this checkout renders is left alone; a different one is refused unless ``replace_cfg=True``
  (Task 29's replace step), because the next session would load it.
- **The stage map is the organizer's.** It is written atomically, 0600, under a lock, outside the
  stage root, in a directory only this user can write. A map that cannot be read is never
  overwritten, and a real stage map never holds a rehearsal canary (or the reverse).
- **The stages of one map agree.** Under the lock, every other stage of the map must hold the
  same kit (``kit_sha256``) and the same IS mount as the one being provisioned.
- **Re-provisioning is idempotent.** The same inputs leave the same stage under the same token.
  Missing parts are rebuilt, and the kit and the mount are re-verified. Re-provisioning never
  replaces a stage's kit, mount or cfg: a different one is refused, as is a symlink planted in
  the lane or the HOME.
- **Orphans are reported, never removed.** A crash part-way through a new stage leaves a
  ``STAGE_ROOT/<token>`` that no map names; :func:`find_orphans` lists such entries.
- **Canaries stay in organizer directories.** :func:`plant_canaries` refuses any directory inside
  ``STAGE_ROOT`` (every stage and the shared toolchain live there) or inside the secrets.

The jail's venv is shared (``STAGE_ROOT/venv``, built by ``jail.build_jail_venv``). Provisioning
records its path and its byte-compilation requirement in the stage manifest, and never builds it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

from crypto_trade.tournament.v8 import jail, kit_build, runtime, store
from crypto_trade.tournament.v8.kit import (
    CANDIDATES,
    FEEDBACK,
    OUTBOX,
    RUNS,
    SUBMISSIONS,
    THESIS_DIR,
)
from crypto_trade.tournament.v8.ledger import OFFICIAL_LEDGER
from crypto_trade.tournament.v8.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v8.windows import utc

STAGE_SCHEMA = "top40-v8-stage-v1"
STAGE_MANIFEST = "stage.json"
# The stage's entries. HOME and LANE are what jail.py and runtime.write_cfg hard-code.
HOME = "home"
LANE = "lane"
CFG = "cfg"
KIT = "kit"
DATA = "data"
CLOCK = "clock"
STAGE_ENTRIES = (HOME, LANE, CFG, KIT, DATA, CLOCK, STAGE_MANIFEST)
TEAM_BRIEF = "TEAM-BRIEF.md"
# The lane's directories. The kit's own names are imported, so the two can never disagree.
LANE_DIRS = (
    FEEDBACK,
    THESIS_DIR,
    "strategy",
    RUNS,
    "research",
    CANDIDATES,
    OUTBOX,
    SUBMISSIONS,
    "handoff",
)
CANARY_PREFIX = "t8canary-"
# The carry from Task 16: worker starts are fast only when the venv was byte-compiled when built.
# ``uv sync --compile-bytecode`` cannot build the jail venv (it would install this project), so
# ``jail.build_jail_venv`` compiles and checks the bytecode itself.
VENV_BUILD = "uv pip install --compile-bytecode, then python -m compileall, every .pyc checked"
TOKEN_BYTES = 16

_TOKEN = re.compile(rf"[0-9a-f]{{{2 * TOKEN_BYTES}}}")
_MOUNT_ID = re.compile(r"[0-9a-f]{64}")
_MOUNT_NAME = re.compile(rf"{re.escape(store.MOUNT_PREFIX)}([0-9a-f]{{64}})")
_REHEARSAL_TEAM = re.compile(r"canary-[0-9]{2}")
_CHUNK = 1 << 20

TEAM_BRIEF_TEMPLATE = """\
# Team brief

This is your team's lane: the one place in this workspace you can write. It is mounted at
/work/lane and kept between sessions. Everything else you are given is read-only.

## Where things are

- /work/kit: the team kit. `t8` (on your PATH) runs every evaluation, check and submission;
  `t8sdk` is the strategy SDK and `t8eda` the exploratory reader. Start with
  /work/kit/docs/RULES.md and /work/kit/docs/PLAYBOOK.md.
- /work/data: the in-sample (IS) data mount, the single directory under /work/data. `t8 data`
  names and describes it.
- /clock/budget.json: your time budget. Every `t8` command prints the time left first.

## Your lane

- TEAM-BRIEF.md: this file.
- thesis/: your thesis drafts; `t8 thesis register` keeps each registered copy here.
- strategy/: strategy code in progress.
- research/: exploratory analysis and notes.
- runs/: one directory per `t8 eval`.
- candidates/: the frozen copy of each submitted strategy.
- submissions/: a receipt for every submission.
- outbox/: what the organizer collects: your latest submission, your thesis receipt, `t8 done`.
- feedback/: what the organizer returns to your team: thesis status, directives, your scorecard
  and the anonymous leaderboard.
- handoff/: notes for your next session; keep handoff/NOTES.md current.
Every official evaluation is recorded by the organizer's trial service outside your lane.
Use `t8 ledger` to inspect your team's official trial records.
"""


class WorkspaceError(RuntimeError):
    """A stage cannot be provisioned as asked, or a stage on disk is not what provisioning left."""


# --------------------------------------------------------------------------------------------------
# the stage


@dataclasses.dataclass(frozen=True)
class TeamStage:
    """One team's stage. Every path follows from ``root`` (``STAGE_ROOT/<token>``), so a stage can
    never describe another layout than the one the jail binds."""

    team: str
    token: str
    root: Path
    mount_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.team, str) or not jail._TEAM.fullmatch(self.team):
            raise ValueError(f"team id must match {jail._TEAM.pattern}: {self.team!r}")
        if not isinstance(self.token, str) or not _TOKEN.fullmatch(self.token):
            raise ValueError(f"a stage token is {2 * TOKEN_BYTES} lowercase hex digits")
        object.__setattr__(self, "root", Path(self.root))
        if not self.root.is_absolute() or self.root.name != self.token:
            raise ValueError(f"a stage root is an absolute STAGE_ROOT/<token>, not {self.root}")
        if not isinstance(self.mount_id, str) or not _MOUNT_ID.fullmatch(self.mount_id):
            raise ValueError(f"mount_id must be an IS mount id (64 hex digits): {self.mount_id!r}")

    @property
    def home(self) -> Path:
        return self.root / HOME

    @property
    def lane(self) -> Path:
        return self.root / LANE

    @property
    def cfg(self) -> Path:
        return self.root / CFG

    @property
    def kit(self) -> Path:
        return self.root / KIT

    @property
    def data(self) -> Path:
        """The directory holding the IS mount (never bound itself)."""

        return self.root / DATA

    @property
    def data_bind(self) -> Path:
        """The IS mount's copy: the source of the ``/work/data/is-<id>`` bind."""

        return self.data / f"{store.MOUNT_PREFIX}{self.mount_id}"

    @property
    def data_target(self) -> str:
        return f"{jail.JAIL_DATA}/{store.MOUNT_PREFIX}{self.mount_id}"

    @property
    def clock(self) -> Path:
        return self.root / CLOCK

    @property
    def ledger(self) -> Path:
        """``ledger.JAIL_LEDGER``'s host path: where the witness reads the team's ledger."""

        return self.root / OFFICIAL_LEDGER

    @property
    def manifest(self) -> Path:
        return self.root / STAGE_MANIFEST

    @property
    def work(self) -> dict[str, Path]:
        """The jail's ``/work`` as mount target -> host source: the kit, the IS mount and the
        lane. ``/work`` is the jail's own read-only root, never a directory of the stage."""

        return {
            jail.JAIL_KIT: self.kit,
            self.data_target: self.data_bind,
            jail.JAIL_LANE: self.lane,
        }


def _bind_layout(mount_id: str) -> tuple[tuple[str, str, bool], ...]:
    """Every bind a team's jail gets, as (source relative to the stage root, target, writable)."""

    mount = f"{store.MOUNT_PREFIX}{mount_id}"
    return (
        (KIT, jail.JAIL_KIT, False),
        (f"{DATA}/{mount}", f"{jail.JAIL_DATA}/{mount}", False),
        (LANE, jail.JAIL_LANE, True),
        (CLOCK, jail.JAIL_CLOCK, False),
        (CFG, jail.JAIL_CFG, False),
        (HOME, jail.JAIL_HOME, True),
    )


def jail_spec(stage: TeamStage, *, cpus: tuple[int, ...], policy: Policy = POLICY) -> jail.JailSpec:
    """The team's ``JailSpec``: kit, IS mount, clock and cfg read-only; the lane and the private
    HOME writable; nothing else of the stage. Memory and CPU quota are the policy's. CPUs the
    policy reserves for the host and the live desks are refused, and so is a stage whose writable
    sources leave the lane or overlap a read-only source (R-WRITABLE-SOURCES; ``jail_argv``
    checks it again at launch)."""

    reserved = sorted(set(cpus) & set(policy.host.host_cpus))
    if reserved:
        raise WorkspaceError(
            f"CPUs {reserved} are reserved for the host and the live desks "
            f"({policy.host.host_cpus}); a team jail never runs on them"
        )
    binds = tuple(
        jail.Bind(stage.root / source, target, writable)
        for source, target, writable in _bind_layout(stage.mount_id)
    )
    jail._check_writable_sources(
        stage.root,
        writable=[bind.source for bind in binds if bind.writable],
        read_only=[bind.source for bind in binds if not bind.writable],
        lane_binds=[
            bind.source for bind in binds if bind.writable and bind.target != jail.JAIL_HOME
        ],
    )
    return jail.JailSpec(
        team=stage.team,
        stage=stage.root,
        cpus=tuple(cpus),
        memory_max=policy.host.team_memory_max,
        cpu_quota=policy.host.team_cpu_quota,
        binds=binds,
    )


def team_settings() -> dict:
    """Organizer JSON for the complete Codex configuration, applied and verified through RPC.

    This is sealed organizer configuration, distinct from the protected CODEX_HOME/config.toml.
    Native agents and extensions are disabled; the tool sandbox writes only the lane.
    """

    return runtime.settings_json(writable=[jail.JAIL_LANE], deny_read=[])


def team_brief() -> str:
    """``TEAM-BRIEF.md``: where things are and what the lane holds. It never names the team, nor
    the mount (a later mount must not leave it pointing at a path that is gone): the same text for
    every stage, always."""

    return TEAM_BRIEF_TEMPLATE


# --------------------------------------------------------------------------------------------------
# inputs: the team, the IS mount, the reference kit


def check_team(team: str, policy: Policy, *, rehearsal: bool) -> None:
    """A real team is one of ``policy.teams``; a rehearsal provisions ``canary-NN`` teams only."""

    if not isinstance(team, str) or not jail._TEAM.fullmatch(team):
        raise WorkspaceError(f"team id must match {jail._TEAM.pattern}: {team!r}")
    canary = _REHEARSAL_TEAM.fullmatch(team) is not None
    if rehearsal and not canary:
        raise WorkspaceError(f"a rehearsal provisions canary-NN teams only, not {team}")
    if not rehearsal and canary:
        raise WorkspaceError(
            f"{team} is a rehearsal team: provision it with rehearsal=True and a rehearsal map"
        )
    if not rehearsal and team not in policy.teams:
        raise WorkspaceError(f"{team} is not one of the policy's teams")


def mount_refusal(manifest: Mapping, policy: Policy) -> str | None:
    """Why a frozen directory's manifest may not enter a team stage, or ``None``. Only an IS mount
    may: cut (and ending) at or before the IS end, frozen under ``policy``."""

    kind = manifest.get("kind")
    if kind != "mount":
        return (
            f"a {kind} is not an IS mount: a generation holds the sealed holdout and never "
            "enters a team stage"
        )
    is_end = utc(policy.windows.holdout_start)
    for field in ("cut", "end"):
        try:
            value = store.parse_time(manifest.get(field))
        except (TypeError, ValueError):
            value = None
        if value is None or value > is_end:
            return (
                f"its {field} {manifest.get(field)} is not at or before the IS end {is_end}: a "
                "team would see the holdout"
            )
    frozen, running = manifest.get("policy_sha256"), policy_sha256(policy)
    if frozen != running:
        return (
            f"it was frozen under policy {str(frozen)[:12]}, but provisioning runs policy "
            f"{running[:12]}: rebuild the mount under this policy (R-FINAL-POLICY)"
        )
    return None


def check_mount(mount_root: Path, policy: Policy) -> tuple[str, dict]:
    """``(mount id, manifest)`` of the IS mount directory ``mount_root`` (named ``is-<id>``).

    Checks the name, the manifest and :func:`mount_refusal`. The files themselves are verified on
    the stage's copy, which is what the jail binds."""

    root = Path(mount_root)
    match = _MOUNT_NAME.fullmatch(root.name)
    if match is None:
        raise WorkspaceError(
            f"{root} is not an IS mount directory (is-<id>): pass the mount itself, never a "
            "generation or a directory of mounts"
        )
    if root.is_symlink() or not root.is_dir():
        raise WorkspaceError(f"the IS mount {root} must be a real directory")
    try:
        manifest, manifest_id = store.read_manifest(root)
    except store.GenerationError as error:
        raise WorkspaceError(f"the IS mount {root} cannot be read: {error}") from error
    if manifest_id != match.group(1):
        raise WorkspaceError(
            f"{root} holds manifest {manifest_id}, not the one it is named after: it was "
            "modified, or it is another directory"
        )
    refusal = mount_refusal(manifest, policy)
    if refusal is not None:
        raise WorkspaceError(f"{root}: {refusal}")
    return manifest_id, manifest


KIT_CONTENT_KEYS = ("schema", "files", "modes", "modules", "policy_sha256")


def kit_content_sha256(manifest: Mapping) -> str:
    """A kit's content identity: the digest of its ``MANIFEST.json`` minus ``source`` (the commit it
    was read from) and ``kit_sha256``. Two kits with the same files, modes (``bin/t8``'s
    executable bit: gaps fix round 4, R5), modules, schema and policy share it, whichever commit
    each was materialised at. ``kit_build.verify_kit`` checks the files on disk have those
    modes."""

    covered = {key: manifest.get(key) for key in KIT_CONTENT_KEYS}
    body = json.dumps(covered, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode()).hexdigest()


def _kit_manifest(root: Path) -> dict:
    return json.loads((Path(root) / kit_build.MANIFEST).read_text(encoding="utf-8"))


def reference_kit(kit_manifest: Path, policy: Policy) -> tuple[kit_build.KitManifest, dict]:
    """The reference kit (its directory, or its ``MANIFEST.json``), verified, with its manifest.

    It must run ``policy``, record a clean commit (``source.commit`` set, ``source.dirty`` empty:
    a reference built with ``allow_dirty`` never reaches a team) and hold every generated doc. A
    kit that does not verify raises ``kit_build.KitBuildError``."""

    path = Path(kit_manifest)
    root = path.parent if path.name == kit_build.MANIFEST else path
    reference = kit_build.verify_kit(root)
    body = _kit_manifest(root)
    frozen, running = body.get("policy_sha256"), policy_sha256(policy)
    if frozen != running:
        raise WorkspaceError(
            f"the reference kit {root} runs policy {str(frozen)[:12]}, but provisioning runs "
            f"policy {running[:12]}"
        )
    source = body.get("source")
    if (
        not isinstance(source, Mapping)
        or not isinstance(source.get("commit"), str)
        or source.get("dirty") != []
    ):
        raise WorkspaceError(
            f"the reference kit {root} was not built from a clean commit (source {source!r}): "
            "only a kit materialised from committed bytes reaches a team"
        )
    missing = [name for name in kit_build.DOC_NAMES if f"docs/{name}" not in reference.files]
    if missing:
        raise WorkspaceError(f"the reference kit {root} lacks the generated docs {missing}")
    return reference, body


# --------------------------------------------------------------------------------------------------
# the stage map


def read_stage_map(path: Path, *, missing_ok: bool = False) -> dict[str, str]:
    """The organizer's token -> team map. Refused: anything but a regular file of this user's,
    mode 0600, holding a JSON object of stage tokens to distinct team ids. ``missing_ok`` turns
    an absent map into ``{}``."""

    path = Path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise WorkspaceError(f"no stage map at {path}") from None
    except OSError as error:
        raise WorkspaceError(
            f"the stage map {path} cannot be opened ({error.strerror}); it must be a regular file"
        ) from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(f"the stage map {path} is not a regular file")
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.getuid() or mode != 0o600:
            raise WorkspaceError(
                f"the stage map {path} must be this user's with mode 0600, not {mode:04o}: it "
                "pairs every token with its team"
            )
        data = handle.read()
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise WorkspaceError(f"the stage map {path} is not readable JSON: {error}") from None
    if not isinstance(raw, dict):
        raise WorkspaceError(f"the stage map {path} must be a JSON object mapping token -> team")
    seen: set[str] = set()
    for token, team in raw.items():
        if not _TOKEN.fullmatch(token):
            raise WorkspaceError(f"the stage map {path} holds a key that is no stage token")
        if not isinstance(team, str) or not jail._TEAM.fullmatch(team):
            raise WorkspaceError(f"the stage map {path} holds a value that is no team id")
        if team in seen:
            raise WorkspaceError(f"the stage map {path} names {team} more than once")
        seen.add(team)
    return dict(raw)


def _map_location(stage_map: Path, stage_root: Path) -> Path:
    """The stage map's absolute path: outside the (resolved) stage root, in a directory that,
    if it exists, is this user's and writable by nobody else."""

    path = Path(os.path.abspath(stage_map))
    if jail._is_relative(path.parent.resolve() / path.name, stage_root):
        raise WorkspaceError(
            f"the stage map {path} must live outside STAGE_ROOT ({stage_root}): it names every team"
        )
    if path.parent.exists():
        _check_private_parent(path.parent)
    return path


def _check_private_parent(directory: Path) -> None:
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError(f"the stage map's directory {directory} is not a directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise WorkspaceError(
            f"the stage map's directory {directory} is writable by group or others, or not this "
            "user's: whoever can write it can replace the map"
        )


def _ensure_map_dir(path: Path) -> None:
    """Create the map's directory (0700) unless it exists; a concurrent creator is no error."""

    try:
        path.parent.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        pass
    else:
        path.parent.chmod(0o700)
    _check_private_parent(path.parent)


@contextlib.contextmanager
def _locked(stage_map: Path) -> Iterator[None]:
    """Serialise provisioning on one stage map (a lock file beside it)."""

    lock = stage_map.with_name(f".{stage_map.name}.lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def _check_one_kind(mapping: Mapping[str, str], path: Path, *, rehearsal: bool) -> None:
    canaries = sorted(team for team in mapping.values() if _REHEARSAL_TEAM.fullmatch(team))
    if rehearsal and len(canaries) != len(mapping):
        raise WorkspaceError(
            f"the stage map {path} holds real teams: a rehearsal keeps its own stage map"
        )
    if not rehearsal and canaries:
        raise WorkspaceError(
            f"the stage map {path} holds rehearsal stages ({', '.join(canaries)}): real teams get "
            "their own stage map"
        )


def _new_token(stage_root: Path, mapping: Mapping[str, str]) -> str:
    while True:
        token = secrets.token_hex(TOKEN_BYTES)
        if token not in mapping and not os.path.lexists(stage_root / token):
            return token


# --------------------------------------------------------------------------------------------------
# files


def _replace_private(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data`` (0600): a fresh temporary file beside it, fsynced
    and renamed over it -- never written through a link -- then the directory fsynced."""

    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.partial")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    jail._fsync_dir(path.parent)


def _write_new(path: Path, data: bytes, mode: int) -> None:
    """Create ``path`` (it must not exist, and is never followed) holding ``data``."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fchmod(handle.fileno(), mode)
        os.fsync(handle.fileno())


def _real_dir(path: Path, *, create_mode: int | None) -> bool:
    """``path`` is a real directory, never a symlink. A missing one is created with
    ``create_mode`` (``None``: refused). Returns whether it was created."""

    try:
        info = path.lstat()
    except FileNotFoundError:
        if create_mode is None:
            raise WorkspaceError(f"{path} is missing") from None
        path.mkdir(mode=create_mode)
        path.chmod(create_mode)
        return True
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError(f"tampering: {path} is not a real directory")
    return False


def _remove_tree(path: Path) -> None:
    """Remove a tree provisioning made, read-only directories included (links never followed)."""

    path = Path(path)
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    for directory, _, _ in os.walk(path):
        os.chmod(directory, stat.S_IRWXU)
    shutil.rmtree(path)


def _assert_never_names(team: str, paths: Sequence[Path], texts: Mapping[str, str]) -> None:
    """Nothing provisioning writes under the stage root names the team."""

    needle = team.encode("utf-8")
    for label, text in texts.items():
        if needle in text.encode("utf-8"):
            raise WorkspaceError(f"{label} names the team: nothing under the stage root may")
    for root in paths:
        files = [root] if root.is_file() else sorted(root.rglob("*"))
        for path in files:
            named = needle in path.name.encode("utf-8")
            if named or (path.is_file() and not path.is_symlink() and needle in path.read_bytes()):
                raise WorkspaceError(f"{path} names the team: nothing under the stage root may")


# --------------------------------------------------------------------------------------------------
# the parts of a stage


def _ensure_lane(lane: Path, brief: str) -> None:
    """The lane's directories and ``TEAM-BRIEF.md``. What the team wrote is left alone; a
    symlink where a lane directory or the brief should be is tampering (the organizer writes
    feedback there)."""

    _real_dir(lane, create_mode=0o700)
    for name in LANE_DIRS:
        _real_dir(lane / name, create_mode=0o700)
    path = lane / TEAM_BRIEF
    try:
        info = path.lstat()
    except FileNotFoundError:
        _write_new(path, brief.encode("utf-8"), 0o644)
        return
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceError(f"tampering: {path} is not a regular file")


def _adopt_reference_manifest(dest: Path, reference: kit_build.KitManifest) -> None:
    """Give a kit whose every file is the reference's the reference's own ``MANIFEST.json``."""

    os.chmod(dest, 0o755)
    try:
        target = dest / kit_build.MANIFEST
        temporary = dest / f".{kit_build.MANIFEST}.{secrets.token_hex(8)}.partial"
        try:
            _write_new(temporary, (reference.root / kit_build.MANIFEST).read_bytes(), 0o444)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        os.chmod(dest, 0o555)


def _ensure_kit(dest: Path, reference: kit_build.KitManifest, reference_body: Mapping) -> None:
    """A new (or missing) kit is materialised from committed bytes at HEAD; its refusals
    propagate. Its content must be the reference's (:func:`kit_content_sha256`). When only the
    commit differs -- HEAD moved on without touching the kit -- it takes the reference's manifest,
    so the stage holds the reference kit byte for byte. An existing kit is re-verified and must
    carry the reference's ``kit_sha256``; it is never replaced.

    The kit is materialised aside (``.<name>.repair-<hex>`` beside ``dest``) and renamed into place
    only once it verifies as the reference kit, its manifest adopted. A crash before the rename
    leaves no kit at ``dest``, so the next run repairs it again (and removes the leftover); a kit
    left at ``dest`` carrying HEAD's manifest would be refused by every later run (a wedged
    stage)."""

    if not os.path.lexists(dest):
        for leftover in dest.parent.glob(f".{dest.name}.repair-*"):
            _remove_tree(leftover)
        aside = dest.parent / f".{dest.name}.repair-{secrets.token_hex(4)}"
        try:
            kit_build.materialise(aside)
            built = kit_build.verify_kit(aside)
            content = kit_content_sha256(_kit_manifest(aside))
            if content != kit_content_sha256(reference_body):
                raise WorkspaceError(
                    f"the kit this checkout materialises (content {content[:12]}) is not the "
                    f"reference kit {reference.kit_sha256[:12]} ({reference.root}): its files, "
                    "modules or policy differ, and a stage only ever holds the reference kit"
                )
            if built.kit_sha256 != reference.kit_sha256:
                _adopt_reference_manifest(aside, reference)
            # verify_kit re-hashes every file against the adopted manifest: it holds only if
            # every file really is the reference's.
            adopted = kit_build.verify_kit(aside)
            if adopted.kit_sha256 != reference.kit_sha256:
                raise WorkspaceError(f"{dest} does not verify as the reference kit")
            os.rename(aside, dest)
        except BaseException:
            _remove_tree(aside)
            raise
        return
    _real_dir(dest, create_mode=None)
    present = kit_build.verify_kit(dest)
    if present.kit_sha256 != reference.kit_sha256:
        raise WorkspaceError(
            f"{dest} holds kit {present.kit_sha256[:12]}, not the reference kit "
            f"{reference.kit_sha256[:12]}: re-provisioning never replaces a stage's kit"
        )


def _copy_file(source: Path, dest: Path) -> None:
    try:
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        raise WorkspaceError(f"{source} cannot be copied ({error.strerror})") from None
    with os.fdopen(source_fd, "rb") as reader:
        if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
            raise WorkspaceError(f"{source} is not a regular file; a mount holds only those")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(dest, flags, 0o600), "wb") as writer:
            shutil.copyfileobj(reader, writer, _CHUNK)
            writer.flush()
            os.fsync(writer.fileno())


def _copy_mount(source: Path, dest: Path) -> None:
    """Copy the mount's tree (regular files and directories only), then seal it: files 0444,
    directories 0555, deepest first."""

    dest.mkdir(mode=0o700)
    for directory, subdirs, files in os.walk(source):
        base = Path(directory)
        into = dest / base.relative_to(source)
        for name in subdirs:
            if (base / name).is_symlink():
                raise WorkspaceError(f"{base / name} is a symbolic link; a mount holds none")
            (into / name).mkdir(mode=0o700)
        for name in files:
            _copy_file(base / name, into / name)
    for directory, _, files in os.walk(dest, topdown=False):
        for name in files:
            os.chmod(Path(directory) / name, 0o444)
        os.chmod(directory, 0o555)


def _verify_mount(path: Path, mount_id: str) -> None:
    try:
        manifest = store.verify_root(path, expected_id=mount_id)
    except (store.GenerationError, OSError) as error:
        raise WorkspaceError(f"{path} is not the IS mount {mount_id}: {error}") from error
    if manifest["kind"] != "mount":
        raise WorkspaceError(f"{path} is a {manifest['kind']}, not an IS mount")


def _ensure_data(data: Path, mount_root: Path, mount_id: str) -> None:
    """``data/is-<id>``: a sealed, verified copy of the IS mount, the only entry of ``data``
    (0555). An existing copy is re-verified; another mount there is never replaced."""

    name = f"{store.MOUNT_PREFIX}{mount_id}"
    _real_dir(data, create_mode=0o700)
    entries = sorted(os.listdir(data))
    partial_prefix = f".{store.MOUNT_PREFIX}"
    leftovers = [entry for entry in entries if entry.startswith(partial_prefix)]
    others = [entry for entry in entries if entry != name and entry not in leftovers]
    if others:
        raise WorkspaceError(
            f"{data} holds {others}, not only the IS mount {name}: re-provisioning never "
            "replaces a stage's IS mount"
        )
    target = data / name
    if leftovers or name not in entries:
        os.chmod(data, 0o700)
        try:
            for leftover in leftovers:  # an interrupted copy: the organizer's own debris
                _remove_tree(data / leftover)
            if name not in entries:
                partial = data / f".{name}.partial-{secrets.token_hex(4)}"
                try:
                    _copy_mount(mount_root, partial)
                    _verify_mount(partial, mount_id)
                    os.rename(partial, target)
                except BaseException:
                    _remove_tree(partial)
                    raise
        finally:
            os.chmod(data, 0o555)
        if name not in entries:
            return
    _real_dir(target, create_mode=None)
    _verify_mount(target, mount_id)
    if stat.S_IMODE(data.lstat().st_mode) != 0o555:
        os.chmod(data, 0o555)


def _stage_manifest(
    stage: TeamStage,
    *,
    rehearsal: bool,
    reference: Mapping,
    mount_manifest: Mapping,
    policy: Policy,
    cfg: Mapping[str, Path],
) -> dict:
    """``stage.json``: what the stage was provisioned from, and nothing that names the team."""

    source = reference.get("source")
    return {
        "schema": STAGE_SCHEMA,
        "token": stage.token,
        "rehearsal": rehearsal,
        "layout": {
            "home": HOME,
            "lane": LANE,
            "cfg": CFG,
            "kit": KIT,
            "data": f"{DATA}/{store.MOUNT_PREFIX}{stage.mount_id}",
            "clock": CLOCK,
            "ledger": OFFICIAL_LEDGER,
        },
        "binds": [
            {"source": source_path, "target": target, "writable": writable}
            for source_path, target, writable in _bind_layout(stage.mount_id)
        ],
        "kit": {
            "kit_sha256": reference["kit_sha256"],
            "content_sha256": kit_content_sha256(reference),
            "commit": source.get("commit") if isinstance(source, Mapping) else None,
        },
        "mount": {
            "id": stage.mount_id,
            "parent": mount_manifest["parent"],
            "cut": mount_manifest["cut"],
        },
        "policy_sha256": policy_sha256(policy),
        "cfg": {name: jail.sha256_file(path) for name, path in sorted(cfg.items())},
        "venv": {
            "path": str(Path(jail.STAGE_ROOT) / "venv"),
            "compile_bytecode": True,
            "build": (
                f"byte-compiled when built, never on first import ({VENV_BUILD}): "
                "jail.build_jail_venv installs the uv.lock pins and never this project, so "
                "uv sync cannot build it"
            ),
            "built_by_provisioning": False,
        },
    }


def cfg_bodies(policy: Policy) -> dict[str, bytes]:
    """The bytes ``runtime.write_cfg`` writes for a team stage (a test pins the two together)."""

    payloads = {"agents.json": runtime.agents_json(policy), "settings.json": team_settings()}
    return {
        name: (
            json.dumps(payload, indent=2, sort_keys=True, allow_nan=False, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        for name, payload in payloads.items()
    }


def _ensure_cfg(stage: TeamStage, policy: Policy, *, replace: bool) -> dict[str, Path]:
    """The cfg directory, written by ``runtime.write_cfg`` only when needed.

    Left alone when both files hold exactly the bytes this checkout renders, 0444 with one link,
    in a 0555 directory. A file holding other bytes -- the prompts or the settings changed in the
    repository since -- is refused unless ``replace``: the next session would load it, so it is a
    deliberate replace step (Task 29), never a side effect of re-provisioning."""

    bodies = cfg_bodies(policy)
    present: dict[str, bytes] = {}
    settled = os.path.lexists(stage.cfg)
    if settled:
        _real_dir(stage.cfg, create_mode=None)
        settled = stat.S_IMODE(stage.cfg.lstat().st_mode) == 0o555
    for name in runtime.CFG_FILES:
        path = stage.cfg / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            settled = False
            continue
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(f"tampering: {path} is not a regular file")
        present[name] = path.read_bytes()
        settled = settled and stat.S_IMODE(info.st_mode) == 0o444 and info.st_nlink == 1
    differing = sorted(name for name, data in present.items() if data != bodies[name])
    if differing and not replace:
        raise WorkspaceError(
            f"{stage.cfg} holds another {', '.join(differing)} than this checkout renders: "
            "re-provisioning never replaces a stage's cfg (replace_cfg=True is the deliberate "
            "replace step, between sessions)"
        )
    if differing or not settled:
        runtime.write_cfg(stage.cfg, policy, settings=team_settings(), stage=stage.root)
    return {name: stage.cfg / name for name in runtime.CFG_FILES}


def _read_stage_manifest(root: Path, token: str) -> dict:
    path = Path(root) / STAGE_MANIFEST
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as error:
        raise WorkspaceError(f"the stage manifest {path} cannot be read: {error}") from None
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != STAGE_SCHEMA
        or manifest.get("token") != token
        or not isinstance(manifest.get("kit"), dict)
        or not isinstance(manifest.get("mount"), dict)
    ):
        raise WorkspaceError(f"{path} is not the {STAGE_SCHEMA} manifest of its stage")
    return manifest


def _check_siblings(
    mapping: Mapping[str, str],
    team: str,
    path: Path,
    *,
    stage_root: Path,
    kit_sha256: str,
    mount_id: str,
) -> None:
    """Every other stage of the map holds this kit and this IS mount: one map, one kit, one mount.
    A mapped stage that is gone, or has no manifest yet, is skipped (its own re-provisioning
    rebuilds it); a manifest that cannot be read is refused."""

    for token, other in sorted(mapping.items(), key=lambda item: item[1]):
        if other == team:
            continue
        try:
            manifest = _read_stage_manifest(stage_root / token, token)
        except FileNotFoundError:
            continue
        held_kit, held_mount = manifest["kit"].get("kit_sha256"), manifest["mount"].get("id")
        if held_kit != kit_sha256 or held_mount != mount_id:
            raise WorkspaceError(
                f"the stages of {path} hold kit {str(held_kit)[:12]} and IS mount "
                f"{str(held_mount)[:12]} ({other}), but this provisioning asks for kit "
                f"{kit_sha256[:12]} and IS mount {mount_id[:12]}: every team of a map runs one "
                "kit on one mount"
            )


def _write_stage_manifest(path: Path, manifest: Mapping) -> None:
    body = (json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    if path.is_symlink():
        raise WorkspaceError(f"tampering: {path} is a symlink")
    if path.exists() and path.read_bytes() == body:
        return  # idempotent: never rewritten when nothing changed
    _replace_private(path, body)


def _populate(
    stage: TeamStage,
    *,
    mount_root: Path,
    mount_manifest: Mapping,
    reference: kit_build.KitManifest,
    reference_body: Mapping,
    policy: Policy,
    rehearsal: bool,
    replace_cfg: bool,
) -> None:
    """Build, or verify and repair, every part of ``stage``."""

    os.chmod(stage.root, 0o700)
    _real_dir(stage.home, create_mode=0o700)
    _real_dir(stage.lane, create_mode=0o700)
    try:
        jail.assert_home_untampered(stage.root)
    except jail.JailError as error:
        raise WorkspaceError(str(error)) from error
    if stage.ledger.is_symlink():
        raise WorkspaceError("official trial ledger cannot be a symlink")
    if not stage.ledger.exists():
        fd = os.open(stage.ledger, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    if not stat.S_ISREG(stage.ledger.lstat().st_mode):
        raise WorkspaceError("official trial ledger must be a regular file")
    brief = team_brief()
    _assert_never_names(stage.team, (), {TEAM_BRIEF: brief})
    _ensure_lane(stage.lane, brief)
    _real_dir(stage.clock, create_mode=0o755)
    _ensure_kit(stage.kit, reference, reference_body)
    _ensure_data(stage.data, mount_root, stage.mount_id)
    cfg = _ensure_cfg(stage, policy, replace=replace_cfg)
    manifest = _stage_manifest(
        stage,
        rehearsal=rehearsal,
        reference=reference_body,
        mount_manifest=mount_manifest,
        policy=policy,
        cfg=cfg,
    )
    _assert_never_names(
        stage.team, (stage.kit, stage.cfg), {STAGE_MANIFEST: json.dumps(manifest, sort_keys=True)}
    )
    _write_stage_manifest(stage.manifest, manifest)


# --------------------------------------------------------------------------------------------------
# provisioning


def provision(
    team: str,
    *,
    mount_root: Path,
    kit_manifest: Path,
    policy: Policy,
    stage_map: Path,
    rehearsal: bool = False,
    replace_cfg: bool = False,
) -> TeamStage:
    """Provision ``team``'s stage under ``STAGE_ROOT`` and record its token in ``stage_map``.

    ``mount_root`` is the IS mount directory (``is-<id>``). ``kit_manifest`` is the reference
    kit, as a directory or its ``MANIFEST.json``. ``rehearsal`` provisions a ``canary-NN`` team
    into a rehearsal stage map. ``replace_cfg`` lets a re-provisioning rewrite a cfg that differs
    from what this checkout renders (Task 29's replace step, between sessions only).

    Everything from reading the map to writing it runs under the map's lock, so concurrent
    provisioners serialise: one token per team, every team kept. A new team gets a fresh random
    token. Its stage is recorded in the map only once complete, and a stage that fails half-way
    is removed. A team already in the map keeps its token, and its stage is verified and repaired
    in place (see the module docstring). Every other stage of the map must hold the same kit and
    IS mount.

    Raises :class:`WorkspaceError` for whatever provisioning itself refuses. The kit build's
    ``kit_build.KitBuildError`` (a dirty tree, missing docs, a kit that does not verify) and the
    jail's ``JailError`` (an unsafe ``STAGE_ROOT``, overlapping sources) propagate unchanged.
    """

    check_team(team, policy, rehearsal=rehearsal)
    stage_root = Path(jail.STAGE_ROOT)
    map_path = _map_location(stage_map, jail._check_stage_root())
    mount_id, mount_manifest = check_mount(mount_root, policy)
    reference, reference_body = reference_kit(kit_manifest, policy)
    _ensure_map_dir(map_path)
    jail._private_dir(stage_root)
    with _locked(map_path):
        mapping = read_stage_map(map_path, missing_ok=True)
        _check_one_kind(mapping, map_path, rehearsal=rehearsal)
        _check_siblings(
            mapping,
            team,
            map_path,
            stage_root=stage_root,
            kit_sha256=reference.kit_sha256,
            mount_id=mount_id,
        )
        token = next((key for key, name in mapping.items() if name == team), None)
        fresh = token is None
        if token is None:
            token = _new_token(stage_root, mapping)
        stage = TeamStage(team=team, token=token, root=stage_root / token, mount_id=mount_id)
        created = _real_dir(stage.root, create_mode=0o700)
        try:
            _populate(
                stage,
                mount_root=Path(mount_root),
                mount_manifest=mount_manifest,
                reference=reference,
                reference_body=reference_body,
                policy=policy,
                rehearsal=rehearsal,
                replace_cfg=replace_cfg,
            )
            if fresh:
                _replace_private(
                    map_path,
                    (
                        json.dumps({**mapping, token: team}, indent=2, sort_keys=True) + "\n"
                    ).encode(),
                )
        except BaseException:
            if created:
                _remove_tree(stage.root)
            raise
    return stage


def load_stages(stage_map: Path) -> dict[str, TeamStage]:
    """Every provisioned stage of ``stage_map`` as ``{team: TeamStage}``, read from the map and
    each stage's manifest (nothing is re-verified: :func:`provision` does that)."""

    stage_root = Path(jail.STAGE_ROOT)
    stages: dict[str, TeamStage] = {}
    for token, team in sorted(read_stage_map(stage_map).items(), key=lambda item: item[1]):
        try:
            manifest = _read_stage_manifest(stage_root / token, token)
        except FileNotFoundError:
            raise WorkspaceError(f"{team}'s stage has no manifest: provision it again") from None
        stages[team] = TeamStage(
            team=team, token=token, root=stage_root / token, mount_id=manifest["mount"]["id"]
        )
    return stages


def find_orphans(stage_maps: Sequence[Path]) -> list[Path]:
    """Entries of ``STAGE_ROOT`` that no map in ``stage_maps`` names, besides the shared
    toolchain: a stage whose provisioning died before its map entry was written, or anything else
    that does not belong there. Pass *every* map in use (the real one and the rehearsal's): a
    stage of a map left out is reported too.

    Reported, never removed: a stage that is not where it should be is evidence, and deleting it is
    the organizer's call.

    Runs only while no provisioner is active (Task 28 review): a stage being provisioned exists
    before its map entry, and would be reported. Every map's provisioning lock is taken, without
    waiting, for the whole scan -- refused (``WorkspaceError``) while a provisioner holds one,
    and no provisioner of these maps starts until the scan is over."""

    maps = sorted({os.path.abspath(path): Path(path) for path in stage_maps}.items())
    for _, stage_map in maps:
        read_stage_map(stage_map)  # every map must exist before any lock file is made
    with contextlib.ExitStack() as held:
        for _, stage_map in maps:
            held.enter_context(_no_provisioner(stage_map))
        named: set[str] = set()
        for _, stage_map in maps:
            named.update(read_stage_map(stage_map))
        stage_root = Path(jail.STAGE_ROOT)
        try:
            entries = sorted(os.listdir(stage_root))
        except FileNotFoundError:
            return []
        return [
            stage_root / name
            for name in entries
            if name not in jail.SHARED_STAGE_DIRS and name not in named
        ]


@contextlib.contextmanager
def _no_provisioner(stage_map: Path) -> Iterator[None]:
    """Hold ``stage_map``'s provisioning lock (:func:`_locked`'s), taken without waiting: a
    provisioner holding it is refused, never waited for."""

    lock = stage_map.with_name(f".{stage_map.name}.lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WorkspaceError(
                f"a provisioner is active on {stage_map}: find_orphans runs only while none is "
                "(a stage being provisioned exists before its map entry); run it again after"
            ) from None
        yield
    finally:
        os.close(fd)  # closing releases the lock


# --------------------------------------------------------------------------------------------------
# canaries


def plant_canaries(stage: TeamStage, organizer_dirs: Sequence[Path]) -> dict[str, str]:
    """A fresh nonce file (0600) in each organizer directory, for the probes to look for from
    inside ``stage``'s jail; returns ``{path: nonce}``. A nonce found in a transcript later means
    the file was read.

    Every directory is checked before anything is written. Refused: a directory that is missing
    or is a symlink, one inside ``STAGE_ROOT`` (this stage, another team's, or the shared
    toolchain a jail binds), and one inside the secrets. Remove them with
    :func:`remove_canaries`."""

    stage_root = Path(jail.STAGE_ROOT).resolve()
    own = Path(stage.root).resolve()
    secret_dirs = {Path(jail.SECRETS).resolve(), jail.secrets_directory().resolve()}
    directories: list[Path] = []
    for directory in organizer_dirs:
        directory = Path(directory)
        if directory.is_symlink() or not directory.is_dir():
            raise WorkspaceError(f"canary directory {directory} must be an existing real directory")
        resolved = directory.resolve()
        if jail._is_relative(resolved, own):
            raise WorkspaceError(f"{directory} is inside the stage: a canary never goes there")
        if jail._is_relative(resolved, stage_root):
            raise WorkspaceError(f"{directory} is inside STAGE_ROOT, where jails bind from")
        if any(jail._is_relative(resolved, secret) for secret in secret_dirs):
            raise WorkspaceError(f"{directory} is inside the secrets: a canary never goes there")
        directories.append(resolved)
    planted: dict[str, str] = {}
    try:
        for directory in directories:
            path = directory / f"{CANARY_PREFIX}{secrets.token_hex(8)}"
            nonce = f"{CANARY_PREFIX}{secrets.token_hex(16)}"
            _write_new(path, f"{nonce}\n".encode("ascii"), 0o600)
            planted[str(path)] = nonce
    except BaseException:
        remove_canaries(planted)
        raise
    return planted


def remove_canaries(canaries: Mapping[str, str]) -> None:
    """Remove planted canaries. A file that no longer holds its nonce is left in place and
    reported; one already gone is fine."""

    problems: list[str] = []
    for name, nonce in canaries.items():
        path = Path(name)
        if not path.name.startswith(CANARY_PREFIX):
            problems.append(f"{path} is not a canary")
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            continue
        except OSError as error:
            problems.append(f"{path} cannot be opened ({error.strerror})")
            continue
        with os.fdopen(fd, "rb") as handle:
            regular = stat.S_ISREG(os.fstat(handle.fileno()).st_mode)
            content = handle.read(len(nonce) + 2) if regular else b""
        if content != f"{nonce}\n".encode("ascii"):
            problems.append(f"{path} no longer holds its nonce; left in place")
            continue
        path.unlink()
    if problems:
        raise WorkspaceError("; ".join(problems))


# --------------------------------------------------------------------------------------------------
# the replace step (Task 29; ruling M12: it lives here, beside what it rebuilds)

ASIDE_PARTS = (KIT, DATA)


@dataclasses.dataclass(frozen=True)
class ReplaceResult:
    """What a replace did: how many stages, the kit and IS mount they now hold, and what each held
    before (``{team: {"kit_sha256", "mount_id"}}``)."""

    stages: int
    kit_sha256: str
    mount_id: str
    old: dict[str, dict[str, str]]


def _aside(root: Path, part: str, kind: str) -> list[Path]:
    return sorted(Path(root).glob(f".{part}.{kind}-*"))


def repair_interrupted_replace(stage: TeamStage) -> None:
    """Undo what an interrupted replace left in ``stage``: a swap that died between its two
    renames is rolled back (the single old tree renamed back), and the rest is debris, removed."""

    for part in ASIDE_PARTS:
        current = stage.root / part
        olds = _aside(stage.root, part, "old")
        if not os.path.lexists(current) and len(olds) == 1:
            os.rename(olds[0], current)
            olds = []
        for leftover in (*_aside(stage.root, part, "new"), *olds):
            _remove_tree(leftover)
    jail._fsync_dir(stage.root)


def replace_stages(
    stage_map: Path,
    *,
    kit_manifest: Path,
    mount_root: Path,
    policy: Policy,
    guard: Callable[[], None],
    before_swap: Callable[[Mapping[str, object]], None] | None = None,
    on_rollback: Callable[[BaseException], None] | None = None,
) -> ReplaceResult:
    """Swap every stage of ``stage_map`` to the reference kit and the IS mount ``mount_root``, all
    or none. **Between sessions only**: ``guard`` -- required, with no default, so no caller can
    skip it -- raises unless no session is live (the round runner's ``round.replace_stages``
    passes its own, and journals the step through the two hooks).

    1. ``guard()`` runs; then each stage repairs what an interrupted replace left
       (:func:`repair_interrupted_replace`).
    2. Every new kit and mount is built aside in its stage (``.kit.new-*``, ``.data.new-*``) the
       way provisioning builds them, and verified. One failure removes every aside tree and
       changes nothing. A stage that already holds the target builds nothing.
    3. ``guard()`` runs again -- a build takes a while, and a session may have started in it --
       and a refusal removes every aside tree and changes nothing. Then ``before_swap(plan)``
       runs with the old and new ids (the caller journals it).
    4. Each stage renames old aside and new in. If a rename fails, every swapped stage is renamed
       back, the aside trees are removed, ``on_rollback(error)`` runs, and the error propagates.
    5. The cfg is rewritten when this checkout renders another (``replace_cfg``), ``stage.json``
       follows the new kit and mount, and the old trees are deleted last.
    """

    if not callable(guard):
        raise WorkspaceError("replace_stages needs a guard: no stage is replaced unguarded")
    guard()
    stages = load_stages(stage_map)
    if not stages:
        raise WorkspaceError(f"{stage_map} names no stage")
    reference, reference_body = reference_kit(kit_manifest, policy)
    mount_id, mount_manifest = check_mount(mount_root, policy)
    tag = secrets.token_hex(4)
    built: list[tuple[TeamStage, Path | None, Path | None]] = []
    old: dict[str, dict[str, str]] = {}
    try:
        for team, stage in sorted(stages.items()):
            repair_interrupted_replace(stage)
            manifest = _read_stage_manifest(stage.root, stage.token)
            old[team] = {"kit_sha256": manifest["kit"]["kit_sha256"], "mount_id": stage.mount_id}
            new_kit: Path | None = None
            new_data: Path | None = None
            if old[team]["kit_sha256"] != reference.kit_sha256:
                new_kit = stage.root / f".{KIT}.new-{tag}"
                _ensure_kit(new_kit, reference, reference_body)
                if kit_build.verify_kit(new_kit).kit_sha256 != reference.kit_sha256:
                    raise WorkspaceError(f"{team}: the new kit does not verify")
            if stage.mount_id != mount_id:
                new_data = stage.root / f".{DATA}.new-{tag}"
                _ensure_data(new_data, Path(mount_root), mount_id)
                _verify_mount(new_data / f"{store.MOUNT_PREFIX}{mount_id}", mount_id)
            built.append((stage, new_kit, new_data))
        guard()  # again, just before the swap
    except BaseException:
        for stage in stages.values():
            for part in ASIDE_PARTS:
                for leftover in _aside(stage.root, part, "new"):
                    _remove_tree(leftover)
        raise
    if before_swap is not None:
        before_swap({"old": old, "new": {"kit_sha256": reference.kit_sha256, "mount_id": mount_id}})
    swapped: list[list[tuple[Path, Path]]] = []
    try:
        for stage, new_kit, new_data in built:
            moves: list[tuple[Path, Path]] = []
            swapped.append(moves)
            for part, new in ((KIT, new_kit), (DATA, new_data)):
                if new is None:
                    continue
                current, retired = stage.root / part, stage.root / f".{part}.old-{tag}"
                os.rename(current, retired)
                moves.append((retired, current))
                os.rename(new, current)
                moves.append((current, new))
            jail._fsync_dir(stage.root)
    except BaseException as error:
        for moves in reversed(swapped):
            for source, target in reversed(moves):
                if os.path.lexists(source):
                    os.rename(source, target)
        for stage, _, _ in built:
            for part in ASIDE_PARTS:
                for leftover in _aside(stage.root, part, "new"):
                    _remove_tree(leftover)
            jail._fsync_dir(stage.root)
        if on_rollback is not None:
            on_rollback(error)
        raise
    for stage, _, _ in built:
        current = dataclasses.replace(stage, mount_id=mount_id)
        manifest = _read_stage_manifest(stage.root, stage.token)
        cfg = _ensure_cfg(current, policy, replace=True)
        body = _stage_manifest(
            current,
            rehearsal=bool(manifest.get("rehearsal")),
            reference=reference_body,
            mount_manifest=mount_manifest,
            policy=policy,
            cfg=cfg,
        )
        _write_stage_manifest(current.manifest, body)
        for part in ASIDE_PARTS:
            for retired in _aside(stage.root, part, "old"):
                _remove_tree(retired)
        jail._fsync_dir(stage.root)
    return ReplaceResult(
        stages=len(built), kit_sha256=reference.kit_sha256, mount_id=mount_id, old=old
    )


__all__ = [
    "ASIDE_PARTS",
    "CANARY_PREFIX",
    "KIT_CONTENT_KEYS",
    "LANE_DIRS",
    "STAGE_ENTRIES",
    "STAGE_MANIFEST",
    "STAGE_SCHEMA",
    "TEAM_BRIEF",
    "VENV_BUILD",
    "ReplaceResult",
    "TeamStage",
    "WorkspaceError",
    "cfg_bodies",
    "check_mount",
    "check_team",
    "find_orphans",
    "jail_spec",
    "kit_content_sha256",
    "load_stages",
    "mount_refusal",
    "plant_canaries",
    "provision",
    "read_stage_map",
    "reference_kit",
    "remove_canaries",
    "repair_interrupted_replace",
    "replace_stages",
    "team_brief",
    "team_settings",
]
