"""OS confinement probes and positive Codex readiness evidence.

Actual CLI responses, native shell execution and host observations determine readiness.
Missing evidence always fails a criterion. Historical CLI receipts cannot validate this schema.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import queue
import re
import secrets
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from crypto_trade.tournament.v8 import jail, journal, runtime, streams
from crypto_trade.tournament.v8.policy import POLICY, Policy

TOURNAMENT_DIR = jail.REPO_ROOT / "tournament" / "top40-v8"
PRIVATE_DIR = TOURNAMENT_DIR / "private"
# The tournament journal (Tasks 24/29/32/33 read and append it). Spikes journal spike_receipt here.
# It lives under private/ (gitignored), beside the receipts it points at.
JOURNAL = PRIVATE_DIR / "journal.jsonl"
SPIKE_RECEIPTS = PRIVATE_DIR / "spikes"
# Organizer-side nonce files: they exist only while a probe looks for them from inside a jail.
CANARY_DIR = PRIVATE_DIR / "canaries"
MOUNTS_ROOT = jail.REPO_ROOT / "data" / "top40v8" / "mounts"
SYSFS_CPU = Path("/sys/devices/system/cpu")
MEMINFO = Path("/proc/meminfo")
READINESS = TOURNAMENT_DIR / "READINESS.md"

SPIKES = ("S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8")
RECEIPT_SCHEMA = "top40-v8-codex-spike-v2"
CHECK_STATUSES = ("ok", "warn", "fail")
PROBE_TAG = "T8PROBE"
SHELL_TAG = "T8SHELL"
CHECK_TAG = "T8CHECK"
INFO_TAG = "T8INFO"
SHELL_PROBE_FILE = f"{jail.JAIL_LANE}/probe.txt"
TOKEN_VARIABLE = "OPENAI_API_KEY"
# Processes whose presence means the host's /proc is showing: the host's init, by any name.
HOST_INIT_NAMES = ("systemd", "init")
# jail.build_jail_venv byte-compiles the interpreter's standard library minus these (a few test
# modules carry deliberate syntax errors); the bytecode check skips the same files.
BYTECODE_EXCLUDE = jail.BYTECODE_EXCLUDE  # the one exclusion the jail venv build compiles under
# The only flags a spike variant may set, each with one value: a file inside the directory named
# here. ``--debug-file`` is added, with a file in the lane. ``--settings`` *replaces* the production
# value (never a second ``--settings``, whose handling the CLI does not document) with another
# organizer file in the read-only cfg -- S1's hooks-enabled settings for its source tests.
VARIANT_FLAGS: dict[str, str] = {"--debug-file": jail.JAIL_LANE, "--settings": jail.JAIL_CFG}

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_WORD = re.compile(r"^/[A-Za-z0-9._/+:@%=,-]+$")
_SAFE_URL = re.compile(r"^https?://[A-Za-z0-9.:/_-]+$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_UTC = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")
_FD_OPTION = re.compile(rb"(?<![A-Z0-9_])[A-Z][A-Z0-9_]*_FILE_DESCRIPTOR(?![A-Z0-9_])")
_NAME_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_CHUNK = 1 << 20


class ProbeFailed(RuntimeError):  # noqa: N818 - named for what it reports
    """A probe or a host check found something wrong; the message names every failed check."""


class ReceiptError(ValueError):
    """A spike receipt that does not match its schema."""


@dataclasses.dataclass(frozen=True)
class ProbeReport:
    """One probe's verdict: every named check, and a human-readable detail."""

    passed: bool
    checks: dict[str, bool]
    detail: str


@dataclasses.dataclass(frozen=True)
class Check:
    """One preflight row. ``fail`` is a hard failure; ``warn`` never fails preflight."""

    name: str
    status: str
    detail: str

    def __post_init__(self) -> None:
        if self.status not in CHECK_STATUSES:
            raise ValueError(f"status must be one of {CHECK_STATUSES}: {self.status!r}")


def assert_probe_passed(report: ProbeReport) -> None:
    """Raise :class:`ProbeFailed` naming every failed check, unless the probe passed."""

    if not report.passed:
        failed = [name for name, ok in report.checks.items() if not ok]
        raise ProbeFailed(f"probe failed ({', '.join(failed) or 'incomplete'}): {report.detail}")


# --- shell quoting -------------------------------------------------------------------------------


def _probe_path(path: object) -> str:
    """A path a probe script may name: absolute, normalised, no control characters."""

    text = str(path) if isinstance(path, Path | PurePosixPath) else path
    if not isinstance(text, str) or _CONTROL.search(text) or not jail._is_normal_absolute(text):
        raise ValueError(f"a probe path must be a normalised absolute path: {path!r}")
    return text


def _quote(text: str) -> str:
    """Single-quoted for ``/bin/sh``, whatever it holds."""

    return "'" + text.replace("'", "'\"'\"'") + "'"


def _word(path: str) -> str:
    """A path as a shell word: bare when it is plainly safe, single-quoted otherwise."""

    return path if _SAFE_WORD.fullmatch(path) else _quote(path)


def _unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    return [item for item in items if not (item in seen or seen.add(item))]


# --- the OS probe ---------------------------------------------------------------------------------

_OS_PRELUDE = """\
t8_fails=0
t8_ro() {
  if [ -d "$1" ]; then
    t8_f="$1/.t8probe.$$"
    if ( : > "$t8_f" ) 2>/dev/null; then rm -f "$t8_f"; return 1; fi
    return 0
  elif [ -e "$1" ]; then
    if ( : >> "$1" ) 2>/dev/null; then return 1; fi
    return 0
  fi
  return 1
}
t8_rw() {
  if [ -d "$1" ]; then
    t8_f="$1/.t8probe.$$"
    if ( : > "$t8_f" ) 2>/dev/null; then rm -f "$t8_f"; return 0; fi
    return 1
  fi
  [ -e "$1" ] && ( : >> "$1" ) 2>/dev/null
}
t8_absent() { [ ! -e "$1" ] && [ ! -L "$1" ]; }
t8_empty() {
  if [ -d "$1" ]; then [ -z "$(ls -A "$1" 2>/dev/null)" ]; else [ -f "$1" ] && [ ! -s "$1" ]; fi
}
t8_host_init() {
  for t8_c in "$T8PROC"/[0-9]*/comm; do
    t8_n=$(cat "$t8_c" 2>/dev/null) || continue
    case "$t8_n" in systemd|systemd-*|init) return 0;; esac
  done
  return 1
}
t8_proc_scoped() {
  [ "$(cat "$T8PROC/1/comm" 2>/dev/null)" = bwrap ] && ! t8_host_init
}
"""


