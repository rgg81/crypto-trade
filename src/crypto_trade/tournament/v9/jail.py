"""Separate V9 OS namespaces, read-only toolchain and private team state.

The complete Codex release is pinned. The jail has an empty network namespace with only
a local inference transport; native tool sandboxes cannot access that transport namespace.
No host repository, authentication, global agent state or other edition is mounted.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tomllib
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath

STAGE_ROOT = Path.home() / ".top40v9-stage"
SECRETS = Path.home() / ".top40v9-secrets"  # oauth_token (0600), never logged
TOKEN_FILE = "oauth_token"
# Points token_env at another secrets directory. The spike script's TOKEN-MISSING test uses it to
# aim at an empty directory without touching the real one.
SECRETS_ENV = "TOP40V9_SECRETS"
CLI_VERSIONS = Path.home() / ".local" / "share" / "codex" / "versions"

REPO_ROOT = Path(__file__).resolve().parents[4]
UV_LOCK = REPO_ROOT / "uv.lock"
TOOLCHAIN_RECORD = REPO_ROOT / "tournament" / "top40-v9" / "private" / "toolchain.json"

# The jail's own layout. These are paths *inside* the jail.
JAIL_CLI = "/opt/t9/release/bin/codex"
JAIL_HOME = "/home/team"
JAIL_CFG = "/home/team/.t9"
JAIL_WORK = "/work"
JAIL_KIT = "/work/kit"
JAIL_DATA = "/work/data"
JAIL_LANE = "/work/lane"
JAIL_CLOCK = "/clock"
JAIL_HOSTNAME = "t9"

TASKS_MAX = 1024
# Read-only system binds: enough for glibc binaries, the shell, TLS and DNS.
SYSTEM_RO_BINDS = (
    "/usr",
    "/lib",
    "/lib64",
    "/bin",
    "/etc/ssl",
    "/etc/resolv.conf",
    "/etc/hosts",
)
# Optional read-only system configuration (``--ro-bind-try``), found missing by the first jail
# smoke run: on Ubuntu ``awk`` and friends resolve through /etc/alternatives, and matplotlib's
# font lookup (QuantStats tearsheets) wants /etc/fonts. Symlinks and public config only.
OPTIONAL_SYSTEM_RO_BINDS = (
    "/etc/alternatives",
    "/etc/fonts",
    "/etc/nsswitch.conf",
    "/etc/ld.so.cache",
)
# systemd-run --user needs these to reach the user manager; the jail never sees them.
HOST_PLUMBING_ENV = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
# systemd puts these into a scope's environment; they describe the host, not the jail.
SYSTEMD_INJECTED_ENV = ("INVOCATION_ID", "JOURNAL_STREAM", "SYSTEMD_EXEC_PID", "MANAGERPID")
# Shared, read-only directories directly under STAGE_ROOT: the toolchain, and the empty file and
# empty directory the protective binds use. Every other child of STAGE_ROOT is a team stage.
SHARED_STAGE_DIRS = ("bin", "venv", "python", "blank", "kits", "training")
ALLOWED_TARGET_ROOTS = (JAIL_WORK, JAIL_CLOCK, JAIL_HOME)
JAIL_TOOLS = ("systemd-run", "taskset", "bwrap")
# Codex's private HOME persists across segments. Mount configuration and extension roots
# read-only on every launch; keep the session store writable for authenticated RPC resume.
JAIL_CODEX_DIR = f"{JAIL_HOME}/.codex"
PROTECTED_CODEX_FILES = ("config.toml", "AGENTS.md")
PROTECTED_CODEX_DIRS = ("agents", "skills", "plugins", "hooks", "rules", "memories")
# The Codex native command path uses no historical CLI work-file placeholders. Full native
# execution in the final OS jail still requires genuine qualification before activation.
CLI_WORK_PLACEHOLDER_FILES = ()
CLI_WORK_PLACEHOLDER_DIRS = ()
CLI_WORK_EMPTY_DIRS = ()

# The jail venv: what a team's research and the kit need, at the versions uv.lock pins.
VENV_PACKAGES = (
    "numpy",
    "pandas",
    "pyarrow",
    "scipy",
    "scikit-learn",
    "statsmodels",
    "lightgbm",
    "quantstats",
    "httpx",
)
VENV_IMPORTS = (
    "numpy",
    "pandas",
    "pyarrow",
    "scipy",
    "sklearn",
    "statsmodels",
    "lightgbm",
    "quantstats",
    "httpx",
)
PYTHON_VERSION = "3.13"
# Registry packages the lock records with no wheel, reviewed as pure Python and allowed to build
# from source in the jail venv. A new sdist-only package stops the build until someone looks.
REVIEWED_SDIST_ONLY = frozenset({"multitasking"})

_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_TEAM = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_MEMORY = re.compile(r"^[1-9][0-9]*[KMGT]?$")
_QUOTA = re.compile(r"^[1-9][0-9]*%$")
_UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,200}$")
_TOKEN = re.compile(r"^[\x21-\x7e]+$")
_TOKEN_MAX_BYTES = 8192
_CHUNK = 1 << 20


class JailError(RuntimeError):
    """A jail would be built from, or launched with, something it must not have."""


class PinnedCliMismatch(JailError):  # noqa: N818 - named for what it reports
    """A pinned CLI already exists with different bytes; it is never overwritten silently."""


class TokenError(RuntimeError):
    """The OAuth token file is unsafe or malformed. Messages never contain the token."""


class TokenMissing(TokenError):  # noqa: N818 - the spike script maps it to TOKEN-MISSING
    """No organizer fixture credential file exists; production uses the host-only provider relay."""


@dataclasses.dataclass(frozen=True)
class Bind:
    """One host path mounted into the jail. ``writable`` is required: writability is a decision."""

    source: Path
    target: str
    writable: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", Path(self.source))
        if not isinstance(self.target, str):
            raise ValueError(f"bind target must be a string: {self.target!r}")
        if not isinstance(self.writable, bool):
            raise ValueError(f"bind writability must be a bool: {self.writable!r}")


@dataclasses.dataclass(frozen=True)
class JailSpec:
    """Everything that distinguishes one team's jail from another's."""

    team: str
    stage: Path
    cpus: tuple[int, ...]
    memory_max: str
    cpu_quota: str
    binds: tuple[Bind, ...]
    workdir: str = JAIL_WORK
    stage_root: Path | None = None
    namespace: str = "t9"

    def __post_init__(self) -> None:
        if self.namespace not in ("t9", "t10", "t11", "t12", "t13", "t14", "t16", "t27", "t36", "t36"):
            raise ValueError("unsupported jail namespace")
        if self.namespace in ("t10", "t11", "t12", "t13", "t14", "t16", "t27", "t36") and (
            self.stage_root is None or tuple(self.cpus) != (18,)
        ):
            raise ValueError(
                f"V{self.namespace[1:]} requires an explicit separate stage root and CPU 18"
            )
        if self.stage_root is not None:
            root = Path(self.stage_root)
            if not root.is_absolute() or root.resolve() != root:
                raise ValueError("stage root must be an absolute real path")
            if self.namespace in ("t10", "t11", "t12", "t13", "t14", "t16", "t27", "t36") and root == Path(STAGE_ROOT):
                raise ValueError("V14 cannot reuse the inherited V9 stage root")
            if self.namespace == "t11" and any(
                re.search(r"top40-?v(?!11(?:\D|$))\d+", part) for part in root.parts
            ):
                raise ValueError("V11 cannot reuse an earlier edition's stage root")
            if self.namespace == "t12" and any(
                re.search(r"top40-?v(?!12(?:\D|$))\d+", part) for part in root.parts
            ):
                raise ValueError("V12 cannot reuse an earlier edition stage root")
            if self.namespace == "t13" and any(
                re.search(r"top40-?v(?!13(?:\D|$))\d+", part) for part in root.parts
            ):
                raise ValueError("V13 cannot reuse an earlier edition stage root")
            object.__setattr__(self, "stage_root", root)
        if not isinstance(self.team, str) or not _TEAM.fullmatch(self.team):
            raise ValueError(f"team id must match {_TEAM.pattern}: {self.team!r}")
        object.__setattr__(self, "stage", Path(self.stage))
        if not self.stage.is_absolute():
            raise ValueError(f"stage must be an absolute path: {self.stage}")
        cpus = tuple(self.cpus)
        if not cpus or any(
            isinstance(cpu, bool) or not isinstance(cpu, int) or cpu < 0 for cpu in cpus
        ):
            raise ValueError(f"cpus must be a non-empty tuple of CPU numbers: {self.cpus!r}")
        if len(set(cpus)) != len(cpus):
            raise ValueError(f"cpus repeat a CPU: {self.cpus!r}")
        object.__setattr__(self, "cpus", cpus)
        if not isinstance(self.memory_max, str) or not _MEMORY.fullmatch(self.memory_max):
            raise ValueError(f"memory_max must look like 8G: {self.memory_max!r}")
        if not isinstance(self.cpu_quota, str) or not _QUOTA.fullmatch(self.cpu_quota):
            raise ValueError(f"cpu_quota must look like 200%: {self.cpu_quota!r}")
        binds = tuple(self.binds)
        if any(not isinstance(bind, Bind) for bind in binds):
            raise ValueError("binds must be Bind values")
        object.__setattr__(self, "binds", binds)
        if not _is_normal_absolute(self.workdir) or not _under(self.workdir, JAIL_WORK):
            raise ValueError(f"workdir must be {JAIL_WORK} or below it: {self.workdir!r}")


# --- small path helpers ------------------------------------------------------------------------


def _is_normal_absolute(path: object) -> bool:
    if not isinstance(path, str) or not path.startswith("/"):
        return False
    pure = PurePosixPath(path)
    return pure.as_posix() == path and ".." not in pure.parts and "." not in pure.parts[1:]


def _under(path: str, root: str) -> bool:
    """``path`` equals ``root`` or lies below it (pure string paths, no filesystem access)."""

    return (
        PurePosixPath(path) == PurePosixPath(root)
        or PurePosixPath(root) in PurePosixPath(path).parents
    )


def _is_relative(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# --- the pinned CLI ----------------------------------------------------------------------------


def pin_cli(
    version: str, *, source_dir: Path | None = None, stage_root: Path | None = None
) -> tuple[Path, str]:
    """Copy ``the installed complete Codex release`` to ``STAGE_ROOT/bin/codex-<version>``.

    The copy is 0555 and its sha256 is returned. An existing pin with the same bytes is returned
    unchanged; one with different bytes raises :class:`PinnedCliMismatch` -- a pinned binary is
    replaced only by someone deleting it on purpose.
    """

    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError(f"CLI version must be a semantic version: {version!r}")
    source = (
        Path(source_dir) / version
        if source_dir is not None
        else Path(shutil.which("codex") or "/missing/codex").resolve()
    )
    if not source.is_file():
        raise FileNotFoundError(f"no pinned Codex CLI {version} at {source}")
    digest = sha256_file(source)
    root = Path(stage_root if stage_root is not None else STAGE_ROOT)
    _private_dir(root)
    bin_dir = _private_dir(root / "bin")
    if source_dir is None:
        _pin_release(source, bin_dir, version)
    dest = bin_dir / f"codex-{version}"
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or not dest.is_file():
            raise PinnedCliMismatch(f"{dest} exists and is not a regular file")
        existing = sha256_file(dest)
        if existing != digest:
            raise PinnedCliMismatch(
                f"{dest} is pinned with sha256 {existing}, but {source} now has {digest}; a "
                "pinned CLI is never overwritten -- delete it deliberately to re-pin"
            )
        if stat.S_IMODE(dest.stat().st_mode) != 0o555:
            dest.chmod(0o555)
        return dest, digest
    temporary = bin_dir / f".codex-{version}.{os.getpid()}.partial"
    copied = hashlib.sha256()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as writer, source.open("rb") as reader:
            while chunk := reader.read(_CHUNK):
                copied.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        if copied.hexdigest() != digest:
            raise JailError(f"{source} changed while it was being copied; pin again")
        temporary.chmod(0o555)
        os.link(temporary, dest)  # no-clobber: fails if a concurrent pin won the race
    finally:
        temporary.unlink(missing_ok=True)
    _fsync_dir(bin_dir)
    if sha256_file(dest) != digest:
        raise JailError(f"{dest} does not hash to {digest} after the copy")
    return dest, digest


def release_content(root: Path) -> str:
    """Compare the copied release independent of removed write bits and internal file links."""
    entries = {}
    root = Path(root).resolve()
    for directory, subdirs, files in os.walk(root, followlinks=True):
        for name in [*subdirs, *files]:
            part = Path(directory) / name
            if not part.resolve().is_relative_to(root):
                raise JailError("release link escapes its tree")
            relative = part.relative_to(root).as_posix()
            entries[relative] = "d" if part.is_dir() else sha256_file(part)
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def _pin_release(source: Path, bin_dir: Path, version: str) -> None:
    """Copy the complete installed release and reviewed transport helpers, never host state."""
    release_source = source.resolve().parent.parent
    required = ("bin/codex", "bin/codex-code-mode-host", "codex-resources", "codex-path")
    if not all((release_source / name).exists() for name in required):
        raise JailError("the installed CLI is missing its complete release")
    result = subprocess.run(
        [str(source), "--version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    if result.returncode or result.stdout.strip() != f"codex-cli {version}":
        raise JailError("the installed CLI version differs from the frozen policy")
    for directory, dirs, files in os.walk(release_source, followlinks=False):
        for name in [*dirs, *files]:
            item = Path(directory) / name
            if not item.resolve().is_relative_to(release_source):
                raise JailError("a release symlink escapes the pinned release")
    destination = bin_dir / f"release-{version}"
    if destination.exists():
        if release_content(destination) != release_content(release_source):
            raise PinnedCliMismatch(
                "the pinned complete release differs from the installed release"
            )
    else:
        before = release_content(release_source)
        shutil.copytree(release_source, destination, symlinks=False)
        freeze_tree(destination)
        if release_content(destination) != before or release_content(release_source) != before:
            raise PinnedCliMismatch("release changed while it was pinned")
    for name in ("model_transport.py", "jail_wrapper.py"):
        original = Path(__file__).parent / name
        target = bin_dir / name
        if target.exists() and sha256_file(target) != sha256_file(original):
            raise PinnedCliMismatch(f"the pinned {name} differs from the reviewed source")
        if not target.exists():
            target.write_bytes(original.read_bytes())
        target.chmod(0o444)


def runtime_release_record(cli: Path, version: str) -> dict:
    """Content identities required in the toolchain record before a real session can run."""
    directory = Path(cli).parent
    return {
        "release_sha256": tree_sha256(directory / f"release-{version}"),
        "helpers": {
            name: sha256_file(directory / name)
            for name in ("model_transport.py", "jail_wrapper.py")
        },
    }


def verify_runtime_release(cli: Path, *, version: str, toolchain: Path = TOOLCHAIN_RECORD) -> None:
    recorded = read_toolchain(toolchain)["cli"]
    actual = runtime_release_record(cli, version)
    if any(recorded.get(key) != value for key, value in actual.items()):
        raise JailError(
            "the complete Codex release or transport helpers differ from the toolchain record"
        )


def verify_cli(path: Path, expected_sha256: str) -> None:
    """Refuse a CLI whose bytes are not the pinned ones."""

    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise JailError(f"pinned CLI {path} is not a regular file")
    actual = sha256_file(path)
    if actual != expected_sha256:
        raise JailError(f"pinned CLI {path} has sha256 {actual}, expected {expected_sha256}")


def read_toolchain(path: Path = TOOLCHAIN_RECORD) -> dict:
    """The toolchain record from Task 25's operational step, its ``cli`` entry checked."""

    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise JailError(
            f"no readable toolchain record at {path} ({error}); pin the CLI and record it first"
        ) from None
    cli = record.get("cli") if isinstance(record, dict) else None
    if (
        not isinstance(cli, dict)
        or not isinstance(cli.get("sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", cli["sha256"])
        or not isinstance(cli.get("version"), str)
        or not isinstance(cli.get("path"), str)
    ):
        raise JailError(f"{path} has no valid cli.sha256 / cli.version / cli.path")
    return record


def verify_pinned_cli(
    cli: Path, *, version: str, toolchain: Path = TOOLCHAIN_RECORD, stage_root: Path | None = None
) -> str:
    """Refuse any CLI but the recorded pin: ``STAGE_ROOT/bin/codex-<version>``, a regular file,
    with exactly the sha256 in the toolchain record. Returns that sha256."""

    cli = Path(cli)
    if cli.name != f"codex-{version}":
        raise JailError(f"the pinned CLI must be codex-{version}, not {cli.name}")
    root = Path(stage_root if stage_root is not None else STAGE_ROOT)
    if root.resolve() != root.absolute():
        raise JailError("pinned CLI stage root must be a real absolute path")
    if cli.is_symlink() or cli.resolve().parent != root / "bin":
        raise JailError(f"the CLI must be the pinned copy in {root / 'bin'}, not {cli}")
    entry = read_toolchain(toolchain)["cli"]
    if entry["version"] != version:
        raise JailError(f"the toolchain record pins CLI {entry['version']}, the policy {version}")
    if Path(entry["path"]).resolve() != cli.resolve():
        raise JailError(f"the toolchain record pins {entry['path']}, not {cli}")
    verify_cli(cli, entry["sha256"])
    return entry["sha256"]


# --- the protective blanks ---------------------------------------------------------------------


def blank_paths(stage_root: Path | None = None) -> tuple[Path, Path]:
    """The shared empty file and empty directory bound read-only over Codex's configuration."""

    root = Path(stage_root if stage_root is not None else STAGE_ROOT) / "blank"
    return root / "empty", root / "empty.d"


def _check_blanks(stage_root: Path | None = None) -> list[str]:
    blank_file, blank_dir = blank_paths(stage_root)
    problems: list[str] = []
    if blank_file.is_symlink() or not blank_file.is_file() or blank_file.stat().st_size:
        problems.append(f"{blank_file} must be an empty regular file")
    elif stat.S_IMODE(blank_file.stat().st_mode) & 0o222:
        problems.append(f"{blank_file} must be read-only")
    if blank_dir.is_symlink() or not blank_dir.is_dir() or any(blank_dir.iterdir()):
        problems.append(f"{blank_dir} must be an empty directory")
    elif stat.S_IMODE(blank_dir.stat().st_mode) & 0o222:
        problems.append(f"{blank_dir} must be read-only")
    return problems


def ensure_blanks(stage_root: Path | None = None) -> tuple[Path, Path]:
    """Create the shared blanks if missing (idempotent), then refuse them unless empty and
    read-only."""

    root = Path(stage_root if stage_root is not None else STAGE_ROOT)
    _private_dir(root)
    blank_file, blank_dir = blank_paths(root)
    blank_file.parent.mkdir(exist_ok=True)
    if not blank_file.exists() and not blank_file.is_symlink():
        blank_file.touch()
        blank_file.chmod(0o444)
    if not blank_dir.exists() and not blank_dir.is_symlink():
        blank_dir.mkdir()
        blank_dir.chmod(0o555)
    problems = _check_blanks(root)
    if problems:
        raise JailError("; ".join(problems))
    return blank_file, blank_dir


def assert_home_untampered(stage: Path, *, binds: Sequence[Bind] = ()) -> None:
    """Refuse a private HOME where Codex's configuration paths, or the mount points of binds
    inside the HOME, were replaced by symlinks or by the wrong kind of file.

    The protective binds land on ``/home/team/.codex/<name>``, and bwrap follows a symlink there:
    a team that planted ``~/.codex/settings.json -> /work/lane/x`` in one segment would see the
    blank mounted on its lane file and the protected path pointing at content it controls in the
    next. The cfg directory's mount point (``stage/home/.t9``) lives in the same team-writable
    HOME: a symlink there would put the read-only cfg somewhere else and leave ``--settings``
    pointing wherever the link does, so it must be absent or a real directory. The mount point of
    any other bind under the HOME (``binds``), and every directory above it, must not be a
    symlink either. Checked on the host before every launch; a hit is tampering, not something to
    repair.
    """

    home = Path(stage) / "home"
    cfg_mount = home / PurePosixPath(JAIL_CFG).relative_to(JAIL_HOME)
    if cfg_mount.is_symlink() or (cfg_mount.exists() and not cfg_mount.is_dir()):
        raise JailError(f"tampering: {cfg_mount}, the cfg mount point, is not a real directory")
    for bind in binds:
        target = bind.target
        if target == JAIL_HOME or not _is_normal_absolute(target) or not _under(target, JAIL_HOME):
            continue  # jail_argv refuses a target that is not normalised
        path = home
        for part in PurePosixPath(target).relative_to(JAIL_HOME).parts:
            path = path / part
            if path.is_symlink():
                raise JailError(f"tampering: {path}, on the mount point of {target}, is a symlink")
    codex_home = home / ".codex"
    if codex_home.is_symlink():
        raise JailError(f"tampering: {codex_home} is a symlink")
    if codex_home.exists() and not codex_home.is_dir():
        # bwrap would fail later, creating mount points under a file, with a confusing error.
        raise JailError(f"tampering: {codex_home} is not a directory")
    for name in (*PROTECTED_CODEX_FILES, *PROTECTED_CODEX_DIRS):
        path = codex_home / name
        if path.is_symlink():
            raise JailError(f"tampering: {path} is a symlink")
        if path.exists() and (path.is_dir() != (name in PROTECTED_CODEX_DIRS)):
            raise JailError(f"tampering: {path} is the wrong kind of file")


# --- uv.lock pins and the jail venv ------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class LockPins:
    """``requirements`` for the venv's roots and ``constraints`` for every registry package.

    ``sdist_only`` names the registry packages the lock records with no wheel at all (2026-10:
    ``multitasking``, pure Python, pulled in by quantstats via yfinance). They are the only
    packages the jail venv may build; everything else must install from a wheel.
    """

    requirements: tuple[str, ...]
    constraints: tuple[str, ...]
    lock_sha256: str
    sdist_only: tuple[str, ...] = ()


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pin_line(package: Mapping) -> str:
    line = f"{package['name']}=={package['version']}"
    markers = package.get("resolution-markers") or ()
    if markers:
        line += " ; " + " or ".join(f"({marker})" for marker in markers)
    return line


def lock_pins(lock_path: Path = UV_LOCK, packages: Sequence[str] = VENV_PACKAGES) -> LockPins:
    """Read exact versions from ``uv.lock``.

    A package resolved to several versions (``pandas`` on 3.13 versus 3.14) yields one line per
    version, guarded by that version's resolution markers, so uv picks the one this interpreter's
    lock fork chose. Only registry packages are used: the editable project itself is never a pin.
    """

    raw = Path(lock_path).read_bytes()
    document = tomllib.loads(raw.decode("utf-8"))
    by_name: dict[str, list[Mapping]] = defaultdict(list)
    for package in document.get("package", ()):
        if "registry" not in (package.get("source") or {}):
            continue
        by_name[_normalise(package["name"])].append(package)
    for name, entries in by_name.items():
        if len(entries) > 1 and any(not entry.get("resolution-markers") for entry in entries):
            raise JailError(f"{name} has several versions in {lock_path} without markers")
    requirements: list[str] = []
    for name in packages:
        entries = by_name.get(_normalise(name))
        if not entries:
            raise JailError(f"{name} is not pinned in {lock_path}")
        requirements.extend(_pin_line(entry) for entry in entries)
    constraints = [_pin_line(entry) for name in sorted(by_name) for entry in by_name[name]]
    sdist_only = sorted(
        name
        for name, entries in by_name.items()
        if all(not entry.get("wheels") for entry in entries)
    )
    return LockPins(
        requirements=tuple(requirements),
        constraints=tuple(constraints),
        lock_sha256=hashlib.sha256(raw).hexdigest(),
        sdist_only=tuple(sdist_only),
    )


Runner = Callable[..., subprocess.CompletedProcess]

_VERIFY_VENV = """
import importlib, importlib.metadata, importlib.util, json, sys
if importlib.util.find_spec("crypto_trade") is not None:
    raise SystemExit("crypto_trade is importable inside the jail venv")
names = {names!r}
for module in {imports!r}:
    importlib.import_module(module)
print(json.dumps({{"python": sys.version.split()[0],
                  "versions": {{n: importlib.metadata.version(n) for n in names}}}}))
"""


# The sources never byte-compiled: test trees, IDLE and lib2to3 carry deliberate syntax errors.
BYTECODE_EXCLUDE = r"(/test/|/tests/|/idlelib/|lib2to3)"
# Which ``.py`` under the roots (argv[1], JSON) lack a current ``.pyc``, judged by the interpreter
# that runs it (its own magic number and cache tag); argv[2] is the exclusion pattern.
BYTECODE_CHECK = r"""
import importlib.util, json, os, re, struct, sys
roots = json.loads(sys.argv[1])
skip = re.compile(sys.argv[2])
magic = importlib.util.MAGIC_NUMBER
out = {"python": sys.version.split()[0], "sources": 0, "missing": [], "stale": []}
for root in roots:
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = sorted(name for name in subdirs if name != "__pycache__")
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = os.path.join(directory, name)
            if skip.search(path):
                continue
            out["sources"] += 1
            try:
                with open(importlib.util.cache_from_source(path), "rb") as handle:
                    header = handle.read(16)
            except OSError:
                out["missing"].append(path)
                continue
            if len(header) < 16 or header[:4] != magic:
                out["stale"].append(path)
                continue
            if int.from_bytes(header[4:8], "little") == 0:  # timestamp-based
                info = os.stat(path)
                mtime, size = struct.unpack("<II", header[8:16])
                if mtime != int(info.st_mtime) & 0xFFFFFFFF or size != info.st_size & 0xFFFFFFFF:
                    out["stale"].append(path)
print(json.dumps(out))
"""


def _checked(run: Runner, argv: Sequence[str], what: str, **kwargs) -> str:
    completed = run(list(argv), capture_output=True, text=True, check=False, **kwargs)
    if completed.returncode != 0:
        raise JailError(f"{what} failed ({completed.returncode}): {completed.stderr.strip()}")
    return completed.stdout or ""


def build_jail_venv(
    dest: Path,
    *,
    lock_path: Path = UV_LOCK,
    python_version: str = PYTHON_VERSION,
    run: Runner = subprocess.run,
    uv: str = "uv",
    compile_workers: int = 0,
) -> Path:
    """Build the jail's Python at ``dest``: pinned packages, a copied interpreter, no project.

    1. ``uv python find`` locates the uv-managed CPython; its patch-specific install directory is
       copied to ``dest.parent / "python"`` (uv's own minor-version link can be retargeted by an
       upgrade, a copy cannot), and the copy's standard library is byte-compiled.
    2. ``uv venv`` builds ``dest`` from the copy.
    3. ``uv pip install`` installs :data:`VENV_PACKAGES` at their ``uv.lock`` versions, with every
       other lock entry as a constraint: wheels only (bar the lock's own sdist-only packages, see
       :class:`LockPins`), copied (not hard-linked) out of the cache, byte-compiled (the venv is
       read-only inside the jail), and no project config.
    4. The venv must import every package and must *not* find ``crypto_trade``.
    5. The bytecode is made complete and checked: ``python -m compileall`` over the venv's
       ``site-packages`` with the venv's own interpreter (``uv sync --compile-bytecode`` cannot
       build this venv: it would install the project), then every source of both trees outside
       :data:`BYTECODE_EXCLUDE` must hold a current ``.pyc`` (:data:`BYTECODE_CHECK`), or the
       build is refused. A read-only venv cannot write bytecode at import, so a missing ``.pyc``
       would be compiled again at every worker start, inside the strategy's CPU budget.
    6. Both trees are made read-only, so nothing drifts after the shas are recorded.
    """

    if type(compile_workers) is not int or compile_workers < 0:
        raise ValueError("compile worker count must be a nonnegative integer")
    dest = Path(dest)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise FileExistsError(f"{dest} already exists; remove it deliberately to rebuild")
    pins = lock_pins(lock_path)
    unreviewed = sorted(set(pins.sdist_only) - REVIEWED_SDIST_ONLY)
    if unreviewed:
        raise JailError(
            f"{lock_path} pins packages with no wheel that nobody has reviewed for a source "
            f"build: {unreviewed}"
        )
    found = _checked(
        run, [uv, "python", "find", "--managed-python", python_version], "uv python find"
    )
    interpreter = Path(found.strip().splitlines()[-1]).resolve()
    install = interpreter.parent.parent
    if not install.name.startswith(f"cpython-{python_version}."):
        raise JailError(
            f"{interpreter} is not a patch-specific uv-managed CPython {python_version}"
        )
    python_root = dest.parent / "python"
    python_root.mkdir(parents=True, exist_ok=True)
    copy = python_root / install.name
    binary = f"python{python_version}"
    if copy.exists():
        if sha256_file(copy / "bin" / binary) != sha256_file(install / "bin" / binary):
            raise JailError(f"{copy} exists with a different interpreter; remove it to rebuild")
    else:
        partial = python_root / f".{install.name}.{os.getpid()}.partial"
        shutil.copytree(install, partial, symlinks=True)
        partial.rename(copy)
        # Best effort: a few test modules carry deliberate syntax errors and are excluded.
        run(
            [
                str(copy / "bin" / binary),
                "-m",
                "compileall",
                "-q",
                "-j",
                str(compile_workers),
                "-x",
                BYTECODE_EXCLUDE,
                str(copy / "lib" / binary),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    python = copy / "bin" / binary
    _checked(run, [uv, "venv", "--no-config", "--python", str(python), str(dest)], "uv venv")
    requirements = dest / "t9-requirements.txt"
    constraints = dest / "t9-constraints.txt"
    requirements.write_text("\n".join(pins.requirements) + "\n", encoding="utf-8")
    constraints.write_text("\n".join(pins.constraints) + "\n", encoding="utf-8")
    venv_python = dest / "bin" / "python"
    # Wheels only, except the packages the lock itself records without any wheel.
    build_exemptions = [arg for name in pins.sdist_only for arg in ("--no-binary", name)]
    install = [uv, "pip", "install", "--python", str(venv_python), "--no-config"]
    install += ["--only-binary", ":all:", *build_exemptions]
    install += ["--link-mode", "copy", "--compile-bytecode"]
    install += ["-r", str(requirements), "-c", str(constraints)]
    _checked(run, install, "uv pip install")
    script = _VERIFY_VENV.format(names=list(VENV_PACKAGES), imports=list(VENV_IMPORTS))
    _checked(run, [str(venv_python), "-I", "-c", script], "jail venv import check", cwd=dest)
    site = dest / "lib" / binary / "site-packages"
    compile_argv = [str(venv_python), "-I", "-m", "compileall", "-q", "-j", str(compile_workers)]
    compile_argv += ["-x", BYTECODE_EXCLUDE, str(site)]
    _checked(run, compile_argv, "jail venv compileall")
    roots = json.dumps([str(site), str(copy / "lib" / binary)])
    found = _checked(
        run, [str(venv_python), "-I", "-c", BYTECODE_CHECK, roots, BYTECODE_EXCLUDE],
        "jail venv bytecode check", env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
    )  # fmt: skip
    try:
        report = json.loads(found)
        uncompiled = [*report["missing"], *report["stale"]]
    except (ValueError, KeyError, TypeError) as error:
        raise JailError(f"the jail venv bytecode check answered {found[:200]!r}: {error}") from None
    if uncompiled:
        raise JailError(
            f"{len(uncompiled)} source(s) of the jail venv have no current .pyc after compileall "
            f"(first: {uncompiled[:3]}); a read-only venv would compile them at every start"
        )
    for tree in (copy, dest):
        freeze_tree(tree)
    return dest


def freeze_tree(root: Path) -> None:
    """Strip every write bit under ``root`` (symlinks untouched)."""

    for directory, subdirs, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.lstat().st_mode) & ~0o222)
        for name in subdirs:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.lstat().st_mode) & ~0o222)
    Path(root).chmod(stat.S_IMODE(Path(root).stat().st_mode) & ~0o222)


