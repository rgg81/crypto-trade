"""Gap G4: ``top40v8_round.py status`` is read-only.

``status`` must never take the round runner's exclusive lock -- an exclusive probe held for an
instant refuses a runner starting in that instant, and the systemd unit never restarts a refusal
(exit 3) -- and must never create or lock a budget clock's lock file. It reads the runner lock's
state from ``/proc/locks`` and the clocks from private copies (``round.runner_held``,
``round.round_status_readonly``: the one helper ``top40v8_status.py`` shares).

Every status here is the real CLI in a subprocess, under a ``sitecustomize`` that records every
``open`` and ``flock`` it makes (an audit hook) -- and, for the race, holds any exclusive lock it
takes on a runner lock for a few seconds, so a status that probed the lock would be caught at its
worst instant while the test starts runners against it.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import clock as budget_clock
from crypto_trade.tournament.v8 import jail, journal, kit_build, probes, workspace
from crypto_trade.tournament.v8 import round as round_mod

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "top40v8_round.py"
STATUS_SCRIPT = REPO / "scripts" / "top40v8_status.py"
ROUND = "r1"
SALT = "5a" * 16
KIT_SHA = "a" * 64
MOUNT_ID = "b" * 64
TEAMS = ("canary-01", "canary-02")
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}

SITECUSTOMIZE = r'''
"""Test instrumentation: every open and flock this process makes, recorded; optionally an
exclusive flock on a runner lock held for a while (the worst instant for a starting runner)."""
import atexit, fcntl, json, os, sys, time

_LOG = os.environ.get("T8_AUDIT_LOG")
_HOLD = float(os.environ.get("T8_HOLD_RUNNER_LOCK") or 0)
_SLOW = os.environ.get("T8_SLOW_PATH")
_STARTED = os.environ.get("T8_STARTED")
_events = []
_busy = [False]
_slowed = [False]


def _fd_path(fd):
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return "?"


def _hook(event, args):
    if _busy[0]:
        return
    _busy[0] = True
    try:
        if event == "open":
            path = args[0]
            if isinstance(path, bytes):
                path = path.decode("utf-8", "replace")
            if isinstance(path, str):
                _events.append({"event": "open", "path": os.path.abspath(path),
                                "mode": str(args[1]), "flags": args[2]})
                if _SLOW and not _slowed[0] and os.path.abspath(path) == _SLOW:
                    _slowed[0] = True
                    time.sleep(0.5)
        elif event == "fcntl.flock":
            _events.append({"event": "flock", "path": _fd_path(args[0]), "op": int(args[1])})
    finally:
        _busy[0] = False


_real_flock = fcntl.flock


def _flock(fd, operation):
    _real_flock(fd, operation)
    if _HOLD and operation & fcntl.LOCK_EX and _fd_path(fd).endswith(".runner.lock"):
        time.sleep(_HOLD)


def _dump():
    _busy[0] = True
    if _LOG:
        with open(_LOG, "w") as handle:
            json.dump(_events, handle)


if _LOG:
    sys.addaudithook(_hook)
    atexit.register(_dump)
fcntl.flock = _flock
if _STARTED:
    _busy[0] = True
    with open(_STARTED, "w") as handle:
        handle.write("started\n")
    _busy[0] = False
'''


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home" / "someone"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(jail.SECRETS_ENV, raising=False)
    monkeypatch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
    monkeypatch.setattr(jail, "SECRETS", home / ".top40v8-secrets")
    monkeypatch.setattr(round_mod, "STAGE_MAP", tmp_path / "absent" / "stage-map.json")
    monkeypatch.setattr(round_mod, "REHEARSAL_STAGE_MAP", tmp_path / "absent" / "rehearsal.json")
    monkeypatch.setattr(round_mod, "REHEARSAL_JOURNAL", tmp_path / "absent" / "rehearsal.jsonl")
    monkeypatch.setattr(probes, "JOURNAL", tmp_path / "absent" / "journal.jsonl")
    return home


class World:
    """An opened rehearsal-style round of two canaries (the real ``open`` CLI), one team's budget
    clock written the way the runner writes it (its own lock beside it, then removed, so any lock
    found later was made by the status)."""

    def __init__(self, tmp_path: Path, home: Path):
        self.home = home
        organizer = tmp_path / "organizer"
        organizer.mkdir(mode=0o700)
        self.stage_map = organizer / "stage-map.json"
        self.root = organizer / "rounds" / ROUND
        self.witness = organizer / "witness"
        self.salts = organizer / "salts"
        self.journal = tmp_path / "rehearsal" / "journal.jsonl"
        journal.initialize(self.journal)
        journal.append(self.journal, "rehearsal_started", {"note": "test"})
        self._stages()
        opened = self.cli("open", "--kind", "research", "--salt-hex", SALT)
        assert opened.returncode == 0, opened.stderr
        self.clock = round_mod.clock_path(self.root, TEAMS[0])
        budget_clock.BudgetClock(self.clock, team=TEAMS[0], round_id=ROUND, budget_seconds=3600.0)
        self.clock.with_name(self.clock.name + ".lock").unlink()
        self.lock = round_mod.runner_lock_path(self.journal)
        with round_mod._runner_lock(self.journal, "a runner that ran once"):
            pass  # its lock file stays, as a runner leaves it

    def _stages(self) -> None:
        stage_root = Path(jail.STAGE_ROOT)
        stage_root.mkdir(mode=0o700, parents=True)
        mapping = {}
        for team in TEAMS:
            token = secrets.token_hex(16)
            root = stage_root / token
            for sub in ("home", "cfg", "kit", "clock", f"data/is-{MOUNT_ID}"):
                (root / sub).mkdir(parents=True)
            for name in workspace.LANE_DIRS:
                (root / "lane" / name).mkdir(parents=True)
            (root / "kit" / kit_build.MANIFEST).write_text(json.dumps({"kit_sha256": KIT_SHA}))
            manifest = {
                "schema": workspace.STAGE_SCHEMA,
                "token": token,
                "kit": {"kit_sha256": KIT_SHA},
                "mount": {"id": MOUNT_ID},
            }
            (root / workspace.STAGE_MANIFEST).write_text(json.dumps(manifest))
            mapping[token] = team
        self.stage_map.write_text(json.dumps(mapping))
        self.stage_map.chmod(0o600)

    def argv(self, command: str, *extra: str) -> list[str]:
        return [
            command,
            "--round",
            ROUND,
            "--journal",
            str(self.journal),
            "--stage-map",
            str(self.stage_map),
            "--root",
            str(self.root),
            "--witness-out",
            str(self.witness),
            "--salt-dir",
            str(self.salts),
            *extra,
        ]

    def env(self, **extra: str) -> dict[str, str]:
        return {
            **os.environ,
            **THREADS,
            "HOME": str(self.home),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(REPO / "src"),
            **extra,
        }

    def cli(self, command: str, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, str(SCRIPT), *self.argv(command, *extra)],
            capture_output=True,
            text=True,
            timeout=300,
            env=self.env(),
            cwd=REPO,
            check=False,
        )


@pytest.fixture
def world(tmp_path, fake_home) -> World:
    return World(tmp_path, fake_home)


def instrumented(world: World, tmp_path: Path, **options: str) -> tuple[list[str], dict]:
    """The status command and its environment, under the recording ``sitecustomize``."""

    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "sitecustomize.py").write_text(SITECUSTOMIZE)
    env = world.env(**options)
    env["PYTHONPATH"] = f"{site}{os.pathsep}{REPO / 'src'}"
    return [sys.executable, str(SCRIPT), *world.argv("status")], env


def test_status_never_opens_the_runner_lock_nor_creates_or_locks_a_clock(world, tmp_path):
    log = tmp_path / "audit.json"
    argv, env = instrumented(world, tmp_path, T8_AUDIT_LOG=str(log))
    clocks = world.clock.parent
    before = sorted(path.name for path in clocks.iterdir())
    done = subprocess.run(  # noqa: S603 - fixed argv
        argv, capture_output=True, text=True, timeout=300, env=env, cwd=REPO, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "open; no runner" in done.stdout
    # the clock was read (from a copy): the team shows its budget, not a blank
    row = next(line for line in done.stdout.splitlines() if line.strip().startswith(TEAMS[0]))
    assert "3600" in row
    assert sorted(path.name for path in clocks.iterdir()) == before  # no clock lock created
    events = json.loads(log.read_text())
    assert any(e["event"] == "open" for e in events), "the audit hook recorded nothing"
    lock = os.path.realpath(world.lock)
    opened = [e for e in events if e["event"] == "open"]
    assert not [e for e in opened if os.path.realpath(e["path"]) == lock]
    writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    touched = [
        e
        for e in opened
        if Path(e["path"]).is_relative_to(clocks)
        and (
            (isinstance(e["flags"], int) and e["flags"] & writes)
            or any(c in e["mode"] for c in "wax+")
        )
    ]
    assert not touched, touched
    # the runner's clocks are read without following a link swapped in after the listing (the
    # lstat check alone leaves that window open: fix round 1, M3)
    reads = [e for e in opened if Path(e["path"]).is_relative_to(clocks)]
    assert reads, "the clocks were never read"
    assert all(isinstance(e["flags"], int) and e["flags"] & os.O_NOFOLLOW for e in reads), reads
    flocks = [e for e in events if e["event"] == "flock"]
    # an exclusive lock only on the private copy's own clock lock, in its temporary directory
    exclusive = [
        e
        for e in flocks
        if e["op"] & 2  # fcntl.LOCK_EX
        and not Path(e["path"]).parent.parent.parent.name.startswith("top40v8-status-")
    ]
    assert not exclusive, exclusive
    # in the world's tree: the journal's shared read lock (and its release), nothing else
    ours = [e for e in flocks if "top40v8-status-" not in e["path"]]
    assert ours and {os.path.realpath(e["path"]) for e in ours} == {os.path.realpath(world.journal)}
    assert {e["op"] for e in ours} <= {1, 8}  # fcntl.LOCK_SH, fcntl.LOCK_UN


def test_a_runner_starting_while_status_runs_is_never_refused_by_it(world, tmp_path):
    """The race the gap is about, at its worst instant: any exclusive lock the status takes on a
    runner lock is held for 3 s, and the status lingers on the journal; meanwhile runners start
    over and over, exactly as ``RoundRunner.run`` starts (``round._runner_lock``). None may be
    refused because of the status."""

    started = tmp_path / "started"
    argv, env = instrumented(
        world,
        tmp_path,
        T8_HOLD_RUNNER_LOCK="3",
        T8_STARTED=str(started),
        T8_SLOW_PATH=os.path.abspath(world.journal),
    )
    process = subprocess.Popen(  # noqa: S603 - fixed argv
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=REPO
    )
    try:
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists(), "the status never started"
        attempts, refused = 0, []
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with round_mod._runner_lock(world.journal, "run"):
                    pass
            except round_mod.RoundRefused as error:
                refused.append(str(error))
            attempts += 1
            time.sleep(0.002)
        out, err = process.communicate(timeout=120)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, err
    assert attempts > 0, "no runner started while the status ran"
    assert refused == [], f"{len(refused)} of {attempts} runner starts refused: {refused[:1]}"
    assert f"round {ROUND} (" in out


def test_status_sees_a_runner_holding_the_lock(world):
    with round_mod._runner_lock(world.journal, "a runner"):
        done = world.cli("status")
    assert done.returncode == 0, done.stderr
    assert "open; a runner is running" in done.stdout


def test_status_says_the_lock_state_is_unknown_without_proc_locks(world):
    code = (
        "import importlib.util, sys; from pathlib import Path\n"
        "from crypto_trade.tournament.v8 import round as rounds\n"
        "rounds.PROC_LOCKS = Path('/nonexistent/proc/locks')\n"
        f"spec = importlib.util.spec_from_file_location('round_cli', {str(SCRIPT)!r})\n"
        "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
        "sys.exit(module.main(sys.argv[1:]))\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code, *world.argv("status")],
        capture_output=True,
        text=True,
        timeout=300,
        env=world.env(),
        cwd=REPO,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "the runner lock's state is unknown (/proc/locks cannot be read)" in done.stdout


def test_status_reports_unreadable_clocks_and_still_lists_the_teams(world):
    world.clock.write_text("{not a clock")
    done = world.cli("status")
    assert done.returncode == 0, done.stderr
    assert "the clocks cannot be read" in done.stdout
    assert all(team in done.stdout for team in TEAMS)
    assert world.clock.read_text() == "{not a clock"  # the runner's file, untouched


def test_flock_held_reads_holders_never_waiters(tmp_path):
    target = tmp_path / "x.lock"
    target.touch()
    info = os.stat(target)
    device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    holder = tmp_path / "holder"
    holder.write_text(f"1: FLOCK  ADVISORY  WRITE 4242 {device} 0 EOF\n")
    waiter = tmp_path / "waiter"
    waiter.write_text(f"1: -> FLOCK  ADVISORY  WRITE 4243 {device} 0 EOF\n")
    other = tmp_path / "other"
    other.write_text(f"1: POSIX  ADVISORY  WRITE 4244 {device} 0 EOF\n")
    assert round_mod.flock_held(target, holder) is True
    assert round_mod.flock_held(target, waiter) is False
    assert round_mod.flock_held(target, other) is False
    assert round_mod.flock_held(target, tmp_path / "unreadable") is None
    assert round_mod.flock_held(tmp_path / "missing.lock", holder) is False
    # and live: this process's own exclusive lock is seen in the real /proc/locks
    with round_mod._runner_lock(tmp_path / "j.jsonl", "a runner"):
        assert round_mod.runner_held(tmp_path / "j.jsonl") is True
    assert round_mod.runner_held(tmp_path / "j.jsonl") is False


def test_both_status_commands_share_one_helper():
    """``top40v8_status.py`` reads the lock and the clocks through the same helpers."""

    text = STATUS_SCRIPT.read_text(encoding="utf-8")
    assert "rounds.flock_held(" in text and "rounds.round_status_readonly(" in text
    assert "copy_clocks = rounds.copy_clocks" in text
    cli = SCRIPT.read_text(encoding="utf-8")
    assert "rounds.runner_held(" in cli and "rounds.round_status_readonly(" in cli
    assert "runner_active" not in cli


def test_copy_clocks_copies_regular_clocks_only(tmp_path):
    source, target = tmp_path / "clocks", tmp_path / "copy"
    source.mkdir()
    (source / "canary-01.json").write_text('{"a": 1}')
    (source / "canary-01.json.lock").write_text("")
    (source / "notes.txt").write_text("x")
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text('{"secret": 1}')
    (source / "canary-02.json").symlink_to(elsewhere)
    (source / "sub.json").mkdir()
    round_mod.copy_clocks(source, target)
    assert sorted(p.name for p in target.iterdir()) == ["canary-01.json"]
    assert (target / "canary-01.json").read_text() == '{"a": 1}'
    round_mod.copy_clocks(tmp_path / "absent", tmp_path / "copy2")
    assert list((tmp_path / "copy2").iterdir()) == []


def test_the_status_script_reads_its_own_proc_locks_through_the_shared_helper(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("status_g4_under_test", STATUS_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["status_g4_under_test"] = module
    spec.loader.exec_module(module)
    target = tmp_path / "x.lock"
    target.touch()
    module.PROC_LOCKS = tmp_path / "no-proc-locks"
    assert module.flock_held(target) is None
    assert module.copy_clocks is round_mod.copy_clocks