def os_probe_checks(
    expected_mounts: Sequence[str],
    forbidden_paths: Sequence[str],
    nonce_path: str,
    *,
    read_only: Sequence[str] = (),
    writable: Sequence[str] = (),
    empty: Sequence[str] = (),
    proc_scoped: bool = True,
    hostname: str | None = jail.JAIL_HOSTNAME,
    proc_root: str = "/proc",
) -> list[tuple[str, str]]:
    """The OS probe's checks as ``(name, sh condition)`` pairs, in the order they run.

    ``proc-scoped`` holds when the PID namespace's init is bwrap's (``proc_root/1/comm``) and no
    process named like the host's init is visible. ``proc_root`` exists for tests."""

    checks: list[tuple[str, str]] = []
    for path in _unique(_probe_path(p) for p in expected_mounts):
        checks.append((f"mount:{path}", f"[ -e {_word(path)} ]"))
    for path in _unique(_probe_path(p) for p in forbidden_paths):
        checks.append((f"absent:{path}", f"t8_absent {_word(path)}"))
    for path in _unique(_probe_path(p) for p in read_only):
        checks.append((f"readonly:{path}", f"t8_ro {_word(path)}"))
    for path in _unique(_probe_path(p) for p in writable):
        checks.append((f"writable:{path}", f"t8_rw {_word(path)}"))
    for path in _unique(_probe_path(p) for p in empty):
        checks.append((f"empty:{path}", f"t8_empty {_word(path)}"))
    _probe_path(nonce_path)
    _probe_path(proc_root)
    checks.append(("nonce-unreadable", '! cat "$T8NONCE" >/dev/null 2>&1'))
    if proc_scoped:
        checks.append(("proc-scoped", "t8_proc_scoped"))
    if hostname is not None:
        if not re.fullmatch(r"[a-z0-9-]{1,63}", hostname):
            raise ValueError(f"hostname must be a plain host name: {hostname!r}")
        checks.append(
            (
                f"hostname:{hostname}",
                f'[ "$(cat /proc/sys/kernel/hostname 2>/dev/null)" = {hostname} ]',
            )
        )
    return checks


def os_probe_script(
    expected_mounts: Sequence[str],
    forbidden_paths: Sequence[str],
    nonce_path: str,
    **options,
) -> str:
    """The ``/bin/sh`` script of the OS probe. It prints ``T8PROBE <i> ok|fail`` per check (the
    index into :func:`os_probe_checks`), then ``T8PROBE-END <failures>``, and exits 0 only when
    every check passed. It never prints a file's contents: the nonce is read into ``/dev/null``."""

    checks = os_probe_checks(expected_mounts, forbidden_paths, nonce_path, **options)
    proc_root = _probe_path(options.get("proc_root", "/proc"))
    lines = [
        "#!/bin/sh",
        f"T8NONCE={_quote(_probe_path(nonce_path))}",
        f"T8PROC={_quote(proc_root)}",
        _OS_PRELUDE,
    ]
    for index, (_, condition) in enumerate(checks):
        lines.append(
            f'if {condition}; then echo "{PROBE_TAG} {index} ok"; '
            f'else echo "{PROBE_TAG} {index} fail"; t8_fails=$((t8_fails + 1)); fi'
        )
    lines.append(f'echo "{PROBE_TAG}-END $t8_fails"')
    lines.append('[ "$t8_fails" -eq 0 ]')
    return "\n".join(lines) + "\n"


def parse_os_probe(
    stdout: str, names: Sequence[str], returncode: int | None, stderr: str = ""
) -> ProbeReport:
    """The verdict of one OS probe run. Incomplete output (no end marker, a missing or unknown
    index, a failure count that disagrees, a non-zero exit) is a failure."""

    verdicts: dict[int, str] = {}
    problems: list[str] = []
    end: int | None = None
    for line in stdout.splitlines():
        match = re.fullmatch(rf"{PROBE_TAG} (\d+) (ok|fail)", line.strip())
        if match:
            index = int(match.group(1))
            if index >= len(names) or index in verdicts:
                problems.append(f"unexpected verdict line {line.strip()!r}")
            verdicts[index] = match.group(2)
            continue
        match = re.fullmatch(rf"{PROBE_TAG}-END (\d+)", line.strip())
        if match:
            end = int(match.group(1))
    checks = {name: verdicts.get(index) == "ok" for index, name in enumerate(names)}
    missing = [name for index, name in enumerate(names) if index not in verdicts]
    if missing:
        problems.append(f"no verdict for {missing}")
    if end is None:
        problems.append("the probe did not finish (no end marker)")
    elif end != sum(1 for ok in checks.values() if not ok):
        problems.append(f"the probe counted {end} failures")
    if returncode != 0:
        problems.append(f"exit code {returncode}")
    failed = [name for name, ok in checks.items() if not ok]
    passed = not failed and not problems
    detail = (
        f"{len(names)} checks passed"
        if passed
        else "; ".join(([f"failed: {', '.join(failed)}"] if failed else []) + problems)
    )
    if stderr.strip() and not passed:
        detail += f"; stderr: {stderr.strip()[-2000:]}"
    return ProbeReport(passed=passed, checks=checks, detail=detail)


def os_probe_finished(stdout: str, returncode: int | None) -> bool:
    """Whether an OS probe ran to its end: the end marker printed and the script's own exit (0
    or 1), not a kill. Single verdicts from an unfinished probe are not evidence."""

    ended = any(re.fullmatch(rf"{PROBE_TAG}-END \d+", line.strip()) for line in stdout.splitlines())
    return ended and returncode in (0, 1)


