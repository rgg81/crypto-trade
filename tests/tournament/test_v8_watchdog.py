"""Task 36: the watchdog, the re-arm check, the monitor runner, the cron template and the skill.

Every watchdog state is reached by running the real ``scripts/top40v8_paper_watchdog.sh`` with
``bash`` against a real tree: the desks' ``desk.json``, the journal's ``launch`` record (written by
``journal.append``), the detector's status file (``delist_watch.detector_health(...).status()``
through ``notices_log.write_status``) and the desks' status files. Only the engine and the live
append are fakes (``tests/fixtures/top40v8/watchdog/``), named through the script's own seams
(``TOP40V8_ENGINE``, ``TOP40V8_APPEND``); the healthcheck the watchdog reads is the real one, run
by the test's interpreter (``TOP40V8_PYTHON``). ``TOP40V8_NOW_S`` fixes the clock in the window.

The execution boundary (USER) is tested, not assumed:
- the real ``crontab -l`` is byte-identical after this module (an autouse fixture);
- every crontab the re-arm check touches is a fake (``TOP40V8_CRONTAB``), and ``PATH`` holds no
  real ``claude`` or ``uv``: the tests' ``PATH`` is the fake home's ``.local/bin`` plus
  ``/usr/bin:/bin``;
- the monitor runner runs a fake ``claude`` and never reads the secrets file;
- the crontab template carries no V5/V6/CUP-50/metals/tradfi/portfolio line.

Every script runs in a session of its own, and every process left in that session is killed after
it (a hang test's sleeper never outlives its test).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pandas as pd
import pytest

from crypto_trade.tournament.v8 import journal, paper_monitor, probes
from crypto_trade.tournament.v8.desk import delist_watch
from crypto_trade.tournament.v8.desk import notices_log as log_file
from crypto_trade.tournament.v8.policy import POLICY

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
WATCHDOG = SCRIPTS / "top40v8_paper_watchdog.sh"
REARM = SCRIPTS / "top40v8_rearm_check.sh"
RUNNER = SCRIPTS / "top40v8_run_monitor_skill.sh"
HEALTHCHECK = SCRIPTS / "top40v8_paper_healthcheck.py"
ENGINE_SCRIPT = SCRIPTS / "top40v8_paper_engine.py"
APPEND_SCRIPT = SCRIPTS / "top40v8_live_append.py"
TEMPLATE = REPO / "tournament" / "top40-v8" / "cron" / "top40v8.crontab"
SKILL = REPO / "tournament/top40-v8/MONITOR.md"
FAKES = REPO / "tests" / "fixtures" / "top40v8" / "watchdog"
CHECKOUT_NAME = "quant-portfolio-blind-top40-v8"
MARK_TEXT = "Top-40 V8 desks (managed)"
CLI_VERSION = POLICY.agents.cli_version


def marks(checkout: Path | str) -> tuple[str, str]:
    """The BEGIN and END lines of the block owned by ``checkout`` (R-CRON-MARK-CHECKOUT)."""

    return (f"# BEGIN {MARK_TEXT} checkout={checkout}", f"# END {MARK_TEXT} checkout={checkout}")


def template_checkout() -> str:
    """The checkout the template's marks name: everything after ``checkout=`` on its first line."""

    return TEMPLATE.read_text(encoding="utf-8").splitlines()[0].split("checkout=", 1)[1]


# Inside the run window (T+12), before the proof hour: the main cron entry's moment.
NOW = pd.Timestamp("2026-10-06T03:12:00Z")
# At the proof hour: the first run of the day at or after 12:00 UTC runs the daily proof.
PROOF_NOW = pd.Timestamp("2026-10-06T12:12:00Z")
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)

FAKE_CRONTAB = """#!/usr/bin/env bash
# A fake crontab: -l prints $FAKE_CRONTAB_FILE (no file: "no crontab", exit 1); FILE installs it.
set -euo pipefail
printf '%s\\n' "$*" >> "$FAKE_CRONTAB_CALLS"
if [ "${1:-}" = "-l" ]; then
    if [ ! -f "$FAKE_CRONTAB_FILE" ]; then
        echo "no crontab for $USER" >&2
        exit 1
    fi
    cat "$FAKE_CRONTAB_FILE"
    exit 0
fi
if [ -n "${FAKE_CRONTAB_REFUSE:-}" ]; then
    echo "crontab: refused" >&2
    exit 1
fi
# Once: install the table with its first line lost (a write that went wrong), then behave.
if [ -n "${FAKE_CRONTAB_MANGLE_ONCE:-}" ] && [ ! -e "$FAKE_CRONTAB_MANGLE_ONCE" ]; then
    : >"$FAKE_CRONTAB_MANGLE_ONCE"
    tail -n +2 "$1" >"$FAKE_CRONTAB_FILE"
    exit 0
fi
# Once: install the table with every CR dropped (line endings rewritten), then behave.
if [ -n "${FAKE_CRONTAB_STRIP_CR_ONCE:-}" ] && [ ! -e "$FAKE_CRONTAB_STRIP_CR_ONCE" ]; then
    : >"$FAKE_CRONTAB_STRIP_CR_ONCE"
    tr -d '\\r' <"$1" >"$FAKE_CRONTAB_FILE"
    exit 0
fi
cp "$1" "$FAKE_CRONTAB_FILE"
"""

FAKE_PGREP = """#!/usr/bin/env bash
exit "${FAKE_PGREP_EXIT:-0}"
"""

# The pinned CLI's stand-in, staged as ``~/.top40v8-stage/bin/codex-<version>``: it records which
# binary ran ("exe"), its argv and the names in its environment.
FAKE_CLAUDE = """#!/usr/bin/env bash
python3 - "$0" "$@" <<'PY'
import json, os, sys
call = {"exe": sys.argv[1], "argv": sys.argv[2:], "env": sorted(os.environ)}
with open(os.environ["CLAUDE_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(call) + "\\n")
PY
echo "report body"
sleep "${STUB_CLAUDE_SLEEP:-0}"
exit "${STUB_CLAUDE_EXIT:-0}"
"""