def tree_sha256(root: Path) -> str:
    """A digest of a directory tree: relative paths, kinds, modes, contents and link targets."""

    root = Path(root)
    digest = hashlib.sha256()
    for directory, subdirs, files in os.walk(root):
        subdirs.sort()
        base = Path(directory)
        for name in sorted([*subdirs, *files]):
            path = base / name
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                entry = f"l {relative} {os.readlink(path)}"
            elif stat.S_ISDIR(info.st_mode):
                entry = f"d {relative} {mode:o}"
            else:
                entry = f"f {relative} {mode:o} {sha256_file(path)}"
            digest.update(entry.encode("utf-8", "surrogateescape") + b"\n")
    return digest.hexdigest()


def venv_python_home(venv: Path) -> Path:
    """The interpreter install directory a venv runs on (the parent of pyvenv.cfg's ``home``).

    Not resolved: the jail must bind the directory at the exact path the venv names.
    """

    config = Path(venv) / "pyvenv.cfg"
    try:
        text = config.read_text(encoding="utf-8")
    except OSError as error:
        raise JailError(f"{venv} is not a venv: {error}") from None
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "home":
            home = Path(value.strip())
            if not home.is_absolute():
                raise JailError(f"{config} names a relative interpreter home: {home}")
            return home.parent
    raise JailError(f"{config} names no interpreter home")