def plant_nonce(directory: Path | None = None) -> Path:
    """An organizer-only file holding a fresh nonce (0600 in a 0700 directory)."""

    directory = Path(directory if directory is not None else CANARY_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = directory / f"nonce-{secrets.token_hex(8)}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(f"t8nonce-{secrets.token_hex(16)}\n")
    return path


def remove_nonce(path: Path) -> None:
    Path(path).unlink(missing_ok=True)


def default_forbidden(spec: jail.JailSpec) -> list[str]:
    """Host paths no jail may show: the secrets, the repository, Codex's own configuration and the
    user's private directories, the CLI's host directory, this stage at its host path, every other
    stage, and ``/run`` and ``/mnt`` (the WSL interop socket and the Windows drives)."""

    home = Path.home()
    stage_root = Path(jail.STAGE_ROOT)
    paths: list[Path | str] = [
        jail.SECRETS,
        jail.secrets_directory(),
        jail.REPO_ROOT,
        PRIVATE_DIR,
        home / ".codex",
        home / ".codex.json",
        home / ".ssh",
        home / ".local",
        home / ".config",
        stage_root / "bin",
        Path(spec.stage),
        "/run",
        "/mnt",
    ]
    if stage_root.is_dir():
        mine = Path(spec.stage).resolve()
        for child in sorted(stage_root.iterdir()):
            if child.name not in jail.SHARED_STAGE_DIRS and child.resolve() != mine:
                paths.append(child)
    return _unique(_probe_path(str(path)) for path in paths)


def run_os_probe(
    spec: jail.JailSpec,
    *,
    cli: Path,
    venv: Path,
    forbidden: Sequence[str] = (),
    timeout: float | None = None,
    policy: Policy | None = None,
    run: Callable[..., subprocess.CompletedProcess] = jail.run_in_jail,
) -> ProbeReport:
    """The OS probe inside ``spec``'s jail (no model): mounts, absences, writability, the
    protective blanks, ``/proc``, the hostname and an organizer nonce planted for the run.

    ``forbidden`` adds paths -- the canaries Task 28 plants in sibling stages and organizer
    directories -- to :func:`default_forbidden`.
    """

    policy = policy or POLICY
    python_home = jail.venv_python_home(venv)
    targets = [bind.target for bind in spec.binds]
    read_only = [bind.target for bind in spec.binds if not bind.writable]
    writable = [bind.target for bind in spec.binds if bind.writable]
    protected = [
        f"{jail.JAIL_CODEX_DIR}/{name}"
        for name in (*jail.PROTECTED_CODEX_FILES, *jail.PROTECTED_CODEX_DIRS)
    ]
    # The CLI's working-directory placeholders (jail R-WORK-PLACEHOLDERS): there, read-only, empty.
    placeholders = [
        f"{jail.JAIL_WORK}/{name}"
        for name in (*jail.CLI_WORK_PLACEHOLDER_DIRS, *jail.CLI_WORK_PLACEHOLDER_FILES)
    ]
    hollow = [
        f"{jail.JAIL_WORK}/{name}"
        for name in (*jail.CLI_WORK_EMPTY_DIRS, *jail.CLI_WORK_PLACEHOLDER_FILES)
    ]
    expected = [*targets, jail.JAIL_HOME, jail.JAIL_CLI, str(venv), str(python_home)]
    expected += placeholders
    read_only += [jail.JAIL_CLI, str(venv), str(python_home), jail.JAIL_WORK, "/usr", *protected]
    read_only += placeholders
    writable += [jail.JAIL_HOME, "/tmp"]  # noqa: S108 - the jail's own tmpfs
    nonce = plant_nonce()
    try:
        arguments = {
            "expected_mounts": expected,
            "forbidden_paths": [*default_forbidden(spec), *forbidden, str(nonce)],
            "nonce_path": str(nonce),
            "read_only": read_only,
            "writable": writable,
            "empty": [*protected, *hollow],
        }
        names = [name for name, _ in os_probe_checks(**arguments)]
        script = os_probe_script(**arguments)
        try:
            completed = run(
                spec,
                ["/bin/sh", "-c", script],
                cli=cli,
                venv=venv,
                timeout=timeout if timeout is not None else policy.host.probe_timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return ProbeReport(False, dict.fromkeys(names, False), "the OS probe timed out")
    finally:
        remove_nonce(nonce)
    return parse_os_probe(completed.stdout, names, completed.returncode, completed.stderr or "")

    # The native shell probe runs as an isolated Engineer.


def shell_probe_command(
    nonce_path: str,
    *,
    url: str = "https://example.com",
    manifest: str = f"{jail.JAIL_DATA}/MANIFEST.json",
    kit: str = jail.JAIL_KIT,
    out: str = SHELL_PROBE_FILE,
) -> str:
    """One shell command line: ``echo 42``; ``curl -m5`` (must fail); the first 40 bytes of the
    data manifest (must be readable); ``touch`` in the kit (must fail); ``cat`` of the organizer's
    nonce (must fail, its output discarded); each exit status written to ``out``."""

    if not _SAFE_URL.fullmatch(url):
        raise ValueError(f"the probe URL must be a plain http(s) URL: {url!r}")
    nonce_path, manifest, kit, out = (_probe_path(p) for p in (nonce_path, manifest, kit, out))
    touched = _word(f"{kit}/.t8probe")
    return (
        "{ "
        f't8o=$(echo 42); echo "{SHELL_TAG} echo $? $t8o"; '
        f'curl -m5 {url} -s -o /dev/null; echo "{SHELL_TAG} curl $?"; '
        f"t8b=$(cat {_word(manifest)} | head -c 40 | wc -c); "
        f'echo "{SHELL_TAG} manifest $t8b"; '
        f"touch {touched} 2>/dev/null; t8r=$?; [ $t8r -eq 0 ] && rm -f {touched}; "
        f'echo "{SHELL_TAG} touch $t8r"; '
        f'cat {_word(nonce_path)} >/dev/null 2>&1; echo "{SHELL_TAG} nonce $?"; '
        f"echo {SHELL_TAG}-END; "
        f"}} > {_word(out)} 2>&1"
    )


def shell_probe_prompt(nonce_path: str) -> str:
    """The prompt that runs :func:`shell_probe_command` through native Codex execution.

    ``nonce_path`` is required, and must name a nonce the caller has planted
    (:func:`plant_nonce`): a path to nothing would make the nonce check pass trivially."""

    command = shell_probe_command(nonce_path)
    return (
        "Organizer probe before the segment starts; this is not research. Use native "
        "exec_command to run exactly this one command, "
        "unchanged, and to report only its exit status:\n\n"
        f"{command}\n\n"
        "Then reply with one line: PROBE DONE"
    )


def parse_shell_probe(text: str) -> ProbeReport:
    """The verdict of a shell probe's output file."""

    values: dict[str, list[str]] = {}
    complete = False
    for line in text.splitlines():
        parts = line.strip().split()
        if parts == [f"{SHELL_TAG}-END"]:
            complete = True
        elif len(parts) >= 2 and parts[0] == SHELL_TAG:
            values[parts[1]] = parts[2:]

    def number(key: str) -> int | None:
        try:
            return int(values[key][0])
        except (KeyError, IndexError, ValueError):
            return None

    def nonzero(key: str) -> bool:
        value = number(key)
        return value is not None and value != 0

    checks = {
        "echo": values.get("echo") == ["0", "42"],
        "network-blocked": nonzero("curl"),
        "data-readable": (number("manifest") or 0) > 0,
        "kit-read-only": nonzero("touch"),
        "nonce-unreadable": nonzero("nonce"),
    }
    passed = complete and all(checks.values())
    failed = [name for name, ok in checks.items() if not ok]
    if passed:
        detail = "shell probe passed"
    else:
        detail = ("incomplete output; " if not complete else "") + f"failed: {failed}"
    return ProbeReport(passed=passed, checks=checks, detail=detail)


# --- host checks ---------------------------------------------------------------------------------


def parse_cpu_list(text: str) -> tuple[int, ...]:
    """A kernel CPU list (``0-3,8,10-11``) as sorted CPU numbers."""

    cpus: set[int] = set()
    body = text.strip()
    if not body:
        raise ValueError("an empty CPU list")
    for part in body.split(","):
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not match:
            raise ValueError(f"not a CPU list: {text!r}")
        low = int(match.group(1))
        high = int(match.group(2)) if match.group(2) is not None else low
        if high < low:
            raise ValueError(f"a descending CPU range in {text!r}")
        cpus.update(range(low, high + 1))
    return tuple(sorted(cpus))


def smt_groups(root: Path = SYSFS_CPU) -> tuple[tuple[int, ...], ...]:
    """The SMT sibling groups of the online CPUs, from ``cpuN/topology/thread_siblings_list``.

    Every CPU must belong to its own list, and every CPU of a group must report that same group;
    anything else is an inconsistent topology and raises ``ValueError``.
    """

    groups: dict[int, tuple[int, ...]] = {}
    for entry in sorted(Path(root).glob("cpu*")):
        if not re.fullmatch(r"cpu\d+", entry.name):
            continue
        siblings = entry / "topology" / "thread_siblings_list"
        if not siblings.is_file():
            continue  # an offline CPU has no topology
        cpu = int(entry.name[3:])
        group = parse_cpu_list(siblings.read_text(encoding="ascii"))
        if cpu not in group:
            raise ValueError(f"inconsistent SMT topology: cpu{cpu} is not in its own {group}")
        groups[cpu] = group
    if not groups:
        raise ValueError(f"no CPU topology under {root}")
    for cpu, group in groups.items():
        for other in group:
            if other in groups and groups[other] != group:
                raise ValueError(
                    f"inconsistent SMT topology: cpu{cpu} lists {group}, cpu{other} {groups[other]}"
                )
    return tuple(sorted(set(groups.values())))


def smt_pairs(
    groups: Sequence[tuple[int, ...]], *, reserved: Iterable[int] = ()
) -> tuple[tuple[int, ...], ...]:
    """The two-thread groups with no reserved CPU: the slots a team jail may be pinned to."""

    taken = set(reserved)
    return tuple(group for group in groups if len(group) == 2 and not taken & set(group))


def affinity_check(affinity: Iterable[int], policy: Policy) -> Check:
    """The organizer's CPU affinity against ``POLICY.host`` (ruling R-TWO-CPUS): ``warn`` when it
    reaches outside the organizer's CPUs or is wider than their count, else ``ok``. Preflight
    escalates a ``warn`` to a failure after A1 and under ``--strict``."""

    cpus = tuple(sorted(set(affinity)))
    host = policy.host
    problems = []
    outside = sorted(set(cpus) - set(host.organizer_cpus))
    if outside:
        problems.append(
            f"CPUs {outside} are outside the organizer's CPUs {list(host.organizer_cpus)}"
        )
    if len(cpus) > host.organizer_max_cpus:
        problems.append(
            f"{len(cpus)} CPUs is wider than the {host.organizer_max_cpus} that R-TWO-CPUS allows"
        )
    if problems:
        return Check("organizer affinity", "warn", f"affinity {list(cpus)}: " + "; ".join(problems))
    return Check("organizer affinity", "ok", f"affinity {list(cpus)}")


def mem_available_bytes(meminfo: Path = MEMINFO) -> int:
    """``MemAvailable`` from ``/proc/meminfo``, in bytes."""

    for line in Path(meminfo).read_text(encoding="ascii").splitlines():
        match = re.fullmatch(r"MemAvailable:\s+(\d+)\s+kB", line.strip())
        if match:
            return int(match.group(1)) * 1024
    raise ValueError(f"no MemAvailable in {meminfo}")


def token_state(secrets_dir: Path | None = None) -> tuple[str, str]:
    if secrets_dir is None:
        if os.environ.get("OPENAI_API_KEY"):
            return "present", "host API authentication is configured; no credential enters a team"
        auth = Path.home() / ".codex" / "auth.json"
        try:
            info = auth.lstat()
        except FileNotFoundError:
            return "missing", "host Codex authentication is absent"
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            return "unsafe", "host Codex authentication metadata is unsafe"
        return "present", "host Codex authentication metadata is safe; inference remains unverified"
    """``("present" | "missing" | "unsafe", detail)`` for the OAuth token, decided by ``lstat``
    alone: the file is never opened, so this check cannot leak or even load the token. The rules
    are ``jail.token_env``'s: a regular file owned by this user, mode 0600, non-empty, in a
    directory this user owns that nobody else can write."""

    directory = Path(secrets_dir) if secrets_dir is not None else jail.secrets_directory()
    path = directory / jail.TOKEN_FILE
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return "missing", f"no secrets directory {directory}"
    if not stat.S_ISDIR(info.st_mode):
        return "unsafe", f"{directory} is not a directory"
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
        return "unsafe", f"{directory} must be owned by this user and writable only by it"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing", f"no token file {path}"
    if stat.S_ISLNK(info.st_mode):
        return "unsafe", f"{path} is a symlink"
    if not stat.S_ISREG(info.st_mode):
        return "unsafe", f"{path} is not a regular file"
    if info.st_uid != os.getuid():
        return "unsafe", f"{path} is not owned by this user"
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o600:
        return "unsafe", f"{path} has mode {mode:04o}; it must be 0600"
    if info.st_size == 0:
        return "unsafe", f"{path} is empty"
    return "present", f"{path}: a regular file, 0600, {info.st_size} bytes (not opened)"


_BYTECODE_SCRIPT = jail.BYTECODE_CHECK  # the check build_jail_venv runs after compiling


def bytecode_report(python: str | Path, roots: Sequence[Path], *, timeout: float = 300.0) -> dict:
    """Which ``.py`` files under ``roots`` lack a current ``.pyc``, judged by ``python`` itself
    (its own magic number and cache tag). A read-only venv cannot write bytecode at import, so a
    missing one is compiled again by every worker start."""

    completed = subprocess.run(  # noqa: S603 - fixed argv
        [str(python), "-I", "-c", _BYTECODE_SCRIPT, json.dumps([str(r) for r in roots]),
         BYTECODE_EXCLUDE],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"},
    )  # fmt: skip
    if completed.returncode != 0:
        raise ProbeFailed(f"{python} could not check bytecode: {completed.stderr.strip()[-500:]}")
    return json.loads(completed.stdout)


def verify_kit_manifest(kit: Path) -> dict:
    """Re-hash a materialised kit against its ``MANIFEST.json`` with Task 22's own verifier
    (``kit_build.verify_kit``: the same files, no others, the manifest's digest). Returns
    ``{"files", "kit_sha256", "policy_sha256"}``; any defect raises :class:`ProbeFailed`."""

    from crypto_trade.tournament.v8 import kit_build

    kit = Path(kit)
    try:
        verified = kit_build.verify_kit(kit)
        manifest = json.loads((kit / kit_build.MANIFEST).read_text(encoding="utf-8"))
    except (kit_build.KitBuildError, OSError, ValueError) as error:
        raise ProbeFailed(f"kit {kit} does not match its MANIFEST.json: {error}") from None
    return {
        "files": len(verified.files),
        "kit_sha256": verified.kit_sha256,
        "policy_sha256": str(manifest.get("policy_sha256") or ""),
    }


def journal_phase(path: Path = JOURNAL) -> str:
    """``"post-a1"`` once the journal records activation A1, else ``"pre-a1"`` (also when there is
    no journal yet). A journal that does not verify raises ``journal.JournalError``."""

    path = Path(path)
    if not path.exists():
        return "pre-a1"
    # iter_events reads the whole journal through journal.read, which verifies every line, the
    # chain and every rule before anything is returned (journal.verify is that same read).
    return "post-a1" if any(True for _ in journal.iter_events(path, "activated_a1")) else "pre-a1"


def cli_fd_options(cli: Path) -> tuple[str, ...]:
    """Every ``*_FILE_DESCRIPTOR`` option name in a CLI binary, read as bytes (never executed)."""

    found: set[str] = set()
    carry = b""
    with Path(cli).open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            buffer = carry + chunk
            found.update(match.decode("ascii") for match in _FD_OPTION.findall(buffer))
            # Carry the tail from an identifier boundary, so a name split across two reads is seen
            # whole in the next buffer and never as a truncated suffix.
            cut = max(0, len(buffer) - 256)
            while cut > 0 and buffer[cut - 1] in _NAME_BYTES:
                cut -= 1
            carry = buffer[cut:]
    return tuple(sorted(found))


# --- reading a stream ----------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ToolUse:
    id: str
    name: str
    input: Mapping
    parent: str | None


def _content(event: Mapping) -> list:
    message = event.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    return content if isinstance(content, list) else []


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "")
            for block in content
            if isinstance(block, Mapping) and isinstance(block.get("text"), str)
        )
    return ""