# The ``claude`` on PATH (ruling R-MONITOR-PINNED-CLI): the runner must never run it.
DECOY_CLAUDE = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$DECOY_CALLS"
echo "the decoy claude on PATH ran"
exit 99
"""

FAKE_TIMEOUT = """#!/usr/bin/env bash
# Records how the watchdog bounds each job, then runs it unbounded: timeout -k GRACE BUDGET CMD...
printf '%s\\n' "$*" >> "$FAKE_TIMEOUT_CALLS"
shift 3
exec "$@"
"""


# --------------------------------------------------------------------------------------------------
# the execution boundary


def _real_crontab() -> tuple[int, bytes]:
    binary = shutil.which("crontab", path="/usr/bin:/bin")
    if binary is None:
        return -1, b""
    done = subprocess.run([binary, "-l"], capture_output=True, check=False)  # noqa: S603
    return done.returncode, done.stdout


@pytest.fixture(scope="module", autouse=True)
def crontab_untouched() -> Iterator[None]:
    """The real crontab is byte-identical before and after every test of this module."""

    before = _real_crontab()
    yield
    assert _real_crontab() == before, "the real crontab changed while the tests ran"


# --------------------------------------------------------------------------------------------------
# running a script: its own session, and nothing of it left behind


def _session(sid: int) -> list[int]:
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            stat = Path(f"/proc/{name}/stat").read_text()
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 2 :].split()
        if len(fields) > 3 and int(fields[3]) == sid:
            found.append(int(name))
    return found


def run_script(
    args: list[str], env: dict[str, str], *, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    """Run ``args`` in a session of its own; afterwards SIGKILL whatever is left in that session.

    The leader is waited for WITHOUT being reaped (``WNOWAIT``), the session swept while its
    zombie still holds the pid -- so the session id cannot have been reused by an unrelated
    session elsewhere on the host -- and only then reaped (Task 36 polish, N2). The output is
    read by two threads meanwhile, so a full pipe never blocks the script."""

    process = subprocess.Popen(  # noqa: S603
        args,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    read: dict[str, list[str]] = {"out": [], "err": []}
    readers = [
        threading.Thread(target=lambda k=key, s=stream: read[k].append(s.read()), daemon=True)
        for key, stream in (("out", process.stdout), ("err", process.stderr))
    ]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + timeout
    exited = False
    try:
        while not exited and time.monotonic() < deadline:
            exited = (
                os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
            )
            if not exited:
                time.sleep(0.02)
    finally:
        for pid in _session(process.pid):  # the leader is not reaped yet: its sid is still its own
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        process.wait()  # reap it, only now
        for reader in readers:
            reader.join(timeout=30)
    if not exited:
        raise subprocess.TimeoutExpired(args, timeout, "".join(read["out"]), "".join(read["err"]))
    return subprocess.CompletedProcess(
        args, process.returncode, "".join(read["out"]), "".join(read["err"])
    )


# --------------------------------------------------------------------------------------------------
# the bench: a tree the scripts can run against


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@dataclass(frozen=True)
class Bench:
    root: Path
    home: Path
    env: dict[str, str]

    @property
    def paper(self) -> Path:
        return self.root / "paper-top40v8"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def state(self) -> dict:
        return json.loads((self.logs / "v8_watchdog_state.json").read_text(encoding="utf-8"))

    @property
    def rearm_state(self) -> dict:
        return json.loads((self.logs / "v8_rearm_state.json").read_text(encoding="utf-8"))

    # -- this checkout's crontab block and pinned CLI ------------------------------------------

    @property
    def checkout(self) -> str:
        """The bench's checkout, as its template's marks name it."""

        return str(self.root.resolve())

    @property
    def template(self) -> str:
        """The bench's template: the checkout's, every path of it moved to the bench."""

        return (self.root / "tournament" / "top40-v8" / "cron" / "top40v8.crontab").read_text()

    @property
    def begin(self) -> str:
        return marks(self.checkout)[0]

    @property
    def end(self) -> str:
        return marks(self.checkout)[1]

    @property
    def pinned(self) -> Path:
        return pinned_cli_path(self.home)

    @property
    def toolchain(self) -> Path:
        return self.root / paper_monitor.TOOLCHAIN

    @property
    def calls(self) -> list[dict]:
        path = Path(self.env["FAKE_CALLS"])
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def jobs(self) -> list[tuple[str, str]]:
        """``(job, desk)`` of every engine call (``held`` names every desk: ``""``), and
        ``("append", "")``, in call order."""

        return [
            (call["job"], "" if call["job"] == "held" else call["desk"])
            if call["script"] == "engine"
            else ("append", "")
            for call in self.calls
        ]

    # -- the field ---------------------------------------------------------------------------

    def deploy(self, *names: str, base: str = "gen0123") -> None:
        for name in names:
            desk = self.paper / name
            desk.mkdir(parents=True, exist_ok=True)
            (desk / "desk.json").write_text(json.dumps({"binding": {"base": base}}))

    def launch(self) -> None:
        path = self.root / paper_monitor.JOURNAL
        if not path.exists():
            journal.initialize(path)
        journal.append(path, "launch", {"desks": sorted(p.name for p in self.paper.iterdir())})

    def detector(
        self,
        *,
        completed: pd.Timedelta = MINUTE,
        outage: pd.Timedelta | None = None,
        now: pd.Timestamp = NOW,
    ) -> None:
        """The detector's status file, written by the detector's own code: its newest complete
        cycle ended ``completed`` before ``now``; a CMS outage running for ``outage``."""

        done = now - completed
        cycle = {
            "started_at": (done - MINUTE).isoformat(),
            "cms_outage_since": None if outage is None else (now - outage).isoformat(),
        }
        health = delist_watch.detector_health(cycle, {"completed_at": done.isoformat()}, done)
        log = self.root / paper_monitor.NOTICES_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_status(log, {**health.status(), "entries": 1, "head": "0" * 64})

    def ready(self, *names: str) -> None:
        """Deployed, launched, a healthy detector, and both jobs' last runs DONE just now."""

        self.deploy(*(names or ("desk-1",)))
        self.launch()
        self.detector()
        for job in paper_monitor.JOBS:
            self.job_state(job)

    def job_state(
        self,
        job: str,
        *,
        state: str = "DONE",
        age: pd.Timedelta = pd.Timedelta(0),
        now: pd.Timestamp = NOW,
        detail: str = "every desk's job completed",
    ) -> Path:
        """A job's state file as ``top40v8_paper_job.sh`` writes it, written ``age`` before
        ``now`` (its mtime)."""

        path = self.root / paper_monitor.job_state(job)
        path.write_text(json.dumps({"job": job, "state": state, "exit": 0, "detail": detail}))
        when = (now - age).timestamp()
        os.utime(path, (when, when))
        return path

    def running_record(
        self, name: str, *, pid: int, started: pd.Timestamp, bound: pd.Timedelta
    ) -> None:
        """The record a runner writes while it holds its lock (``logs/v8_<name>_running.json``)."""

        body = {
            "pid": pid,
            "started_at": int(started.timestamp()),
            "bound_seconds": int(bound.total_seconds()),
            "job": name,
        }
        (self.logs / f"v8_{name}_running.json").write_text(json.dumps(body))

    def desk_status(self, name: str, **fields: object) -> None:
        (self.paper / name / "status.json").write_text(json.dumps(fields))

    def monitor_heartbeat(self, *, age_hours: float) -> None:
        path = self.logs / "v8_monitor_state.json"
        path.write_text(json.dumps({"at": "whenever", "state": "RAN"}), encoding="utf-8")
        when = time.time() - age_hours * 3600
        os.utime(path, (when, when))

    # -- running -----------------------------------------------------------------------------

    def run(
        self, script: Path = WATCHDOG, *args: str, now: pd.Timestamp = NOW, **overrides: object
    ) -> subprocess.CompletedProcess[str]:
        env = {**self.env, "TOP40V8_NOW_S": str(int(now.timestamp()))}
        for key, value in overrides.items():
            env[key] = value if isinstance(value, str) else json.dumps(value)
        return run_script(["bash", str(script), *args], env)


def pinned_cli_path(home: Path) -> Path:
    """Where Task 25 stages the V8-owned CLI under ``home``."""

    return home / ".top40v8-stage" / "bin" / f"codex-{CLI_VERSION}"


def stage_pinned_cli(home: Path, root: Path) -> Path:
    """A fake pinned CLI under ``home`` (0555, in a 0700 stage) and the toolchain record under
    ``root`` that pins its bytes, as Task 25's operational step writes them; and a decoy
    ``claude`` first on ``home``'s PATH that must never run."""

    cli = pinned_cli_path(home)
    cli.parent.mkdir(parents=True)
    cli.parent.parent.chmod(0o700)
    cli.parent.chmod(0o700)
    _write_executable(cli, FAKE_CLAUDE)
    cli.chmod(0o555)
    record = root / paper_monitor.TOOLCHAIN
    record.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(cli.read_bytes()).hexdigest()
    record.write_text(
        json.dumps({"cli": {"version": CLI_VERSION, "path": str(cli), "sha256": digest}})
    )
    binaries = home / ".local" / "bin"
    binaries.mkdir(parents=True, exist_ok=True)
    _write_executable(binaries / "codex", DECOY_CLAUDE)
    return cli


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    root = tmp_path / "root"
    (root / "logs").mkdir(parents=True)
    (root / "tournament" / "top40-v8" / "cron").mkdir(parents=True)
    # The checkout's template, moved to the bench: its marks and paths name the bench's checkout.
    (root / "tournament" / "top40-v8" / "cron" / "top40v8.crontab").write_text(
        TEMPLATE.read_text().replace(template_checkout(), str(root.resolve()))
    )
    home = tmp_path / "home"
    binaries = home / ".local" / "bin"
    binaries.mkdir(parents=True)
    _write_executable(binaries / "crontab", FAKE_CRONTAB)
    _write_executable(binaries / "pgrep", FAKE_PGREP)
    stage_pinned_cli(home, root)
    env = {
        "PATH": f"{binaries}:/usr/bin:/bin",
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "TOP40V8_ROOT": str(root),
        "TOP40V8_ENGINE": str(FAKES / "fake_engine.py"),
        "TOP40V8_APPEND": str(FAKES / "fake_append.py"),
        "TOP40V8_HEALTHCHECK": str(HEALTHCHECK),
        "TOP40V8_PYTHON": sys.executable,
        "TOP40V8_BOOT_ID": "boot-a",
        "TOP40V8_CRONTAB": str(binaries / "crontab"),
        "TOP40V8_PGREP": str(binaries / "pgrep"),
        "TOP40V8_SCRIPTS": str(SCRIPTS),
        "FAKE_CALLS": str(tmp_path / "calls.jsonl"),
        "FAKE_CRONTAB_FILE": str(tmp_path / "crontab.txt"),
        "FAKE_CRONTAB_CALLS": str(tmp_path / "crontab-calls.txt"),
        "CLAUDE_CALLS": str(tmp_path / "codex-calls.jsonl"),
        "DECOY_CALLS": str(tmp_path / "decoy-calls.txt"),
    }
    if os.environ.get("PYTHONPATH"):  # an isolated copy under mutation runs its own sources
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    assert shutil.which("codex", path=env["PATH"]) == str(binaries / "codex")  # the decoy
    assert shutil.which("crontab", path=env["PATH"]) == str(binaries / "crontab")
    assert shutil.which("uv", path=env["PATH"]) is None
    yield Bench(root=root, home=home, env=env)
    assert not Path(env["DECOY_CALLS"]).exists(), "the claude on PATH ran: never the pinned CLI"