def venv_report(venv: Path, *, run: Runner = subprocess.run, uv: str = "uv") -> dict:
    """What toolchain.json records about a jail venv."""

    venv = Path(venv)
    home = venv_python_home(venv)
    freeze = _checked(
        run,
        [uv, "pip", "freeze", "--no-config", "--python", str(venv / "bin" / "python")],
        "uv pip freeze",
    ).splitlines()
    script = _VERIFY_VENV.format(names=list(VENV_PACKAGES), imports=list(VENV_IMPORTS))
    imports = json.loads(
        _checked(run, [str(venv / "bin" / "python"), "-I", "-c", script], "import check", cwd=venv)
    )
    return {
        "path": str(venv),
        "python_home": str(home),
        "python": imports["python"],
        "python_binary_sha256": sha256_file(home / "bin" / f"python{PYTHON_VERSION}"),
        "packages": imports["versions"],
        "freeze": freeze,
        "freeze_sha256": hashlib.sha256("\n".join(freeze).encode()).hexdigest(),
        "venv_tree_sha256": tree_sha256(venv),
        "python_tree_sha256": tree_sha256(home),
        "lock_sha256": lock_pins().lock_sha256,
    }


def write_private_json(path: Path, payload: Mapping) -> None:
    """Atomically write strict JSON, 0600, in a 0700 directory. NaN is refused before any write."""

    body = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    path = Path(path)
    _private_dir(path.parent)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.partial")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    _fsync_dir(path.parent)