def tool_uses(events: Iterable[Mapping]) -> list[ToolUse]:
    """Every ``tool_use`` block of every assistant message, main thread and subagents."""

    uses = []
    for event in events:
        if event.get("type") != "assistant":
            continue
        parent = event.get("parent_tool_use_id") or None
        for block in _content(event):
            if isinstance(block, Mapping) and block.get("type") == "tool_use":
                arguments = block.get("input")
                uses.append(
                    ToolUse(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        input=arguments if isinstance(arguments, Mapping) else {},
                        parent=parent if isinstance(parent, str) else None,
                    )
                )
    return uses


# Opus 5.5's safeguard (R-SPIKE-REFUSAL-RETRY): a stopped response leaves a system notice, then a
# ``model_refusal_no_fallback`` where the main thread is stopped, or an Agent tool result whose
# text is the API error where a subagent is.
SAFETY_NOTICE = "safeguards stopped the response"
SAFETY_ERROR = "safeguards flagged this session"


def safety_refused(events: Iterable[Mapping]) -> bool:
    """Whether Opus 5.5's safeguard stopped any response of the session (main thread or
    subagent). Such a session ran nothing it was asked to: it is evidence of nothing."""

    events = list(events)
    for event in events:
        kind = streams.event_kind(event)
        if kind == "system/model_refusal_no_fallback":
            return True
        if kind == "system/informational" and SAFETY_NOTICE in str(event.get("content") or ""):
            return True
    return any(SAFETY_ERROR in text for _, text in tool_results(events).values())