@contextlib.contextmanager
def held_elsewhere(path: Path) -> Iterator[int]:
    """An exclusive flock on ``path`` held by another process (``flock -x PATH sleep``): its pid.
    The process and its session are killed on exit."""

    path.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(  # noqa: S603
        ["flock", "-x", str(path), "sleep", "120"], start_new_session=True
    )
    try:
        deadline = time.monotonic() + 10
        while not paper_monitor.lock_held(path):
            assert time.monotonic() < deadline, "the holder never took the lock"
            time.sleep(0.05)
        yield holder.pid
    finally:
        for pid in _session(holder.pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        holder.wait()


@contextlib.contextmanager
def holding(path: Path) -> Iterator[None]:
    """Hold an exclusive flock on ``path``, as a running watchdog or engine job does."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        handle.close()


class _Ticker(BaseHTTPRequestHandler):
    """``/fapi/v1/ticker/price`` of a proxy whose Binance runs ``skew`` seconds behind this host
    (negative: ahead), or that rejects the request."""

    def do_GET(self) -> None:  # noqa: N802 -- the http.server API
        server = self.server
        if server.refuse or not self.path.startswith("/fapi/v1/ticker/price"):  # type: ignore[attr-defined]
            body, status = b'{"code": -1121, "msg": "Invalid symbol."}', 400
        else:
            ms = int(time.time() * 1000 - server.skew * 1000)  # type: ignore[attr-defined]
            body = json.dumps([{"symbol": "BTCUSDT", "price": "60000.0", "time": ms}]).encode()
            status = 200
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


@contextlib.contextmanager
def proxy(*, skew: float = 0.0, refuse: bool = False) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Ticker)
    server.skew = skew  # type: ignore[attr-defined]
    server.refuse = refuse  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


# ==================================================================================================
# MISSING-SCRIPTS (6): checked first; never an idle field


@pytest.mark.parametrize("seam", ["TOP40V8_ENGINE", "TOP40V8_APPEND", "TOP40V8_HEALTHCHECK"])
def test_a_missing_script_is_never_reported_as_an_idle_field(bench: Bench, seam: str) -> None:
    bench.ready()

    result = bench.run(**{seam: str(bench.root / "scripts" / "absent.py")})

    assert result.returncode == 6, result.stdout + result.stderr
    assert "WATCHDOG MISSING-SCRIPTS engine=UNKNOWN" in result.stdout
    assert bench.state["state"] == "MISSING-SCRIPTS" and bench.state["engine"] == "UNKNOWN"
    assert "absent.py" in bench.state["detail"]
    assert bench.calls == []


def test_missing_scripts_is_checked_before_the_field(bench: Bench) -> None:
    """Nothing deployed and the engine gone: a watchdog that cannot see says so first."""

    result = bench.run(TOP40V8_ENGINE=str(bench.root / "gone.py"))

    assert result.returncode == 6
    assert bench.state["engine"] == "UNKNOWN"


@pytest.mark.parametrize("damage", ["two bases", "a broken journal", "a desk.json"])
def test_a_field_the_healthcheck_cannot_read_is_missing_scripts(bench: Bench, damage: str) -> None:
    bench.ready("desk-1", "desk-2")
    if damage == "two bases":
        bench.deploy("desk-2", base="another-generation")
    elif damage == "a broken journal":
        path = bench.root / paper_monitor.JOURNAL
        path.write_text(path.read_text().replace('"launch"', '"lunch"'))
    else:
        (bench.paper / "desk-2" / "desk.json").write_text("{not json")

    result = bench.run()

    assert result.returncode == 6, result.stdout + result.stderr
    assert bench.state["state"] == "MISSING-SCRIPTS"
    assert "cannot read the field" in bench.state["detail"]
    assert bench.calls == []


# ==================================================================================================
# NEVER-STARTED (2)


def test_never_started_when_nothing_is_deployed(bench: Bench) -> None:
    """The state this repository is in today, and it must not read as a healthy tick."""

    result = bench.run()

    assert result.returncode == 2, result.stdout + result.stderr
    assert "WATCHDOG NEVER-STARTED engine=NEVER-STARTED" in result.stdout
    assert "no deployed desk" in bench.state["detail"]
    assert bench.calls == []


def test_never_started_when_deployed_but_not_launched(bench: Bench) -> None:
    bench.deploy("desk-1", "ensemble-sleeves")
    bench.detector()

    result = bench.run()

    assert result.returncode == 2
    assert bench.state["state"] == "NEVER-STARTED"
    assert "deployed but not launched" in bench.state["detail"]
    assert bench.calls == [], "nothing may be fetched or ticked before the launch record"


def test_the_launch_record_is_what_starts_the_field(bench: Bench) -> None:
    bench.deploy("desk-1")
    bench.detector()
    before = bench.run().returncode
    bench.launch()

    after = bench.run()

    assert before == 2
    assert after.returncode == 0, after.stdout + after.stderr
    assert bench.state["state"] == "TICKED"


# ==================================================================================================
# RUNNING (0): two locks


@pytest.mark.parametrize("lock", ["watchdog.lock", "engine.lock"])
def test_running_when_a_lock_is_held(bench: Bench, lock: str) -> None:
    bench.ready()

    with holding(bench.paper / lock):
        result = bench.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "WATCHDOG RUNNING engine=RUNNING" in result.stdout
    assert bench.state["state"] == "RUNNING"
    assert lock in bench.state["detail"]
    assert bench.calls == [], "a second run must not start on top of a running one"


def test_no_job_inherits_the_watchdogs_locks(bench: Bench) -> None:
    """The locks belong to the watchdog's shell alone: a child left behind can never hold them
    (V6 failure 11a)."""

    bench.ready("desk-1", "desk-2")

    bench.run()

    calls = [call for call in bench.calls if call["script"] == "engine"]
    assert {call["job"] for call in calls} == {"held", "tick"}
    for call in calls:
        held = [path for path in call["fds"] if path.endswith((".lock", ".lock (deleted)"))]
        assert held == [], (call["job"], held)


# ==================================================================================================
# the run window: T+8 .. T+55 of the UTC hour


@pytest.mark.parametrize("minute", [8, 12, 42, 54])
def test_inside_the_window_the_jobs_run(bench: Bench, minute: int) -> None:
    bench.ready()
    now = NOW.floor("h") + pd.Timedelta(minutes=minute, seconds=59)
    bench.detector(now=now)

    result = bench.run(now=now)

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "TICKED"
    assert bench.state["window_minute"] == minute
    assert ("tick", "desk-1") in bench.jobs()


@pytest.mark.parametrize("minute", [0, 7, 55, 59])
def test_outside_the_window_nothing_runs_and_the_last_outcome_stays(
    bench: Bench, minute: int
) -> None:
    bench.ready()
    bench.run(FAKE_APPEND={"exit": 1})  # the main run's outcome, which must stay visible
    assert bench.state["state"] == "APPEND-FAILED"
    calls = list(bench.calls)

    result = bench.run(now=NOW.floor("h") + pd.Timedelta(minutes=minute))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "WATCHDOG OUTSIDE-WINDOW" in result.stdout
    assert bench.calls == calls
    assert bench.state["state"] == "APPEND-FAILED"
    last = (bench.logs / "v8_watchdog.log").read_text().splitlines()[-1]
    assert last.startswith("WATCHDOG OUTSIDE-WINDOW")


def test_a_malformed_clock_seam_is_refused(bench: Bench) -> None:
    bench.ready()
    env = {**bench.env, "TOP40V8_NOW_S": "soon"}

    result = run_script(["bash", str(WATCHDOG)], env)

    assert result.returncode == 2
    assert bench.calls == []


# ==================================================================================================
# REBOOTED (10)


def test_the_first_run_records_its_boot_and_ticks(bench: Bench) -> None:
    bench.ready()

    result = bench.run(TOP40V8_BOOT_ID="boot-a")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (bench.logs / "v8_watchdog_boot_id").read_text().strip() == "boot-a"
    assert bench.state["boot_id"] == "boot-a"


def test_a_reboot_checks_the_clock_does_no_work_then_resumes(bench: Bench) -> None:
    bench.ready()
    bench.run(TOP40V8_BOOT_ID="boot-a")
    calls = list(bench.calls)

    with proxy(skew=0.0) as url:
        rebooted = bench.run(TOP40V8_BOOT_ID="boot-b", TOP40V8_PROXY_URL=url)

    assert rebooted.returncode == 10, rebooted.stdout + rebooted.stderr
    assert "WATCHDOG REBOOTED engine=STOPPED" in rebooted.stdout
    assert "was boot-a" in bench.state["detail"] and "OK" in bench.state["detail"]
    assert "the next run proceeds" in bench.state["detail"]
    assert "clock check failed" not in bench.state["detail"]
    assert bench.calls == calls, "a rebooted run fetches nothing and ticks nothing"
    assert (bench.logs / "v8_watchdog_boot_id").read_text().strip() == "boot-b"

    resumed = bench.run(TOP40V8_BOOT_ID="boot-b")

    assert resumed.returncode == 0
    assert bench.state["state"] == "TICKED"


@pytest.mark.parametrize(("skew", "refuse"), [(600.0, False), (-600.0, False), (0.0, True)])
def test_a_reboot_with_a_bad_clock_stays_rebooted(bench: Bench, skew: float, refuse: bool) -> None:
    bench.ready()
    bench.run(TOP40V8_BOOT_ID="boot-a")
    calls = list(bench.calls)

    with proxy(skew=skew, refuse=refuse) as url:
        first = bench.run(TOP40V8_BOOT_ID="boot-b", TOP40V8_PROXY_URL=url)
        again = bench.run(TOP40V8_BOOT_ID="boot-b", TOP40V8_PROXY_URL=url)

    assert first.returncode == again.returncode == 10, first.stdout + first.stderr
    assert "clock check failed" in bench.state["detail"]
    assert ("SKEW" if not refuse else "UNMEASURED") in bench.state["detail"]
    assert (bench.logs / "v8_watchdog_boot_id").read_text().strip() == "boot-a"
    assert bench.calls == calls, "no work until the clock checks"


# ==================================================================================================
# DETECTOR-STALE (8)


@pytest.mark.parametrize(
    "case", ["never ran", "no complete cycle for 31 min", "a CMS outage past 24 h", "refused"]
)
def test_a_stale_detector_stops_the_run(bench: Bench, case: str) -> None:
    bench.deploy("desk-1")
    bench.launch()
    if case == "no complete cycle for 31 min":
        bench.detector(completed=pd.Timedelta(minutes=31))
    elif case == "a CMS outage past 24 h":
        bench.detector(outage=pd.Timedelta(hours=24, minutes=1))
    elif case == "refused":
        log = bench.root / paper_monitor.NOTICES_LOG
        log.parent.mkdir(parents=True)
        log_file.write_status(log, {"state": "REFUSED", "reasons": ["a malformed entry"]})

    result = bench.run()

    assert result.returncode == 8, result.stdout + result.stderr
    assert "WATCHDOG DETECTOR-STALE engine=STOPPED" in result.stdout
    assert bench.state["state"] == "DETECTOR-STALE"
    expected = {
        "never ran": "the detector has never run",
        "no complete cycle for 31 min": "more than 30 minutes before",
        "a CMS outage past 24 h": "more than 24 hours",
        "refused": "the detector refused its notices log: a malformed entry",
    }[case]
    assert expected in bench.state["detail"], bench.state["detail"]
    assert bench.calls == [], "armed jobs refuse on a stale detector: none is run"


@pytest.mark.parametrize(
    ("completed", "outage"),
    [(pd.Timedelta(minutes=30), None), (MINUTE, pd.Timedelta(hours=24))],
)
def test_the_detector_boundaries_are_the_policys(
    bench: Bench, completed: pd.Timedelta, outage: pd.Timedelta | None
) -> None:
    """Exactly 30 minutes since the last complete cycle, or exactly 24 h of CMS outage: still OK."""

    assert POLICY.live.detector_stale_minutes == 30 and POLICY.live.cms_outage_hours == 24
    bench.deploy("desk-1")
    bench.launch()
    bench.detector(completed=completed, outage=outage)

    result = bench.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "TICKED"


# ==================================================================================================
# the order of the work: the watchdog only ticks (R-JOBS-OWN-CRON)


def test_a_ticked_run_appends_then_ticks_every_desk_and_never_decides_or_proves(
    bench: Bench,
) -> None:
    desks = ("desk-1", "desk-2", "desk-3", "ensemble-sleeves")
    bench.ready(*desks)

    result = bench.run(FAKE_HELD="BTCUSDT,XYZUSDT@20260301")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "WATCHDOG TICKED engine=STOPPED" in result.stdout
    assert bench.state["desks"] == 4
    assert bench.jobs() == [("held", ""), ("append", ""), *[("tick", desk) for desk in desks]]
    append = next(call["argv"] for call in bench.calls if call["script"] == "append")
    assert append == [
        "--forward",
        "data/top40v8/live/forward",
        "append",
        "--generation",
        "data/top40v8/gen/gen0123",
        "--notices-log",
        "data/top40v8/live/notices/notices.jsonl",
        "--armed",
        "--held",
        "BTCUSDT,XYZUSDT@20260301",
    ]
    ticks = [call["argv"] for call in bench.calls if call.get("job") == "tick"]
    assert all("--armed" in argv for argv in ticks)
    held = next(call["argv"] for call in bench.calls if call.get("job") == "held")
    assert held == ["held", *[a for desk in desks for a in ("--desk", f"paper-top40v8/{desk}")]]


@pytest.mark.parametrize("now", [NOW, PROOF_NOW, NOW + pd.Timedelta(days=6)])
def test_the_watchdog_never_runs_a_decision_or_a_proof(bench: Bench, now: pd.Timestamp) -> None:
    """At any hour, any day, a Monday included: the decision and the proof are their own jobs."""

    bench.ready("desk-1", "desk-2")
    bench.detector(now=now)
    for job in paper_monitor.JOBS:
        bench.job_state(job, now=now)

    result = bench.run(now=now)

    assert result.returncode == 0, result.stdout + result.stderr
    engine = [call for call in bench.calls if call["script"] == "engine"]
    assert {call["job"] for call in engine} == {"held", "tick"}
    assert not any(a in ("decide", "parity", "--decision") for c in engine for a in c["argv"])
    assert "decide" not in WATCHDOG.read_text().split("# --- 8.")[1].split("# --- 9.")[0]


def test_each_watchdog_job_is_bounded_by_the_policys_tick_budget(bench: Bench) -> None:
    """``timeout -k <grace> <budget>`` around the held list, the append and every tick, the budget
    read from POLICY.paper through the healthcheck: 40m, the kill 60s."""

    _write_executable(bench.home / ".local" / "bin" / "timeout", FAKE_TIMEOUT)
    calls = bench.root / "timeout-calls.txt"
    bench.ready("desk-1")

    result = bench.run(FAKE_TIMEOUT_CALLS=str(calls))

    assert result.returncode == 0, result.stdout + result.stderr
    paper = POLICY.paper
    grace = f"-k {paper.tick_kill_grace_seconds}s"
    by_job = {}
    for line in calls.read_text().splitlines():
        words = line.split()
        script = next(w for w in words if w.endswith(".py"))
        if script.endswith("fake_append.py"):
            by_job["append"] = " ".join(words[:3])
        elif script.endswith("fake_engine.py"):
            by_job[words[words.index(script) + 1]] = " ".join(words[:3])
    assert by_job == {
        "held": f"{grace} {paper.tick_timeout_minutes}m",
        "append": f"{grace} {paper.tick_timeout_minutes}m",
        "tick": f"{grace} {paper.tick_timeout_minutes}m",
    }


# ==================================================================================================
# UNIVERSE-DIVERGENCE (3) and APPEND-FAILED (4)


def test_a_universe_divergence_is_its_own_state_and_runs_no_job(bench: Bench) -> None:
    bench.ready("desk-1", "desk-2")

    result = bench.run(FAKE_APPEND={"exit": 3, "divergence": True})

    assert result.returncode == 3, result.stdout + result.stderr
    assert "WATCHDOG UNIVERSE-DIVERGENCE engine=STOPPED" in result.stdout
    assert bench.state["append_exit"] == 3
    assert bench.jobs() == [("held", ""), ("append", "")], "no decide, no tick, no proof"


def test_another_append_refusal_is_not_a_divergence_and_the_jobs_still_run(bench: Bench) -> None:
    """Negative control: the append's other refusals exit 3 too; only its divergence line makes
    UNIVERSE-DIVERGENCE."""

    bench.ready()

    result = bench.run(FAKE_APPEND={"exit": 3, "stdout": "REFUSED: the store does not verify"})

    assert result.returncode == 4, result.stdout + result.stderr
    assert bench.state["state"] == "APPEND-FAILED"
    assert "exited 3" in bench.state["detail"]
    assert ("tick", "desk-1") in bench.jobs()


@pytest.mark.parametrize("code", [1, 2])
def test_a_failed_append_still_runs_the_jobs(bench: Bench, code: int) -> None:
    bench.ready()

    result = bench.run(FAKE_APPEND={"exit": code, "stdout": "TRANSIENT: the proxy is down"})

    assert result.returncode == 4, result.stdout + result.stderr
    assert "WATCHDOG APPEND-FAILED engine=STOPPED" in result.stdout
    assert "the proxy is down" in bench.state["detail"]
    assert ("tick", "desk-1") in bench.jobs()


def test_an_append_ended_by_its_timeout_is_an_append_failure(bench: Bench) -> None:
    bench.ready()

    result = bench.run(FAKE_APPEND={"sleep": 30}, TOP40V8_JOB_BUDGET="2s", TOP40V8_KILL_GRACE="1s")

    assert result.returncode == 4, result.stdout + result.stderr
    assert "outer timeout (exit 124)" in bench.state["detail"]


def test_append_alerts_are_alerts_not_a_failure(bench: Bench) -> None:
    bench.ready()

    result = bench.run(FAKE_APPEND={"exit": 4, "stdout": "append: REVISION BTCUSDT|2026100601"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "TICKED"
    assert any(a.startswith("APPEND-ALERTS(") and "REVISION" in a for a in bench.state["alerts"])


# ==================================================================================================
# TICK-FAILED (5)


@pytest.mark.parametrize(
    "behaviour",
    [
        {"tick:desk-2": {"exit": 3, "stderr": "desk-2: PathParityError: m1 hourly"}},
        {"tick:desk-1": {"exit": 1}},
        {"tick": {"exit": 9}},
    ],
)
def test_a_refused_or_failed_job_is_tick_failed(bench: Bench, behaviour: dict) -> None:
    bench.ready("desk-1", "desk-2")

    result = bench.run(FAKE_ENGINE=behaviour)

    assert result.returncode == 5, result.stdout + result.stderr
    assert "WATCHDOG TICK-FAILED engine=STOPPED" in result.stdout
    assert ("tick", "desk-2") in bench.jobs(), "one desk's failure never stops the next"


def test_a_failed_held_list_stops_before_the_append(bench: Bench) -> None:
    bench.ready()

    result = bench.run(FAKE_ENGINE={"held": {"exit": 3}})

    assert result.returncode == 5, result.stdout + result.stderr
    assert bench.jobs() == [("held", "")]


def test_a_malformed_held_list_is_refused(bench: Bench) -> None:
    bench.ready()

    result = bench.run(FAKE_HELD="BTCUSDT;rm -rf /")

    assert result.returncode == 5
    assert bench.jobs() == [("held", "")]


def test_a_classification_that_cannot_read_is_tick_failed(bench: Bench) -> None:
    """A desk holds a symbol and there is no forward store to read its bars from: the run must not
    report healthy when it cannot see."""

    bench.ready()
    bench.desk_status("desk-1", held={"m1": ["BTCUSDT"]})

    result = bench.run()

    assert result.returncode == 5, result.stdout + result.stderr
    assert "classification could not read" in bench.state["detail"]


@pytest.mark.parametrize(("code", "alert"), [(2, "TICK-TRANSIENT("), (4, "TICK-REVIEW(")])
def test_a_transient_or_review_exit_is_an_alert(bench: Bench, code: int, alert: str) -> None:
    bench.ready()

    result = bench.run(FAKE_ENGINE={"tick": {"exit": code, "stdout": "DECISION-LATE"}})

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "TICKED"
    assert any(a.startswith(alert) for a in bench.state["alerts"]), bench.state["alerts"]


def test_a_failed_tick_outranks_a_failed_append(bench: Bench) -> None:
    bench.ready()

    result = bench.run(FAKE_APPEND={"exit": 1}, FAKE_ENGINE={"tick": {"exit": 3}})

    assert result.returncode == 5
    assert any(a.startswith("APPEND-FAILED(") for a in bench.state["alerts"])


# ==================================================================================================
# HUNG-ENGINE (7)

QUICK = {"TOP40V8_JOB_BUDGET": "2s", "TOP40V8_KILL_GRACE": "1s"}


@pytest.mark.parametrize(
    ("spec", "code"),
    [
        ({"sleep": 60}, 124),  # the outer timeout's TERM ended it
        ({"sleep": 60, "ignore_term": True}, 137),  # only the kill after the grace ended it
        ({"hung_mark": True, "exit": 2}, 2),  # the engine's own guard ended it
    ],
)
def test_a_hung_engine_job_is_hung_engine(bench: Bench, spec: dict, code: int) -> None:
    bench.ready("desk-1", "desk-2")
    started = time.monotonic()

    result = bench.run(FAKE_ENGINE={"tick:desk-1": spec}, **QUICK)

    assert time.monotonic() - started < 40, "the job was not ended by its deadline"
    assert result.returncode == 7, result.stdout + result.stderr
    assert "WATCHDOG HUNG-ENGINE engine=STOPPED" in result.stdout
    assert f"tick desk-1 exit {code}" in bench.state["jobs"]
    assert ("tick", "desk-2") in bench.jobs(), "each desk has its own deadline"


def test_a_hung_held_list_is_hung_engine(bench: Bench) -> None:
    bench.ready()

    result = bench.run(FAKE_ENGINE={"held": {"sleep": 60}}, **QUICK)

    assert result.returncode == 7, result.stdout + result.stderr
    assert bench.jobs() == [("held", "")]


def test_a_hang_outranks_a_refusal(bench: Bench) -> None:
    bench.ready("desk-1", "desk-2")

    result = bench.run(
        FAKE_ENGINE={"tick:desk-1": {"exit": 3}, "tick:desk-2": {"sleep": 60}}, **QUICK
    )

    assert result.returncode == 7, result.stdout + result.stderr
    assert "tick of desk-2" in bench.state["detail"]


# ==================================================================================================
# DELIST-PENDING (9)

EXIT = {
    "notice_id": "6f0d1e2c",
    "symbol": "XYZUSDT",
    "exit_time": "2026-10-06T01:05:00+00:00",
    "late": False,
    "due": True,
    "held_by": ["m1"],
}


def test_a_held_symbol_with_a_pending_exit_is_delist_pending(bench: Bench) -> None:
    bench.ready("desk-1", "desk-2")
    bench.desk_status("desk-2", held={}, exits=[EXIT])

    result = bench.run()

    assert result.returncode == 9, result.stdout + result.stderr
    assert "WATCHDOG DELIST-PENDING engine=STOPPED" in result.stdout
    assert "desk-2 XYZUSDT held by m1" in bench.state["detail"]
    assert "overdue" in bench.state["detail"]


def test_no_pending_exit_no_delist_pending(bench: Bench) -> None:
    bench.ready()
    bench.desk_status("desk-1", held={}, exits=[])

    assert bench.run().returncode == 0
    assert bench.state["state"] == "TICKED"


def test_a_failed_append_outranks_a_pending_exit(bench: Bench) -> None:
    bench.ready()
    bench.desk_status("desk-1", held={}, exits=[EXIT])

    result = bench.run(FAKE_APPEND={"exit": 1})

    assert result.returncode == 4


# ==================================================================================================
# HELD-SILENT: the alert for a held symbol with no traded bar for more than 24 h (a real store)


@pytest.fixture(scope="module")
def silent_store(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, str]]:
    """A real forward store (the fixture generation appended daily through ``fh.THROUGH``) in
    which ETHUSDT's last traded bar opened 30 h before the horizon (silent 29 h) and BTCUSDT's 25 h
    before it (silent exactly 24 h); every other symbol trades to the end."""

    from tests.fixtures.top40v8 import forward_hours as fh
    from tests.tournament.v8_fixtures import make_fixture_store

    from crypto_trade.tournament.v8.store import CausalStore

    root = tmp_path_factory.mktemp("silent-store")
    full = make_fixture_store(root)
    base = fh.base_generation(root, fh.CUT)
    never = fh.THROUGH + pd.Timedelta(days=60)  # no termination row: only the bars stop
    ended = [
        fh.ForwardTermination("ETHUSDT", fh.THROUGH - 30 * HOUR, never),
        fh.ForwardTermination("BTCUSDT", fh.THROUGH - 25 * HOUR, never),
    ]
    gap = 24 * POLICY.lifecycle.termination_gap_days - POLICY.paper.held_silence_alert_hours
    alts = [
        s for s in CausalStore.open(full).symbols if s not in {"BTCUSDT", "ETHUSDT", "AADAUSDT"}
    ]
    near, edge = alts[:2]
    ended += [
        fh.ForwardTermination(near, fh.THROUGH - (gap + 2) * HOUR, never),
        fh.ForwardTermination(edge, fh.THROUGH - (gap + 1) * HOUR, never),
    ]
    store = fh.build_forward_store(
        root / "forward", full=full, base=base, through=fh.THROUGH, terminations=ended
    )
    return store, {
        "silent": "ETHUSDT",
        "boundary": "BTCUSDT",
        "trading": "AADAUSDT",
        "approaching": near,
        "gap_boundary": edge,
    }


def test_a_held_symbol_silent_for_more_than_a_day_is_an_alert(
    bench: Bench, silent_store: tuple[Path, dict[str, str]]
) -> None:
    store, symbols = silent_store
    assert POLICY.paper.held_silence_alert_hours == 24
    bench.ready("desk-1", "ensemble-sleeves")
    forward = bench.root / paper_monitor.FORWARD
    forward.parent.mkdir(parents=True, exist_ok=True)
    forward.symlink_to(store)
    bench.desk_status("desk-1", held={"m1": [symbols["silent"], symbols["trading"]]})
    bench.desk_status("ensemble-sleeves", held={"m2": [symbols["boundary"], symbols["silent"]]})

    result = bench.run()

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.state["state"] == "TICKED"
    silent = [a for a in bench.state["alerts"] if a.startswith("HELD-SILENT(")]
    assert len(silent) == 1, bench.state["alerts"]
    assert silent[0].startswith(
        "HELD-SILENT(ETHUSDT (held by desk-1/m1, ensemble-sleeves/m2): no traded bar for 29 h"
    )
    assert "BTCUSDT" not in " ".join(bench.state["alerts"]), "exactly 24 h is not more than 24 h"


def test_a_held_symbol_approaching_termination_gets_a_distinct_warning(
    bench: Bench, silent_store: tuple[Path, dict[str, str]]
) -> None:
    store, symbols = silent_store
    bench.ready()
    forward = bench.root / paper_monitor.FORWARD
    forward.parent.mkdir(parents=True, exist_ok=True)
    forward.symlink_to(store)
    bench.desk_status("desk-1", held={"m1": [symbols["approaching"], symbols["gap_boundary"]]})
    done = bench.run()
    assert done.returncode == 0, done.stdout + done.stderr
    pending = [a for a in bench.state["alerts"] if a.startswith("TERMINATION-PENDING(")]
    assert len(pending) == 1 and symbols["approaching"] in pending[0], bench.state["alerts"]
    assert symbols["gap_boundary"] not in pending[0]
    # Healthcheck/digest and watchdog use the same read-only classification.
    health = paper_monitor.field_health(bench.root, [bench.root / "paper-top40v8/desk-1"], NOW)
    assert [line for line in health if line.startswith("TERMINATION-PENDING(")] == pending


def test_the_classification_reads_the_store_the_desks_hold(
    bench: Bench, silent_store: tuple[Path, dict[str, str]]
) -> None:
    store, symbols = silent_store
    bench.ready()
    forward = bench.root / paper_monitor.FORWARD
    forward.parent.mkdir(parents=True, exist_ok=True)
    forward.symlink_to(store)
    bench.desk_status("desk-1", held={"m1": [symbols["boundary"], "NOSUCHUSDT"]}, exits=[EXIT])

    done = run_script(
        # at the bench's clock, as the watchdog asks it: at the wall clock the job states that
        # bench.ready() wrote at NOW age into DECIDE-STALE once the day moves on (a date bomb)
        [sys.executable, str(HEALTHCHECK), "--root", str(bench.root), "--now", NOW.isoformat()]
        + ["classify"],
        bench.env,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    kinds = [line.split("\t")[0] for line in done.stdout.splitlines()]
    assert kinds == ["DELIST-PENDING", "HELD-SILENT"]
    assert "NOSUCHUSDT (held by desk-1/m1) is not a column of the forward store" in done.stdout


# ==================================================================================================
# the monitor's heartbeat, and the watchdog's own


def _field_report(bench: Bench) -> dict:
    done = run_script(
        [sys.executable, str(HEALTHCHECK), "--root", str(bench.root), "--now", NOW.isoformat()]
        + ["report", "--json"],
        bench.env,
    )
    assert done.returncode in (0, 4), done.stdout + done.stderr
    return json.loads(done.stdout)


def test_the_healthcheck_reports_a_watchdog_run_that_failed(bench: Bench) -> None:
    """Polish fix round 1 (M2): a watchdog run that its abort trap ended (FAILED) refreshes the
    heartbeat, so the age alone would read as alive. The healthcheck reads the state too:
    WATCHDOG-FAILED with the detail, ATTENTION; an unreadable state file is WATCHDOG-UNREADABLE;
    a TICKED one raises neither."""

    bench.ready()
    bench.monitor_heartbeat(age_hours=1)
    bench.paper.chmod(0o555)  # its lock file cannot be opened: the run aborts
    try:
        aborted = bench.run()
    finally:
        bench.paper.chmod(0o755)
    assert aborted.returncode == 11 and bench.state["state"] == "FAILED", aborted.stderr
    report = _field_report(bench)
    failed = [c for c in report["field"]["classes"] if c.startswith("WATCHDOG-")]
    assert len(failed) == 1 and failed[0].startswith("WATCHDOG-FAILED(exit 11: the run aborted")
    assert report["status"] == "ATTENTION"

    (bench.logs / "v8_watchdog_state.json").write_text("{not json")
    classes = _field_report(bench)["field"]["classes"]
    assert [c for c in classes if c.startswith("WATCHDOG-")] == [
        "WATCHDOG-UNREADABLE(logs/v8_watchdog_state.json does not read as a state)"
    ]
    (bench.logs / "v8_watchdog_state.json").write_text(json.dumps({"state": "TICKED", "exit": 0}))
    classes = _field_report(bench)["field"]["classes"]
    assert not [c for c in classes if c.startswith("WATCHDOG-")]


def test_a_monitor_that_never_ran_is_an_alert(bench: Bench) -> None:
    bench.ready()

    result = bench.run()

    assert "MONITOR-NEVER-RAN" in result.stdout
    assert bench.state["monitor_stale"] is True
    assert bench.state["monitor_heartbeat_age_hours"] is None


def test_a_fresh_monitor_heartbeat_raises_nothing(bench: Bench) -> None:
    bench.ready()
    bench.monitor_heartbeat(age_hours=2)

    result = bench.run()

    assert "MONITOR-" not in result.stdout
    assert bench.state["alerts"] == []
    assert bench.state["monitor_heartbeat_age_hours"] == 2


def test_the_monitor_staleness_bound_follows_its_cadence(bench: Bench) -> None:
    """Two missed 6-hourly runs plus an hour: 13 h. The bound is derived from the cadence."""

    bench.ready()
    bench.monitor_heartbeat(age_hours=12)
    assert "MONITOR-STALE" not in bench.run().stdout
    assert bench.state["monitor_stale_after_hours"] == 13

    bench.monitor_heartbeat(age_hours=13.2)
    assert "MONITOR-STALE(13h, bound 13h)" in bench.run().stdout

    bench.monitor_heartbeat(age_hours=4)
    hourly = bench.run(TOP40V8_MONITOR_CADENCE_HOURS="1")
    assert "MONITOR-STALE(4h, bound 3h)" in hourly.stdout


@pytest.mark.parametrize(
    ("setup", "overrides"),
    [
        ("none", {}),
        ("ready", {}),
        ("ready", {"FAKE_APPEND": {"exit": 3, "divergence": True}}),
        ("ready", {"FAKE_APPEND": {"exit": 1}}),
        ("ready", {"FAKE_ENGINE": {"tick": {"exit": 3}}}),
        ("ready", {"FAKE_ENGINE": {"tick": {"hung_mark": True, "exit": 2}}}),
        ("stale", {}),
        ("missing", {}),
        ("locked", {}),
    ],
)
def test_every_state_leaves_a_heartbeat(bench: Bench, setup: str, overrides: dict) -> None:
    if setup in ("ready", "missing", "locked"):
        bench.ready()
    if setup == "stale":
        bench.deploy("desk-1")
        bench.launch()
    if setup == "missing":
        overrides = {"TOP40V8_APPEND": str(bench.root / "gone.py")}
    if setup == "locked":
        with holding(bench.paper / "engine.lock"):
            result = bench.run(**overrides)
    else:
        result = bench.run(**overrides)

    # the run's own evidence travels with any failure (Task 36 polish, N2)
    evidence = f"exit {result.returncode}\nstdout: {result.stdout}\nstderr: {result.stderr}"
    assert (bench.logs / "v8_watchdog_state.json").exists(), evidence
    assert bench.state["at"] and bench.state["state"], evidence
    assert (bench.logs / "v8_watchdog.log").read_text().startswith("WATCHDOG "), evidence


# ==================================================================================================
# the bindings: one number, one line, one source


def test_the_divergence_exit_and_line_are_the_appends() -> None:
    watchdog = WATCHDOG.read_text()
    append = APPEND_SCRIPT.read_text()
    exit_code = re.search(r"^DIVERGENCE_EXIT=(\d+)$", watchdog, re.M)
    mark = re.search(r'^DIVERGENCE_MARK="([^"]+)"$', watchdog, re.M)
    assert exit_code and mark

    assert f'_log(f"{mark.group(1)} {{error}}")' in append
    block = append[append.index("except live_append.UniverseDivergenceError") :]
    assert f"return {exit_code.group(1)}" in block[: block.index("except live_append.Live")]


def test_the_hung_line_is_the_engine_guards() -> None:
    for script in (WATCHDOG, SCRIPTS / "top40v8_paper_job.sh"):
        mark = re.search(r'^HUNG_MARK="([^"]+)"', script.read_text(), re.M)
        assert mark, script
        assert f'message = f"{mark.group(1)} the {{job}} of {{desk}}' in ENGINE_SCRIPT.read_text()


def test_the_paths_the_watchdog_hands_the_jobs_are_the_engines_defaults(bench: Bench) -> None:
    engine = ENGINE_SCRIPT.read_text()
    append = APPEND_SCRIPT.read_text()
    forward = paper_monitor.FORWARD.parts
    notices = paper_monitor.NOTICES_LOG.parts

    for text in (engine, append):
        assert f"FORWARD = REPO / {' / '.join(repr(p) for p in forward)}".replace("'", '"') in text
        assert (
            f"NOTICES_LOG = REPO / {' / '.join(repr(p) for p in notices)}".replace("'", '"') in text
        )
    assert REPO / paper_monitor.JOURNAL == probes.JOURNAL


def test_the_field_helper_prints_the_policys_budgets(bench: Bench) -> None:
    bench.ready()

    done = run_script(
        [sys.executable, str(HEALTHCHECK), "--root", str(bench.root), "field"], bench.env
    )

    assert done.returncode == 0, done.stdout + done.stderr
    facts = dict(line.split("\t", 1) for line in done.stdout.splitlines() if "\t" in line)
    paper = POLICY.paper
    assert facts["budget_tick"] == f"{paper.tick_timeout_minutes}m"
    assert facts["budget_decide"] == f"{paper.decision_timeout_minutes}m"
    assert facts["budget_proof"] == f"{paper.proof_timeout_minutes}m"
    assert facts["kill_grace"] == f"{paper.tick_kill_grace_seconds}s"


# ==================================================================================================
# the crontab template: NOT installed, nothing foreign, a schedule the window admits

FORBIDDEN = ("top40v5", "top40-v5", "top40v6", "top40-v6", "cup50", "cup-50", "metals", "tradfi")


def _template_lines() -> list[str]:
    return TEMPLATE.read_text(encoding="utf-8").splitlines()


def _jobs() -> list[str]:
    return [line for line in _template_lines() if line and not line.startswith("#")]


def test_the_template_is_one_managed_block_marked_for_its_checkout() -> None:
    """R-CRON-MARK-CHECKOUT: both marks name the checkout the template's jobs run, by its absolute
    path -- the checkout this template belongs to."""

    lines = _template_lines()
    checkout = template_checkout()

    assert checkout.startswith("/") and checkout.endswith("/" + CHECKOUT_NAME)
    assert (lines[0], lines[-1]) == marks(checkout)
    assert [line for line in lines if line.startswith("# BEGIN") or line.startswith("# END")] == [
        *marks(checkout)
    ]
    assert TEMPLATE.read_text().endswith("\n")
    assert "\r" not in TEMPLATE.read_text()
    for job in _jobs():
        assert all(path == checkout for path in re.findall(r"(/\S+?)/scripts/", job)), job


def test_the_template_arms_only_the_checkout_it_names(tmp_path: Path) -> None:
    """The template judged from the checkout its marks name is usable; from any other (a copy, a
    moved checkout) it is refused before any crontab is read."""

    template = TEMPLATE.read_bytes()
    plan = paper_monitor.cron_template(template, Path(template_checkout()))
    assert plan.checkout == template_checkout()
    assert paper_monitor.cron_block(b"", template, Path(template_checkout())).state == "ABSENT"
    with pytest.raises(paper_monitor.CronTemplateError, match="this checkout is"):
        paper_monitor.cron_block(b"", template, tmp_path)


def test_the_template_carries_no_foreign_line() -> None:
    """No V5, V6, CUP-50, metals, tradfi or portfolio line: once the checkout's own path is set
    aside (its name holds "portfolio"), no job names anything but a top40v8 script."""

    root = re.search(r"(/\S+/" + CHECKOUT_NAME + r")/", TEMPLATE.read_text())
    assert root, "the template names no checkout path"
    assert root.group(1) == template_checkout()
    for line in _template_lines():
        rest = line.replace(root.group(1), "<ROOT>").lower()
        assert not any(word in rest for word in FORBIDDEN), line
        assert "portfolio" not in rest, line
    for job in _jobs():
        scripts = re.findall(r"scripts/(\S+)", job)
        assert scripts and all(s.startswith("top40v8_") for s in scripts), job
        assert all(path == root.group(1) for path in re.findall(r"(/\S+?)/scripts/", job)), job


def test_the_template_runs_this_checkouts_scripts() -> None:
    root = re.search(r"(/\S+/" + CHECKOUT_NAME + r")/", TEMPLATE.read_text())
    assert root and root.group(1).endswith("/" + CHECKOUT_NAME)
    for job in _jobs():
        for script in re.findall(r"scripts/(top40v8_\S+)", job):
            assert (SCRIPTS / script).is_file(), script


def test_the_template_sets_no_test_seam() -> None:
    assert "TOP40V8_" not in TEMPLATE.read_text()
    assert "CRON_TZ" not in "\n".join(_jobs())


def test_the_template_schedule_is_the_specs() -> None:
    schedule = {}
    for job in _jobs():
        found = re.search(r"scripts/(top40v8_\w+)\.\w+(?: (decide|proof|watch))?", job)
        assert found, job
        name = found.group(1) + (f" {found.group(2)}" if found.group(2) else "")
        schedule[name] = job.split("cd ")[0].split(" /bin/bash")[0].strip()
    assert schedule == {
        "top40v8_paper_watchdog": "12,42 * * * *",
        "top40v8_paper_job decide": "22 * * * *",
        "top40v8_paper_job proof": "30 14 * * *",
        "top40v8_delist_watch watch": "3-58/5 * * * *",
        "top40v8_run_monitor_skill": "20 */6 * * *",
        "top40v8_desk_tearsheets": "50 7 * * 1",
        "top40v8_rearm_check": "@reboot",
    }


def test_the_jobs_cadences_are_the_crons() -> None:
    """The decide job hourly, the proof daily at 14:30 local -- 12:30 UTC in summer, 13:30 in
    winter: after 12:00 UTC all year. The staleness bounds the watchdog applies follow them."""

    decide = next(j for j in _jobs() if "top40v8_paper_job.sh decide" in j)
    proof = next(j for j in _jobs() if "top40v8_paper_job.sh proof" in j)
    assert decide.split()[1:5] == ["*", "*", "*", "*"]
    assert proof.split()[2:5] == ["*", "*", "*"]
    local_hour = int(proof.split()[1])
    assert all(local_hour - offset >= 12 for offset in (1, 2))  # CET +1, CEST +2
    assert paper_monitor.JOB_CADENCE_HOURS == {"decide": 1, "proof": 24}
    assert paper_monitor.JOB_STALE_AFTER_HOURS == {"decide": 3, "proof": 26}


def test_the_watchdogs_cron_minutes_are_inside_its_window() -> None:
    """Local minutes are UTC minutes (a whole-hour offset): both of the watchdog's entries fall in
    its T+8..T+55 window all year."""

    start = int(re.search(r"^WINDOW_START_MIN=(\d+)$", WATCHDOG.read_text(), re.M).group(1))  # type: ignore[union-attr]
    end = int(re.search(r"^WINDOW_END_MIN=(\d+)$", WATCHDOG.read_text(), re.M).group(1))  # type: ignore[union-attr]
    job = next(j for j in _jobs() if "top40v8_paper_watchdog" in j)
    minutes = [int(m) for m in job.split()[0].split(",")]
    assert minutes == [12, 42]
    assert all(start <= m < end for m in minutes)
    assert job.split()[1:5] == ["*", "*", "*", "*"]


def test_the_monitor_cadence_is_the_crons(bench: Bench) -> None:
    job = next(j for j in _jobs() if "top40v8_run_monitor_skill" in j)
    hours = int(job.split()[1].split("/")[1])
    declared = re.search(
        r'MONITOR_CADENCE_HOURS="\$\{TOP40V8_MONITOR_CADENCE_HOURS:-(\d+)\}"', WATCHDOG.read_text()
    )
    assert declared and int(declared.group(1)) == hours == paper_monitor.MONITOR_CADENCE_HOURS


# ==================================================================================================
# the re-arm check (fake crontab, fake pgrep, fake proxy)


def _crontab(bench: Bench) -> str:
    path = Path(bench.env["FAKE_CRONTAB_FILE"])
    return path.read_text() if path.exists() else ""


def _install_by_hand(bench: Bench, text: str) -> None:
    Path(bench.env["FAKE_CRONTAB_FILE"]).write_text(text)


FOREIGN = (
    "# m h dom mon dow command\n"
    "*/5 * * * * /home/x/.worktrees/live-v1-parity/scripts/portfolio_engine_watchdog.sh\n"
    "# BEGIN Top-40 V6 desks (managed)\n"
    "35 1,9,17 * * * /bin/bash /home/x/v6/scripts/top40v6_paper_watchdog.sh >/dev/null 2>&1\n"
    "# END Top-40 V6 desks (managed)\n"
)


def test_rearm_is_not_armed_before_the_launch(bench: Bench) -> None:
    result = bench.run(REARM)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "REARM NOT-ARMED" in result.stdout
    assert bench.rearm_state["state"] == "NOT-ARMED"


def test_rearm_install_is_refused_before_the_launch(bench: Bench) -> None:
    bench.deploy("desk-1")
    _install_by_hand(bench, FOREIGN)

    result = bench.run(REARM, "--install")

    assert result.returncode == 7, result.stdout + result.stderr
    assert "REARM REFUSED" in result.stdout
    assert _crontab(bench) == FOREIGN, "nothing may be installed before the launch record"
    assert not Path(bench.env["FAKE_CRONTAB_CALLS"]).exists(), "not even read"


def test_rearm_install_replaces_the_block_and_keeps_every_other_line(bench: Bench) -> None:
    bench.ready()
    stale_block = (
        f"{bench.begin}\n12 * * * * /bin/bash {bench.checkout}/scripts/top40v8_paper_watchdog.sh\n"
        f"{bench.end}\n"
    )
    after = "0 4 * * * /usr/bin/true # after\n"
    _install_by_hand(bench, FOREIGN + stale_block + after)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "REARM ARMED mode=install" in result.stdout
    installed = _crontab(bench)
    assert installed == FOREIGN + bench.template + after, "in place, every other line kept"
    assert installed.count(bench.begin) == 1
    backups = list(bench.logs.glob("v8_crontab.before-install.*.txt"))
    assert len(backups) == 1
    assert backups[0].read_text() == FOREIGN + stale_block + after

    with proxy() as url:
        again = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)
    assert again.returncode == 0
    assert _crontab(bench) == installed, "a second install changes nothing"


def test_rearm_install_into_an_empty_crontab(bench: Bench) -> None:
    bench.ready()

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _crontab(bench) == bench.template


def test_rearm_install_that_crontab_refuses_is_refused(bench: Bench) -> None:
    bench.ready()
    _install_by_hand(bench, FOREIGN)

    result = bench.run(REARM, "--install", FAKE_CRONTAB_REFUSE="1")

    assert result.returncode == 7
    assert _crontab(bench) == FOREIGN


def test_rearm_check_is_armed_with_the_template_cron_and_a_good_clock(bench: Bench) -> None:
    bench.ready()
    _install_by_hand(bench, FOREIGN + bench.template)

    with proxy() as url:
        result = bench.run(REARM, TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "REARM ARMED mode=check" in result.stdout
    assert _crontab(bench) == FOREIGN + bench.template, "a check writes nothing"
    calls = Path(bench.env["FAKE_CRONTAB_CALLS"]).read_text().splitlines()
    assert calls and all(call == "-l" for call in calls)


@pytest.mark.parametrize(
    ("case", "code", "state"),
    [
        ("launched, no block", 3, "CRON-LOST"),
        ("no cron daemon", 3, "CRON-LOST"),
        ("an edited block", 4, "CRON-DRIFT"),
        ("two blocks", 4, "CRON-DRIFT"),
        ("armed before the launch", 4, "CRON-DRIFT"),
        ("a skewed clock", 5, "CLOCK-SKEW"),
        ("an unmeasurable clock", 5, "CLOCK-SKEW"),
    ],
)
def test_rearm_check_states(bench: Bench, case: str, code: int, state: str) -> None:
    if case == "armed before the launch":
        bench.deploy("desk-1")
    else:
        bench.ready()
    block = bench.template
    if case == "launched, no block":
        _install_by_hand(bench, FOREIGN)
    elif case == "an edited block":
        _install_by_hand(bench, FOREIGN + block.replace("12,42 * * * *", "12 * * * *"))
    elif case == "two blocks":
        _install_by_hand(bench, block + FOREIGN + block)
    else:
        _install_by_hand(bench, FOREIGN + block)
    extra: dict[str, str] = {}
    if case == "no cron daemon":
        extra["FAKE_PGREP_EXIT"] = "1"

    with proxy(
        skew=600.0 if case == "a skewed clock" else 0.0, refuse=case.endswith("ble clock")
    ) as url:
        result = bench.run(REARM, TOP40V8_PROXY_URL=url, **extra)

    assert result.returncode == code, result.stdout + result.stderr
    assert f"REARM {state}" in result.stdout
    assert bench.rearm_state["state"] == state
    detail = {
        "launched, no block": "the crontab holds no managed block",
        "no cron daemon": "no cron daemon runs",
        "an edited block": "differs from tournament/top40-v8/cron/top40v8.crontab",
        "two blocks": "2 BEGIN and 2 END marks",
        "armed before the launch": "installed but the journal holds no launch record",
        "a skewed clock": "SKEW",
        "an unmeasurable clock": "UNMEASURED",
    }[case]
    assert detail in bench.rearm_state["detail"], bench.rearm_state["detail"]


def test_rearm_check_without_its_template_is_missing_scripts(bench: Bench) -> None:
    (bench.root / "tournament" / "top40-v8" / "cron" / "top40v8.crontab").unlink()

    result = bench.run(REARM)

    assert result.returncode == 6
    assert bench.rearm_state["state"] == "MISSING-SCRIPTS"


def test_the_rearm_check_only_reads_the_crontab_unless_told_to_install() -> None:
    """The two writes -- the install and the restore of the saved table -- sit inside the install
    branch; the check reads ``crontab -l`` only (the behaviour is tested above)."""

    text = REARM.read_text()
    writes = [
        i
        for i, line in enumerate(text.splitlines())
        if '"$CRONTAB" "' in line and '"$CRONTAB" -l' not in line
    ]
    assert len(writes) == 2
    lines = text.splitlines()
    start = lines.index('if [ "$MODE" = "install" ]; then')
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "fi")
    assert all(start < i < end for i in writes)


# ==================================================================================================
# monitor completion/API contracts live in test_v8_monitor_review and test_v8_codex.

def test_the_pinned_version_is_the_policys(bench: Bench) -> None:
    """The healthcheck's ``cli`` names the stage's copy of ``POLICY.agents.cli_version`` and its
    sha256 -- the version is the policy's, never one typed in the runner."""

    done = run_script(
        [sys.executable, str(HEALTHCHECK), "--root", str(bench.root), "cli"], bench.env
    )

    assert done.returncode == 0, done.stdout + done.stderr
    facts = dict(line.split("\t", 1) for line in done.stdout.splitlines())
    assert facts == {
        "cli": str(bench.pinned),
        "version": POLICY.agents.cli_version,
        "sha256": hashlib.sha256(bench.pinned.read_bytes()).hexdigest(),
    }
    text = RUNNER.read_text()
    assert POLICY.agents.cli_version not in text, "no version typed in the runner"
    assert not re.search(r"^[^#]*(^|\s)claude\s+-p\b", text, re.M), "never `claude` by name"


# the skill: the living brain, coupled to the scripts


def _watchdog_states() -> list[str]:
    return sorted(set(re.findall(r'publish_state "([A-Z-]+)"', WATCHDOG.read_text())))


def test_the_watchdog_has_exactly_the_twelve_states_and_codes() -> None:
    text = WATCHDOG.read_text()
    codes = dict(re.findall(r"^EXIT_([A-Z_]+)=(\d+)$", text, re.M))
    assert codes == {
        "TICKED": "0",
        "RUNNING": "0",
        "NEVER_STARTED": "2",
        "DIVERGENCE": "3",
        "APPEND_FAILED": "4",
        "TICK_FAILED": "5",
        "MISSING_SCRIPTS": "6",
        "HUNG_ENGINE": "7",
        "DETECTOR_STALE": "8",
        "DELIST_PENDING": "9",
        "REBOOTED": "10",
        "FAILED": "11",  # the abort trap's, and a state file that could not be written
    }
    assert _watchdog_states() == sorted(
        [
            "TICKED",
            "RUNNING",
            "NEVER-STARTED",
            "UNIVERSE-DIVERGENCE",
            "APPEND-FAILED",
            "TICK-FAILED",
            "MISSING-SCRIPTS",
            "HUNG-ENGINE",
            "DETECTOR-STALE",
            "DELIST-PENDING",
            "REBOOTED",
            "FAILED",  # the abort trap's (Task 36 polish, N1): its exit is the abort's own
        ]
    )


def test_every_watchdog_state_is_in_the_skills_table() -> None:
    text = SKILL.read_text()
    for state in _watchdog_states():
        assert re.search(rf"^\| `{state}` \|", text, re.M), state


def test_the_skill_names_every_failure_class() -> None:
    text = SKILL.read_text()
    for name in (
        "PARITY-BROKEN",
        "UNIVERSE-DIVERGENCE",
        "DATA-STALE",
        "NO-TICK",
        "HOURLY-GAP",
        "DEPLOYMENT-DRIFT",
        "Lineage drift",
        "APPEND-INVARIANCE",
        "Sleeve drift",
        "Engine lock contention",
        "HUNG-ENGINE",
        "Runaway CPU",
        "MONITOR-STALE",
        "MONITOR-NEVER-RAN",
        "HISTORICAL-PARITY",
        "SLEEVE-RECONCILIATION",
        "DELIST-PENDING",
        "DELIST-LAG",
        "NOTICE-UNPARSED",
        "BOOK-INVALID",
        "REBALANCE-MISSED",
        "CHECKPOINT-DRIFT",
        "DECISION-PARITY",
        "CRON-LOST",
        "DETECTOR-STALE",
        "HELD-SILENT",
        "TERMINATION-PENDING",
        "REBOOTED",
    ):
        assert name in text, name


def test_the_skill_names_every_label_the_healthcheck_prints() -> None:
    text = SKILL.read_text()
    labels = {
        *paper_monitor.INCIDENT_CLASSES.values(),
        *paper_monitor.REFUSAL_CLASSES.values(),
        *paper_monitor.INFORMATIONAL,
        "PROOF-UNVERIFIED",
        "REFUSED",
        "TRANSIENT",
        "STORE-UNREADABLE",
        "WATCHDOG-NEVER-RAN",
        "WATCHDOG-FAILED",
        "WATCHDOG-UNREADABLE",
        "DATA-STALE",
        "HELD-SILENT",
        "DELIST-PENDING",
        "HOURLY-GAP",
        "MONITOR-STALE",
        "MONITOR-NEVER-RAN",
    }
    missing = sorted(label for label in labels if f"`{label}`" not in text)
    assert missing == []


def test_the_skill_names_every_alert_of_the_append_and_the_detector() -> None:
    from crypto_trade.tournament.v8.desk import live_append

    text = SKILL.read_text()
    alerts = (*live_append.ALERTS, *delist_watch.ALERTS)
    missing = sorted({alert for alert in alerts if f"`{alert}`" not in text})
    assert missing == []


def test_the_incident_classes_cover_every_incident_kind() -> None:
    from crypto_trade.tournament.v8.desk import records

    assert set(paper_monitor.INCIDENT_CLASSES) == set(records.INCIDENT_KINDS)


def test_monitor_runbook_records_evidence_and_recovery_boundaries() -> None:
    text = SKILL.read_text()
    for phrase in (
        "parity --decision", "never hand-edit", "third consecutive day", "Lost weeks are normal",
        "sleeve_reenabled", "record the lag", "--journal", "catchup_verdict", "A2",
        "tournament/top40-v8/private/", "Never move the journal or the checkout",
        "scripts/top40v8_rearm_check.sh --install", "Never rank", "never intervenes",
    ):
        assert phrase in text, phrase
    assert "push notification" in text and "send a push notification" in text


def test_monitor_runbook_names_the_cron_check_and_both_heartbeats() -> None:
    text = SKILL.read_text()
    for path in (
        "logs/v8_watchdog_state.json", "logs/v8_monitor_state.json",
        "bash scripts/top40v8_rearm_check.sh", "tournament/top40-v8/cron/top40v8.crontab",
    ):
        assert path in text, path


def test_monitor_runbook_documents_the_current_no_tool_boundary() -> None:
    text = SKILL.read_text()
    for phrase in (
        "stateless no-tool", "Sol/max", "has no tools", "untrusted", "checkout marks",
        "deployment-aware incident cursor", "same outcome", "remaining incidents stay pending",
        "STATE-UNWRITTEN", "DECIDE-RUNNING", "PROOF-RUNNING", "the job's own bound",
    ):
        assert phrase in text, phrase


def test_the_skill_drives_no_other_editions_script() -> None:
    text = SKILL.read_text()
    for other in ("top40v5_", "top40v6_", "cup50", "metalscup"):
        assert f"scripts/{other}" not in text
        assert f"uv run python scripts/{other}" not in text