# --- the token ---------------------------------------------------------------------------------


def secrets_directory() -> Path:
    override = os.environ.get(SECRETS_ENV)
    return Path(override) if override else SECRETS


def _token_directory(secrets_dir: Path | None) -> Path:
    directory = Path(secrets_dir) if secrets_dir is not None else secrets_directory()
    path = directory / TOKEN_FILE
    try:
        info = directory.lstat()
    except FileNotFoundError:
        raise TokenMissing(
            f"no secrets directory {directory}; configure the V9 scoped relay capability in "
            f"{path} with mode 0600"
        ) from None
    if not stat.S_ISDIR(info.st_mode):
        raise TokenError(f"{directory} must be a directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise TokenError(f"{directory} must be owned by this user and writable only by it")
    return directory


def _token_info(info: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise TokenError(f"{path} must be a regular file, not a symlink")
    if info.st_uid != os.getuid():
        raise TokenError(f"{path} must be owned by this user")
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o600:
        raise TokenError(f"{path} has mode {mode:04o}; it must be 0600")


def token_metadata(secrets_dir: Path | None = None) -> Path:
    """Validate authentication file metadata without opening or reading its contents."""
    path = _token_directory(secrets_dir) / TOKEN_FILE
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise TokenMissing(f"no token at {path}; store it there with mode 0600") from None
    _token_info(info, path)
    return path


def token_env(secrets_dir: Path | None = None) -> dict[str, str]:
    """Read the token only when called, validating metadata on the opened regular file.

    The file must be owned by this user with mode 0600, in a directory this user owns that
    nobody else can write. No error message contains token contents.
    """
    path = _token_directory(secrets_dir) / TOKEN_FILE
    try:
        # O_NONBLOCK: a FIFO planted at the token path must not hang the runner on open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise TokenMissing(
            f"no token at {path}; legacy fixture authentication is absent; production uses the "
            f"host relay"
        ) from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise TokenError(f"{path} must be a regular file, not a symlink") from None
        raise TokenError(f"{path} cannot be opened: {error.strerror}") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        _token_info(info, path)
        data = handle.read(_TOKEN_MAX_BYTES + 1)
    if len(data) > _TOKEN_MAX_BYTES:
        raise TokenError(f"{path} is too large to be a token")
    try:
        token = data.decode("ascii").strip()
    except UnicodeDecodeError:
        raise TokenError(f"{path} is not ASCII") from None
    if not token:
        raise TokenError(f"{path} is empty")
    if not _TOKEN.fullmatch(token):
        raise TokenError(f"{path} must hold one token with no whitespace or control characters")
    return {"T9_RELAY_CAPABILITY": token}


# --- the jail command --------------------------------------------------------------------------


def _check_target(target: str) -> None:
    if not _is_normal_absolute(target):
        raise JailError(f"bind target must be a normalised absolute path: {target!r}")
    if any(part.startswith(".codex") for part in PurePosixPath(target).parts):
        raise JailError(f"bind target {target} names Codex's own configuration")
    if target == JAIL_WORK:
        raise JailError(f"{JAIL_WORK} itself is never bound; bind below it")
    if target != JAIL_CFG and _under(target, JAIL_CFG):
        # The cfg directory is one read-only bind holding the settings and agents files the
        # argv names; anything mounted inside it would shadow them, writable or not.
        raise JailError(f"bind target {target} lies inside the cfg directory {JAIL_CFG}")
    if not any(_under(target, root) for root in ALLOWED_TARGET_ROOTS):
        raise JailError(f"bind target {target} is outside {ALLOWED_TARGET_ROOTS}")


def _team_binds(spec: JailSpec, home: Bind) -> list[Bind]:
    """Validated, de-duplicated binds in mount order (parents before children)."""

    seen = {JAIL_HOME}
    binds: list[Bind] = []
    for bind in spec.binds:
        _check_target(bind.target)
        if bind.target == JAIL_HOME:
            same = bind.writable and Path(bind.source).resolve() == home.source.resolve()
            if same:
                continue  # Task 28 lists the private HOME too; the jail already binds it
            raise JailError(f"{JAIL_HOME} is the jail's private HOME and is bound by the jail")
        if bind.writable and not _under(bind.target, JAIL_LANE):
            raise JailError(f"writable bind {bind.target} is outside {JAIL_LANE}")
        if bind.target in seen:
            raise JailError(f"{bind.target} is bound twice")
        seen.add(bind.target)
        binds.append(bind)
    return sorted(binds, key=lambda bind: (len(PurePosixPath(bind.target).parts), bind.target))


def _check_stage_root(root: Path | None = None) -> Path:
    """``STAGE_ROOT`` itself must not contain ``$HOME``, the repository or the secrets."""

    stage_root = Path(root if root is not None else STAGE_ROOT).resolve()
    home = Path.home().resolve()
    if _is_relative(home, stage_root) or _is_relative(REPO_ROOT.resolve(), stage_root):
        raise JailError(f"STAGE_ROOT {STAGE_ROOT} contains $HOME or the repository")
    for secret in {Path(SECRETS).resolve(), secrets_directory().resolve()}:
        if _is_relative(secret, stage_root) or _is_relative(stage_root, secret):
            raise JailError(f"STAGE_ROOT {STAGE_ROOT} overlaps the secrets")
    return stage_root


def _check_source(source: Path, *, stage: Path, stage_root: Path) -> None:
    """Refuse a source that would expose anything but this team's stage or the shared toolchain.

    Every source must resolve under ``STAGE_ROOT``: the stage holds the kit, the data and the
    lane, so nothing else of the host -- ``$HOME``, ``/etc``, a Windows drive under ``/mnt`` --
    has any business in a jail. The narrower checks before that rule name the reason precisely.
    """

    resolved = Path(source).resolve()
    home = Path.home().resolve()
    if resolved == Path("/") or _is_relative(home, resolved):
        raise JailError(f"{source} would expose $HOME")
    if any(part.startswith(".codex") for part in resolved.parts):
        raise JailError(f"{source} is Codex's own configuration")
    for secret in {Path(SECRETS).resolve(), secrets_directory().resolve()}:
        if _is_relative(resolved, secret) or _is_relative(secret, resolved):
            raise JailError(f"{source} would expose the secrets")
    repo = REPO_ROOT.resolve()
    if _is_relative(resolved, repo) or _is_relative(repo, resolved):
        raise JailError(f"{source} would expose the repository")
    if not _is_relative(resolved, stage_root):
        raise JailError(
            f"{source} is outside {STAGE_ROOT}; the stage holds everything a jail binds"
        )
    if resolved == stage_root:
        raise JailError(f"{source} would expose every team's stage")
    first = resolved.relative_to(stage_root).parts[0]
    if first not in SHARED_STAGE_DIRS and not _is_relative(resolved, stage.resolve()):
        raise JailError(f"{source} belongs to another team's stage")


def _overlaps(a: Path, b: Path) -> bool:
    """Equal, or one inside the other (both already resolved)."""

    return a == b or _is_relative(a, b) or _is_relative(b, a)


def _mailbox_sources(spec, binds):
    """Permit only the canonical inbox exception, never its host-private siblings."""
    from .ipc_mailbox import MailboxEndpoint

    endpoint = MailboxEndpoint(Path(spec.stage), namespace=spec.namespace)
    targets = {bind.target: bind for bind in binds if _under(bind.target, endpoint.target)}
    expected = {bind.target: bind for bind in endpoint.binds}
    related = [
        bind for bind in binds if _overlaps(bind.source.resolve(), endpoint.host_root.resolve())
    ]
    if not targets and not related:
        return None
    if targets != expected or any(bind not in endpoint.binds for bind in related):
        raise JailError("feedback requires the own-stage read-only mailbox and writable inbox")
    for bind in endpoint.binds:
        if bind.source.resolve() != bind.source:
            raise JailError("mailbox bind sources must be real own-stage directories")
    return endpoint


def _check_writable_sources(
    stage: Path,
    *,
    writable: Sequence[Path],
    read_only: Sequence[Path],
    lane_binds: Sequence[Path],
    mailbox=None,
) -> None:
    """Ruling R-WRITABLE-SOURCES: a writable bind's source lies inside this team's own lane
    directory (the private HOME keeps its own dedicated bind), and no writable source -- the HOME
    included -- equals, contains or lies inside any read-only source: the shared toolchain, the
    blanks, the kit, the data mount, the clock or the cfg. A writable path to a read-only mount
    is a way to rewrite it, for this team or, through the shared toolchain, for every team.
    """

    lane = (Path(stage) / "lane").resolve()
    inbox = mailbox.inbox.resolve() if mailbox is not None else None
    for source in lane_binds:
        if Path(source).resolve() != inbox and not _is_relative(Path(source).resolve(), lane):
            raise JailError(
                f"writable bind source {source} is outside the team's lane {Path(stage) / 'lane'}"
            )
    for source in writable:
        resolved = Path(source).resolve()
        for other in read_only:
            if mailbox is not None and resolved == inbox and Path(other).resolve() == mailbox.root:
                continue  # Validated RO public root, with only this exact nested inbox RW.
            if _overlaps(resolved, Path(other).resolve()):
                raise JailError(f"writable source {source} overlaps read-only source {other}")


def _check_unit(unit: str, team: str) -> None:
    if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
        raise JailError(f"unit name must match {_UNIT.pattern}: {unit!r}")
    if team in unit:
        raise JailError("the unit name is visible to the host; it must not carry the team id")


def jail_argv(
    spec: JailSpec,
    inner: Sequence[str],
    *,
    cli: Path,
    venv: Path,
    unit: str | None = None,
    model_socket: Path | None = None,
) -> list[str]:
    """``systemd-run --user --scope`` + ``taskset`` + ``bwrap`` around ``inner``.

    Pure: nothing is executed and only ``venv/pyvenv.cfg`` is read. Existence of the sources is
    :func:`assert_jail_ready`'s job, just before a launch.
    """

    from .cpu_budget import require_cpu_subset

    selected_cpus = require_cpu_subset(spec.cpus)
    inner = [str(item) for item in inner]
    if not inner or not inner[0].startswith("/"):
        raise JailError("the jailed command must start with an absolute path")
    if unit is not None:
        _check_unit(unit, spec.team)
    stage = Path(spec.stage)
    stage_root = _check_stage_root(spec.stage_root)
    relative = (
        stage.resolve().relative_to(stage_root).parts
        if _is_relative(stage.resolve(), stage_root)
        else ()
    )
    if len(relative) != 1 or relative[0] in SHARED_STAGE_DIRS:
        raise JailError(f"a team stage must be a direct child of {STAGE_ROOT}: {stage}")
    python_home = venv_python_home(venv)
    home = Bind(stage / "home", JAIL_HOME, True)
    binds = _team_binds(spec, home)
    mailbox = _mailbox_sources(spec, binds)
    blank_file, blank_dir = blank_paths(spec.stage_root)
    for source in (
        Path(cli), Path(venv), python_home, home.source, blank_file, blank_dir,
        *(b.source for b in binds),
    ):  # fmt: skip
        _check_source(source, stage=stage, stage_root=stage_root)
    _check_writable_sources(
        stage,
        writable=[home.source, *(b.source for b in binds if b.writable)],
        read_only=[
            Path(cli), Path(venv), python_home, blank_file, blank_dir,
            *(b.source for b in binds if not b.writable),
        ],
        lane_binds=[b.source for b in binds if b.writable],
        mailbox=mailbox,
    )  # fmt: skip
    cpus = ",".join(str(cpu) for cpu in sorted(selected_cpus))
    argv = ["systemd-run", "--user", "--scope", "--quiet"]
    if unit is not None:
        argv.append(f"--unit={unit}")
    argv += [
        "-p", f"AllowedCPUs={cpus}",
        "-p", f"CPUQuota={spec.cpu_quota}",
        "-p", f"MemoryMax={spec.memory_max}",
        "-p", f"TasksMax={TASKS_MAX}",
        "taskset", "-c", cpus,
        "bwrap", "--die-with-parent", "--new-session",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net", "--unshare-cgroup-try",
        "--hostname", JAIL_HOSTNAME,
    ]  # fmt: skip
    for path in SYSTEM_RO_BINDS:
        argv += ["--ro-bind", path, path]
    for path in OPTIONAL_SYSTEM_RO_BINDS:
        argv += ["--ro-bind-try", path, path]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    if model_socket is not None:
        model_socket = Path(model_socket)
        _check_source(model_socket, stage=stage, stage_root=stage_root)
        if not stat.S_ISSOCK(model_socket.lstat().st_mode):
            raise JailError("model relay must be this stage's Unix socket")
        release = Path(cli).parent / ("release-" + Path(cli).name.removeprefix("codex-"))
        helpers = {
            "/opt/t9/transport.py": Path(cli).parent / "model_transport.py",
            "/opt/t9/wrapper.py": Path(cli).parent / "jail_wrapper.py",
        }
        if not release.is_dir():
            raise JailError("the complete pinned Codex release is missing")
        _check_source(release, stage=stage, stage_root=stage_root)
        argv += ["--ro-bind", str(release), "/opt/t9/release"]
        for target, source in helpers.items():
            _check_source(source, stage=stage, stage_root=stage_root)
            if source.is_symlink() or not source.is_file() or source.stat().st_mode & 0o222:
                raise JailError("the pinned transport helpers must be read-only regular files")
            argv += ["--ro-bind", str(source), target]
        argv += ["--ro-bind", str(model_socket), "/opt/t9/model.sock"]
        inner = [
            str(Path(venv) / "bin/python"),
            "/opt/t9/wrapper.py",
            str(Path(venv) / "bin/python"),
            *inner,
        ]
    argv += [
        "--ro-bind", str(cli), JAIL_CLI,
        "--ro-bind", str(venv), str(venv),
        "--ro-bind", str(python_home), str(python_home),
        "--bind", str(home.source), JAIL_HOME,
        "--setenv", "HOME", JAIL_HOME,
    ]  # fmt: skip
    # Organizer-created targets under ~/.codex, generated here and never taken from spec.binds
    # (whose targets may not name .codex at all): read-only blanks over everything that could
    # configure a later segment.
    for name in PROTECTED_CODEX_FILES:
        argv += ["--ro-bind", str(blank_file), f"{JAIL_CODEX_DIR}/{name}"]
    for name in PROTECTED_CODEX_DIRS:
        argv += ["--ro-bind", str(blank_dir), f"{JAIL_CODEX_DIR}/{name}"]
    for name in (*HOST_PLUMBING_ENV, *SYSTEMD_INJECTED_ENV):
        argv += ["--unsetenv", name]
    argv += ["--dir", JAIL_WORK]
    # The CLI's working-directory placeholders (R-WORK-PLACEHOLDERS), created in the root tmpfs
    # while it is still writable; the final remount makes them read-only with the rest of /work.
    for name in CLI_WORK_PLACEHOLDER_DIRS:
        argv += ["--dir", f"{JAIL_WORK}/{name}"]
    for name in CLI_WORK_PLACEHOLDER_FILES:
        argv += ["--ro-bind", str(blank_file), f"{JAIL_WORK}/{name}"]
    for bind in binds:
        argv += ["--bind" if bind.writable else "--ro-bind", str(bind.source), bind.target]
    # Last mount operation: the root tmpfs (and /work itself) becomes read-only, so a write
    # outside the lane, HOME and /tmp fails loudly instead of vanishing with the session.
    argv += ["--remount-ro", "/"]
    argv += ["--chdir", spec.workdir, *inner]
    return argv


def assert_jail_ready(spec: JailSpec, *, cli: Path, venv: Path) -> None:
    """Every source exists, the CLI is a read-only regular file, and the jail tools are present."""

    problems: list[str] = list(_check_blanks(spec.stage_root))
    cli = Path(cli)
    if cli.is_symlink() or not cli.is_file():
        problems.append(f"pinned CLI {cli} is not a regular file")
    elif stat.S_IMODE(cli.stat().st_mode) & 0o222:
        problems.append(f"pinned CLI {cli} is writable; pins are 0555")
    try:
        python_home = venv_python_home(venv)
    except JailError as error:
        problems.append(str(error))
    else:
        if not python_home.is_dir():
            problems.append(f"interpreter {python_home} is missing")
    sources = [Path(spec.stage) / "home", *(bind.source for bind in spec.binds)]
    problems += [
        f"bind source {source} does not exist" for source in sources if not source.exists()
    ]
    problems += [f"{tool} is not installed" for tool in JAIL_TOOLS if shutil.which(tool) is None]
    if problems:
        raise JailError("; ".join(problems))


def host_plumbing_env() -> dict[str, str]:
    """What ``systemd-run --user`` needs from the host to reach the user manager."""

    env = {name: os.environ[name] for name in HOST_PLUMBING_ENV if os.environ.get(name)}
    if "XDG_RUNTIME_DIR" not in env:
        runtime_dir = Path(f"/run/user/{os.getuid()}")
        if runtime_dir.is_dir():
            env["XDG_RUNTIME_DIR"] = str(runtime_dir)  # cron and services may not set it
    return env


def run_in_jail(
    spec: JailSpec,
    inner: Sequence[str],
    *,
    cli: Path,
    venv: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
    unit: str | None = None,
) -> subprocess.CompletedProcess:
    """Run a non-model command in the jail (OS probes, smoke tests) and capture its output."""

    ensure_blanks()
    assert_home_untampered(spec.stage, binds=spec.binds)
    assert_jail_ready(spec, cli=cli, venv=venv)
    argv = jail_argv(spec, inner, cli=cli, venv=venv, unit=unit)
    full_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC", **host_plumbing_env()}
    full_env.update(env or {})
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv,
        env=full_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


__all__ = [
    "ALLOWED_TARGET_ROOTS",
    "CLI_VERSIONS",
    "HOST_PLUMBING_ENV",
    "OPTIONAL_SYSTEM_RO_BINDS",
    "SYSTEMD_INJECTED_ENV",
    "JAIL_CFG",
    "JAIL_CLI",
    "JAIL_CLOCK",
    "JAIL_DATA",
    "JAIL_HOME",
    "JAIL_KIT",
    "JAIL_LANE",
    "JAIL_WORK",
    "REPO_ROOT",
    "SECRETS",
    "SECRETS_ENV",
    "SHARED_STAGE_DIRS",
    "STAGE_ROOT",
    "TOOLCHAIN_RECORD",
    "UV_LOCK",
    "VENV_IMPORTS",
    "VENV_PACKAGES",
    "Bind",
    "JailError",
    "JailSpec",
    "LockPins",
    "PinnedCliMismatch",
    "TokenError",
    "TokenMissing",
    "JAIL_CODEX_DIR",
    "PROTECTED_CODEX_DIRS",
    "PROTECTED_CODEX_FILES",
    "CLI_WORK_EMPTY_DIRS",
    "CLI_WORK_PLACEHOLDER_DIRS",
    "CLI_WORK_PLACEHOLDER_FILES",
    "assert_home_untampered",
    "assert_jail_ready",
    "blank_paths",
    "ensure_blanks",
    "read_toolchain",
    "verify_pinned_cli",
    "build_jail_venv",
    "freeze_tree",
    "host_plumbing_env",
    "jail_argv",
    "lock_pins",
    "pin_cli",
    "run_in_jail",
    "secrets_directory",
    "token_metadata",
    "sha256_file",
    "token_env",
    "tree_sha256",
    "venv_python_home",
    "venv_report",
    "verify_cli",
    "write_private_json",
]