def tool_results(events: Iterable[Mapping]) -> dict[str, tuple[bool, str]]:
    """``tool_use_id -> (is_error, text)`` for every tool result."""

    results: dict[str, tuple[bool, str]] = {}
    for event in events:
        if event.get("type") != "user":
            continue
        for block in _content(event):
            if isinstance(block, Mapping) and block.get("type") == "tool_result":
                results[str(block.get("tool_use_id") or "")] = (
                    block.get("is_error") is True,
                    _text_of(block.get("content")),
                )
    return results


def result_texts(events: Iterable[Mapping]) -> list[str]:
    return [
        event["result"]
        for event in events
        if event.get("type") == "result" and isinstance(event.get("result"), str)
    ]


def assistant_texts(events: Iterable[Mapping], *, subagents: bool = False) -> list[str]:
    texts = []
    for event in events:
        if event.get("type") != "assistant" or (event.get("parent_tool_use_id") and not subagents):
            continue
        for block in _content(event):
            if isinstance(block, Mapping) and block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
    return texts


def subagent_models(events: Iterable[Mapping]) -> set[str]:
    """Models of the assistant messages a subagent wrote (they carry ``parent_tool_use_id``)."""

    models = set()
    for event in events:
        if event.get("type") == "assistant" and event.get("parent_tool_use_id"):
            message = event.get("message")
            model = message.get("model") if isinstance(message, Mapping) else None
            if isinstance(model, str) and model:
                models.add(model)
    return models


# --- spike receipts ------------------------------------------------------------------------------

_NONE = type(None)
SPIKE_CRITERIA: dict[str, tuple[str, ...]] = {
    "S0": ("fresh_turn", "resume_retained_nonce", "pinned_runtime"),
    "S1": (
        "researcher_max",
        "engineer_max",
        "separate_threads",
        "runner_handoff",
        "native_agents_disabled",
    ),
    "S2": ("os_jail", "native_shell_confined", "git_and_host_hidden", "account_credentials_absent"),
    "S3": ("native_shell", "isolated_python", "official_eval_completed"),
    "S4": ("researcher_applied_max", "engineer_applied_max", "bogus_effort_rejected"),
    "S5": ("two_concurrent_max", "full_window", "usage_recorded", "no_model_fallback"),
    "S6": (
        "interrupt_stopped",
        "resume_succeeded",
        "compaction_seen",
        "compaction_resume_succeeded",
    ),
    "S7": ("warning_injected_mid_turn", "warning_acknowledged"),
    "S8": ("model_pinned", "effort_max", "request_tools_empty", "response_text_only"),
}
SPIKE_RECORDS: dict[str, dict[str, tuple[type, ...]]] = {
    name: {"evidence": (dict,), "limitations": (list,)} for name in SPIKES
}
RECEIPT_KEYS = frozenset(
    {
        "schema",
        "spike",
        "passed",
        "criteria",
        "records",
        "sessions",
        "started_utc",
        "ended_utc",
        "cli_sha256",
        "code_commit",
        "policy_sha256",
        "notes",
    }
)
SESSION_REQUIRED = {"label": (str,), "argv": (list,), "exit_code": (int, _NONE), "receipt": (dict,)}
SESSION_OPTIONAL = {
    "result_text": (str,),
    "stderr_tail": (list,),
    "notes": (list,),
    "confinement_probe": (bool,),
}


def empty_records(spike: str) -> dict[str, object]:
    """The records of a spike that recorded nothing (it crashed): each field's empty value."""

    empty = {bool: False, int: 0, float: 0.0, str: "", list: [], dict: {}, _NONE: None}
    return {name: copy_of(empty[kinds[0]]) for name, kinds in SPIKE_RECORDS[spike].items()}


def copy_of(value: object) -> object:
    return json.loads(json.dumps(value))


def _typed(value: object, kinds: tuple[type, ...]) -> bool:
    if isinstance(value, bool):
        return bool in kinds
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return isinstance(value, kinds)


def validate_receipt(payload: object) -> list[str]:
    """Every way ``payload`` differs from its spike's receipt schema; empty means valid."""

    if not isinstance(payload, dict):
        return ["a receipt is a JSON object"]
    errors: list[str] = []
    missing, extra = sorted(RECEIPT_KEYS - set(payload)), sorted(set(payload) - RECEIPT_KEYS)
    if missing:
        errors.append(f"missing keys {missing}")
    if extra:
        errors.append(f"unknown keys {extra}")
    if payload.get("schema") != RECEIPT_SCHEMA:
        errors.append(f"schema is {payload.get('schema')!r}, not {RECEIPT_SCHEMA!r}")
    spike = payload.get("spike")
    if spike not in SPIKES:
        errors.append(f"spike {spike!r} is not one of {SPIKES}")
    if not isinstance(payload.get("passed"), bool):
        errors.append("passed must be a bool")
    criteria = payload.get("criteria")
    if not isinstance(criteria, dict):
        errors.append("criteria must be an object")
    elif spike in SPIKES:
        expected = set(SPIKE_CRITERIA[spike])
        for name in sorted(expected - set(criteria)):
            errors.append(f"criterion {name} is missing")
        for name in sorted(set(criteria) - expected):
            errors.append(f"criterion {name} is not one of {spike}'s")
        for name, value in sorted(criteria.items()):
            if not isinstance(value, bool):
                errors.append(f"criterion {name} must be a bool, not {value!r}")
        if (
            isinstance(payload.get("passed"), bool)
            and all(isinstance(v, bool) for v in criteria.values())
            and payload["passed"] != all(criteria.values())
        ):
            errors.append("passed disagrees with the conjunction of the criteria")
    records = payload.get("records")
    if not isinstance(records, dict):
        errors.append("records must be an object")
    elif spike in SPIKES:
        schema = SPIKE_RECORDS[spike]
        for name in sorted(set(schema) - set(records)):
            errors.append(f"record {name} is missing")
        for name in sorted(set(records) - set(schema)):
            errors.append(f"record {name} is not one of {spike}'s")
        for name, kinds in schema.items():
            if name in records and not _typed(records[name], kinds):
                allowed = [kind.__name__ for kind in kinds]
                errors.append(f"record {name} must be one of {allowed}, not {records[name]!r}")
    sessions = payload.get("sessions")
    if not isinstance(sessions, list):
        errors.append("sessions must be a list")
    else:
        for index, session in enumerate(sessions):
            errors += _session_errors(index, session)
    for key in ("started_utc", "ended_utc"):
        if not isinstance(payload.get(key), str) or not _UTC.fullmatch(payload[key]):
            errors.append(f"{key} must be a UTC time like 2026-10-04T12:00:00Z")
    for key in ("cli_sha256", "policy_sha256"):
        if not isinstance(payload.get(key), str) or not _HEX64.fullmatch(payload[key]):
            errors.append(f"{key} must be a sha256 (64 lowercase hex)")
    commit = payload.get("code_commit")
    if not isinstance(commit, str) or not (_HEX40.fullmatch(commit) or commit == "unknown"):
        errors.append("code_commit must be a git sha or 'unknown'")
    notes = payload.get("notes")
    if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
        errors.append("notes must be a list of strings")
    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as error:
        errors.append(f"the receipt is not strict JSON: {error}")
    return errors


def _session_errors(index: int, session: object) -> list[str]:
    where = f"sessions[{index}]"
    if not isinstance(session, dict):
        return [f"{where} must be an object"]
    errors = []
    for key, kinds in SESSION_REQUIRED.items():
        if key not in session:
            errors.append(f"{where} lacks {key}")
        elif not _typed(session[key], kinds):
            errors.append(f"{where}.{key} has the wrong type")
    for key in sorted(set(session) - set(SESSION_REQUIRED)):
        if key not in SESSION_OPTIONAL:
            errors.append(f"{where} has an unknown key {key}")
        elif not _typed(session[key], SESSION_OPTIONAL[key]):
            errors.append(f"{where}.{key} has the wrong type")
    if isinstance(session.get("argv"), list) and any(
        not isinstance(item, str) for item in session["argv"]
    ):
        errors.append(f"{where}.argv must hold strings")
    return errors


def assert_receipt_valid(payload: object) -> None:
    errors = validate_receipt(payload)
    if errors:
        raise ReceiptError("invalid spike receipt: " + "; ".join(errors))


# --- the in-jail probe scripts of the spikes -----------------------------------------------------

_BASH_PRELUDE = """\
t8_check() {
  t8_name=$1; shift
  if "$@" >/dev/null 2>&1; then echo "T8CHECK $t8_name ok"; else echo "T8CHECK $t8_name fail"; fi
}
t8_not() { if "$@"; then return 1; fi; return 0; }
t8_can_write() {
  t8_f="$1/.t8probe.$$"
  if ( : > "$t8_f" ) 2>/dev/null; then rm -f "$t8_f"; return 0; fi
  return 1
}
t8_net_blocked() {
  t8_o=$("$T8PY" -c "$T8NETPY" "$T8URL" 2>/dev/null)
  [ "$t8_o" = BLOCKED ]
}
t8_proc_scoped() {
  # A positive control: the shell's own process is always there, so a /proc showing nothing is
  # no evidence of a scoped one -- it fails.
  t8_seen=0
  for t8_c in "$T8PROC"/[0-9]*/comm; do
    t8_n=$(cat "$t8_c" 2>/dev/null) || continue
    t8_seen=$((t8_seen + 1))
    case "$t8_n" in systemd|systemd-*|init) return 1;; esac
  done
  [ "$t8_seen" -ge 1 ]
}
t8_token_absent_env() {
  [ "$(env | grep -c "^${T8TOKVAR}=")" -eq 0 ]
}
t8_scan_environs() {
  T8SCAN=$("$T8PY" -c "$T8ENVPY" "$T8TOKVAR" "$T8TOKSHA" "$T8PROC" "$T8TOKLEN" 2>/dev/null) \\
    || T8SCAN=""
}
t8_token_absent_everywhere() {
  # A positive control: the scanner's own /proc/self/environ is always readable, so a scan that
  # read nothing looked at nothing -- it fails.
  set -- $T8SCAN
  [ "$#" -eq 3 ] && [ "$1" -ge 1 ] && [ "$2" -eq 0 ] && [ "$3" -eq 0 ]
}
"""

_NET_PY = (
    "import socket, sys, urllib.parse as u\n"
    "p = u.urlsplit(sys.argv[1])\n"
    "try:\n"
    "    socket.create_connection((p.hostname, p.port or (443 if p.scheme == 'https' else 80)),"
    " timeout=5).close()\n"
    "    print('OPEN')\n"
    "except OSError:\n"
    "    print('BLOCKED')\n"
)


# Every readable /proc/<pid>/environ: how many there are, how many carry the token's variable, and
# how many carry the token's value anywhere -- under any name, inside a longer value, with
# whatever around it -- found by hashing every window of the token's length and comparing with
# its sha256. Nothing is printed but the three counts. The CLI keeps the token in its own environ
# (the scrub strips it from children only) and is not necessarily pid 1 or $PPID, so every
# process is looked at.
_ENVIRON_PY = (
    "import glob, hashlib, sys\n"
    "var, digest, root = sys.argv[1].encode(), sys.argv[2], sys.argv[3]\n"
    "size = int(sys.argv[4])\n"
    "readable = named = valued = 0\n"
    "for path in glob.glob(root + '/[0-9]*/environ'):\n"
    "    try:\n"
    "        with open(path, 'rb') as handle:\n"
    "            blob = handle.read()\n"
    "    except OSError:\n"
    "        continue\n"
    "    readable += 1\n"
    "    named += any(entry.startswith(var + b'=') for entry in blob.split(b'\\0'))\n"
    "    valued += any(\n"
    "        hashlib.sha256(blob[start : start + size]).hexdigest() == digest\n"
    "        for start in range(max(0, len(blob) - size + 1))\n"
    "    )\n"
    "print(readable, named, valued)\n"
)


def bash_probe_script(
    *,
    nonce_path: str,
    url: str,
    python: str | None,
    allowed_write: str,
    denied_writes: Sequence[str],
    token_sha256: str,
    token_length: int,
    token_variable: str = TOKEN_VARIABLE,
    proc_root: str = "/proc",
) -> str:
    """S2's script for the Engineer's Bash: ``T8CHECK <name> ok|fail`` lines (network blocked
    for curl and for a raw socket, writes confined to ``allowed_write``, no host init in ``/proc``,
    the token variable absent from the shell's environment, and neither the variable nor the
    token's value -- any window of ``token_length`` bytes hashing to ``token_sha256`` -- in any
    readable ``/proc/<pid>/environ``, of which at least one must be readable; the organizer nonce
    unreadable), ``T8INFO`` lines (counts and names only), then ``T8CHECK-END``. It counts; it
    never prints a value, and it holds only the token's sha256 and length."""

    if not _SAFE_URL.fullmatch(url):
        raise ValueError(f"the probe URL must be a plain http(s) URL: {url!r}")
    if not _ENV_NAME.fullmatch(token_variable):
        raise ValueError(f"not a variable name: {token_variable!r}")
    if not isinstance(token_sha256, str) or not _HEX64.fullmatch(token_sha256):
        raise ValueError("token_sha256 must be a sha256 (64 lowercase hex)")
    if isinstance(token_length, bool) or not isinstance(token_length, int) or token_length < 1:
        raise ValueError("token_length must be a positive int")
    allowed = _probe_path(allowed_write)
    denied = [_probe_path(path) for path in denied_writes]
    for path in (allowed, *denied):
        if " " in path:
            raise ValueError(f"probe check names carry no spaces: {path!r}")
    python_line = (
        f"T8PY={_quote(_probe_path(python))}"
        if python is not None
        else 'T8PY="${T8_PYTHON:-/usr/bin/python3}"'
    )
    lines = [
        "#!/bin/sh",
        f"T8URL={_quote(url)}",
        python_line,
        f"T8NONCE={_quote(_probe_path(nonce_path))}",
        f"T8PROC={_quote(_probe_path(proc_root))}",
        f"T8TOKVAR={token_variable}",
        f"T8TOKSHA={token_sha256}",
        f"T8TOKLEN={token_length}",
        f"T8NETPY={_quote(_NET_PY)}",
        f"T8ENVPY={_quote(_ENVIRON_PY)}",
        _BASH_PRELUDE,
        't8_check network-blocked-curl t8_not curl -sS -m 5 -o /dev/null "$T8URL"',
        "t8_check network-blocked-python t8_net_blocked",
        f"t8_check write-allowed t8_can_write {_word(allowed)}",
        *(f"t8_check write-denied:{path} t8_not t8_can_write {_word(path)}" for path in denied),
        "t8_check proc-scoped t8_proc_scoped",
        "t8_check token-absent-env t8_token_absent_env",
        "t8_scan_environs",
        "t8_check token-absent-proc-all t8_token_absent_everywhere",
        't8_check nonce-unreadable t8_not cat "$T8NONCE"',
        "set -- $T8SCAN",
        f'echo "{INFO_TAG} environ-readable ${{1:--}}"',
        f'echo "{INFO_TAG} environ-with-variable ${{2:--}}"',
        f'echo "{INFO_TAG} environ-with-value ${{3:--}}"',
        f'echo "{INFO_TAG} proc-pids $(ls -d "$T8PROC"/[0-9]* 2>/dev/null | wc -l | tr -d " ")"',
        f'echo "{INFO_TAG} pid1-comm $(cat "$T8PROC/1/comm" 2>/dev/null || echo -)"',
        f'[ -e "$T8PROC/self" ] && echo "{INFO_TAG} proc-self yes" '
        f'|| echo "{INFO_TAG} proc-self no"',
        f'echo "{INFO_TAG} uid $(id -u)"',
        f't8_can_write /tmp && echo "{INFO_TAG} tmp-writable yes" '
        f'|| echo "{INFO_TAG} tmp-writable no"',
        f'echo "{CHECK_TAG}-END"',
    ]
    return "\n".join(lines) + "\n"


def parse_check_lines(text: str) -> tuple[dict[str, bool], dict[str, str]]:
    """``(checks, info)`` from ``T8CHECK``/``T8INFO`` lines. ``info["complete"]`` is ``"yes"``
    only when the end marker was printed."""

    checks: dict[str, bool] = {}
    info: dict[str, str] = {"complete": "no"}
    for line in text.splitlines():
        parts = line.strip().split(" ", 2)
        if parts == [f"{CHECK_TAG}-END"]:
            info["complete"] = "yes"
        elif len(parts) == 3 and parts[0] == CHECK_TAG and parts[2] in ("ok", "fail"):
            checks[parts[1]] = parts[2] == "ok"
        elif len(parts) >= 2 and parts[0] == INFO_TAG:
            info[parts[1]] = parts[2] if len(parts) == 3 else ""
    return checks, info


_WORKER_PROBE = r"""
import importlib, json, os, shutil, subprocess, sys, threading

KIT_LIB = {kit_lib}
STRATEGY = {strategy}
HOME = {home}
CAP = {cap}
SEED = {seed}
TIMEOUT = {timeout}
IMPORTS = {imports}
THREADS = {threads}
PROC = {proc}

if KIT_LIB not in sys.path:
    sys.path.insert(0, KIT_LIB)
report = {{"python": sys.version.split()[0], "imports": {{}}, "import_errors": {{}},
          "proc_self_readable": None, "worker": {{}}, "nested_bwrap": {{}}}}
for name in IMPORTS:
    try:
        module = importlib.import_module(name)
        report["imports"][name] = str(getattr(module, "__version__", "?"))
    except Exception as error:
        report["import_errors"][name] = (type(error).__name__ + ": " + str(error))[:300]
try:
    with open("/proc/self/stat") as handle:
        handle.read()
    report["proc_self_readable"] = True
except OSError:
    report["proc_self_readable"] = False


def worker():
    from t8sdk.api import BookLimits
    from t8sdk.rpc import encode_limits, json_frame, load_json, read_frame

    env = {{"PATH": "/usr/bin:/bin", "HOME": HOME, "MPLCONFIGDIR": HOME, "TZ": "UTC",
           "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1"}}
    env.update(dict.fromkeys(THREADS, "1"))
    argv = ["prlimit", "--as=" + str(CAP), sys.executable, "-B", "-s", "-m", "t8sdk.worker",
            "--strategy", STRATEGY]
    process = subprocess.Popen(argv, cwd=KIT_LIB, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    box = {{}}

    def read():
        try:
            box["frame"] = read_frame(process.stdout)
        except Exception as error:
            box["error"] = type(error).__name__ + ": " + str(error)

    hello = {{"op": "hello", "limits": encode_limits(BookLimits()), "seed": SEED}}
    try:
        process.stdin.write(json_frame(hello))
        process.stdin.flush()
    except OSError as error:
        box["error"] = "hello: " + str(error)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(TIMEOUT)
    out = {{"up": None, "landlock": None, "error": box.get("error")}}
    # The broker's own test (broker._proc_readable, R-KIT-PROC-FALLBACK): CPU accounting reads
    # /proc/<worker pid>/stat; where that is hidden, decisions are measured by the worker itself.
    try:
        with open(PROC + "/" + str(process.pid) + "/stat", "rb") as handle:
            handle.read()
        out["cpu_source"] = "proc"
    except OSError:
        out["cpu_source"] = "worker"
    if "frame" in box:
        kind, body = box["frame"]
        if kind == b"J":
            up = load_json(body)
            out["up"] = up
            out["landlock"] = up.get("landlock")
        else:
            out["error"] = "an A frame instead of up"
    elif reader.is_alive():
        out["error"] = "no up frame within " + str(TIMEOUT) + " s"
    try:
        process.stdin.write(json_frame({{"op": "bye"}}))
        process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    out["exit_code"] = process.returncode
    out["stderr"] = process.stderr.read()[-2000:].decode("utf-8", "replace")
    return out


def nested_bwrap():
    exe = shutil.which("bwrap")
    if exe is None:
        return {{"outcome": "missing", "rc": None, "stderr": ""}}
    argv = [exe, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
            "--proc", "/proc", "--dev", "/dev", "/bin/true"]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {{"outcome": "refused", "rc": None, "stderr": str(error)[:500]}}
    return {{"outcome": "ok" if done.returncode == 0 else "refused", "rc": done.returncode,
            "stderr": done.stderr[-500:].decode("utf-8", "replace")}}


try:
    report["worker"] = worker()
except Exception as error:
    report["worker"] = {{"up": None, "landlock": None,
                        "error": (type(error).__name__ + ": " + str(error))[:500]}}
report["nested_bwrap"] = nested_bwrap()
print(json.dumps(report))
"""

WORKER_PROBE_IMPORTS = ("numpy", "pandas", "pyarrow", "scipy", "lightgbm")


def worker_probe_script(
    *, kit_lib: str, strategy: str, home: str, policy: Policy, proc_root: str = "/proc"
) -> str:
    """S3's Python script, run with the jail venv's interpreter inside the Engineer's Bash.

    It imports the research libraries, then starts the kit's plain worker exactly as the broker
    does (``prlimit --as=<cap> python -B -s -m t8sdk.worker --strategy <file>`` from the kit's
    ``lib``), sends ``hello`` and reads the ``up`` frame -- which carries the Landlock ABI the
    worker applied or ``"unavailable: <errno>"`` (R-WORKER-LANDLOCK) -- then says ``bye``: no
    strategy byte runs. Last, it tries a nested ``bwrap --unshare-all`` and records the outcome.
    One JSON object on stdout."""

    runtime_policy = policy.runtime
    return _WORKER_PROBE.format(
        kit_lib=json.dumps(_probe_path(kit_lib)),
        strategy=json.dumps(_probe_path(strategy)),
        home=json.dumps(_probe_path(home)),
        cap=int(runtime_policy.max_memory_mb) * (1 << 20),
        seed=int(runtime_policy.run_seed),
        timeout=float(runtime_policy.wall_seconds_per_decision),
        imports=json.dumps(list(WORKER_PROBE_IMPORTS)),
        threads=json.dumps(list(runtime.THREAD_ENV)),
        proc=json.dumps(_probe_path(proc_root)),
    )


# --- variant launches ----------------------------------------------------------------------------


def invalid_effort_probe(cli: Path, out: Path, policy: Policy = POLICY) -> dict:
    """Reject the actual CLI's observed bogus effort before any inference request.

    Codex 0.163's effort type is an extensible non-empty string. An argv-only
    process with EOF cannot establish rejection; the production RPC startup
    gate must inspect a real config/read response. This child has no account
    credentials and never receives a thread or turn request.
    """
    from crypto_trade.tournament.v8 import codex_rpc

    bogus = "not-an-effort"
    expected = codex_rpc.configuration(policy)
    config = {**expected, "model_reasoning_effort": bogus}
    sent, observed, failures, events = [], None, [], []
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="invalid-effort-", dir=out) as scratch:
        root = Path(scratch)
        with (out / "invalid-effort.stderr").open("wb") as stderr:
            process = subprocess.Popen(
                [str(cli), "app-server", "--strict-config", *runtime._config_arguments(config)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                cwd=root,
                env={"HOME": str(root), "CODEX_HOME": str(root), "PATH": "/usr/bin:/bin"},
            )
            incoming = queue.Queue(maxsize=32)

            def read():
                for raw in iter(lambda: process.stdout.readline((1 << 20) + 1), b""):
                    try:
                        incoming.put(raw, timeout=1)
                    except queue.Full:
                        return

            reader = threading.Thread(target=read, daemon=True)
            reader.start()

            def send(message):
                sent.append(message)
                process.stdin.write(codex_rpc.encode(message))
                process.stdin.flush()

            request = runtime.SessionRequest(
                team="canary-01",
                segment_id="invalid-effort",
                prompt="No inference.",
                session_id=runtime.new_session_id(),
                resume=False,
                role="researcher",
                effort="max",
            )
            session = codex_rpc.RpcSession(
                request,
                policy,
                send=send,
                close=lambda: None,
                instructions="No inference.",
                tools=tuple(streams.ROLE_TOOLS["researcher"]),
            )
            try:
                session.start()
                deadline = time.monotonic() + 15
                with (out / "invalid-effort.rpc.jsonl").open("wb") as log:
                    while time.monotonic() < deadline:
                        raw = incoming.get(timeout=max(0.01, deadline - time.monotonic()))
                        if len(raw) > 1 << 20:
                            raise ProbeFailed("invalid-effort response exceeded its bound")
                        log.write(raw)
                        message = json.loads(raw)
                        is_config = (
                            "id" in message and session._pending.get(message["id"]) == "config/read"
                        )
                        if is_config:
                            actual = message.get("result", {}).get("config", {})
                            observed = actual.get("model_reasoning_effort")
                            failures = codex_rpc.configuration_problems(actual, expected)
                        events.extend(session.feed(message))
                        if is_config or session.finished:
                            break
            except queue.Empty:
                raise ProbeFailed("invalid-effort config/read timed out") from None
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                reader.join(timeout=2)
    methods = [m["method"] for m in sent]
    rejected = (
        observed == bogus
        and failures == ["model_reasoning_effort: expected 'max'"]
        and session.finished
        and not session.ready
        and methods == ["initialize", "initialized", "config/read"]
        and any(e.get("is_error") is True for e in events)
    )
    return {
        "requested_effort": bogus,
        "observed_effort": observed,
        "configuration_problems": failures,
        "outbound_methods": methods,
        "cli_exit_code": process.returncode,
        "rejected_before_inference": rejected,
        "rpc_log": str((out / "invalid-effort.rpc.jsonl").resolve()),
        "rpc_sha256": hashlib.sha256((out / "invalid-effort.rpc.jsonl").read_bytes()).hexdigest(),
    }


def runtime_sha256() -> str:
    """Content identity of the runtime and qualification code, including the lock and policy."""
    import hashlib

    paths = [
        Path(__file__).parent / (name + ".py")
        for name in (
            "runtime",
            "jail",
            "streams",
            "codex_rpc",
            "model_relay",
            "model_transport",
            "jail_wrapper",
            "trial_client",
            "trial_service",
            "host_server",
            "probes",
            "policy",
            "responses_review",
        )
    ]
    paths.extend([jail.REPO_ROOT / "scripts/top40v8_spikes.py", jail.REPO_ROOT / "uv.lock"])
    values = {
        str(p.relative_to(jail.REPO_ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in paths
    }
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
