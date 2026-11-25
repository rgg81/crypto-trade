"""Canonical event playback, real process termination and read-only configuration safety.

Codex wire and launch contracts are in test_v8_codex.py.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from crypto_trade.tournament.v8 import jail, runtime, streams
from crypto_trade.tournament.v8.policy import POLICY

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "top40v8" / "streams"


SESSION_ID = "6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f"


TOKEN = "TEST-ONLY-HOST-SECRET-0123456789"


CFG = "/home/team/.t8"


def _request(**changes) -> runtime.SessionRequest:
    base = {
        "team": "team-07",
        "segment_id": "r1-research-000",
        "prompt": "Round 1 research segment for your team. PROMPT-MARKER-1234.",
        "session_id": SESSION_ID,
        "resume": False,
        "role": "researcher",
        "effort": "max",
    }
    base.update(changes)
    return runtime.SessionRequest(**base)


@pytest.mark.parametrize(
    "changes,flag",
    [
        ({}, True),
        ({"team": "canary-01", "resume": True}, True),
        ({"team": "canary-01", "role": "engineer"}, True),
        ({"team": "canary-01"}, 1),
    ],
)
def test_confinement_diagnostic_instructions_cannot_be_granted_to_participants(
    tmp_path, changes, flag
):
    request = _request(**changes)
    with pytest.raises(runtime.SessionLaunchError, match="fresh organizer canary"):
        runtime.launch(
            request,
            SimpleNamespace(team=request.team),
            policy=POLICY,
            cli=tmp_path / "unused-cli",
            venv=tmp_path / "unused-venv",
            confinement_probe=flag,
        )


@pytest.mark.parametrize("kind", ["file", "symlink", "nonempty"])
def test_trial_ipc_mount_cannot_follow_or_shadow_participant_files(tmp_path, kind):
    from crypto_trade.tournament.v8.trial_client import SOCKET

    stage = tmp_path / "stage"
    target = stage / "lane" / Path(SOCKET).name
    target.parent.mkdir(parents=True)
    if kind == "file":
        target.touch()
    elif kind == "symlink":
        target.symlink_to(tmp_path / "missing", target_is_directory=True)
    else:
        target.mkdir()
        (target / "evidence").write_text("preserve me")
    request = _request()
    with pytest.raises(runtime.SessionLaunchError, match="trial IPC mount target"):
        runtime.launch(
            request,
            SimpleNamespace(team=request.team, stage=stage),
            policy=POLICY,
            cli=tmp_path / "unused-cli",
            venv=tmp_path / "unused-venv",
        )
    assert os.path.lexists(target)


def _secrets(tmp_path: Path, token: str = TOKEN) -> Path:
    directory = tmp_path / "secrets"
    path = directory / "oauth_token"
    if path.exists():
        return directory  # reused as the test left it (a test may have broken it on purpose)
    directory.mkdir(mode=0o700)
    path.write_text(token + "\n", encoding="ascii")
    path.chmod(0o600)
    return directory


class FakeClock:
    def __init__(self, start: float = 1_000.0):
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_scripted_runtime_replays_a_fixture_and_records_the_request():
    clock = FakeClock()
    session = runtime.ScriptedSession.from_fixture(FIXTURES / "happy.jsonl", exit_code=0)
    scripted = runtime.ScriptedRuntime([session], policy=POLICY, clock=clock, sleep=clock.sleep)
    handle = scripted.launch(_request())
    events = [event for event in handle.events() if event is not None]
    assert events[0]["subtype"] == "init"
    assert events[-1]["type"] == "result"
    assert handle.wait() == 0 and handle.returncode == 0
    receipt = handle.receipt()
    assert receipt.init_ok and receipt.subtype == "success"
    assert scripted.requests == [_request()]
    assert scripted.argvs[0] == runtime.codex_argv(_request(), POLICY)


def test_scripted_delays_are_virtual_and_feed_the_stall_tracker():
    clock = FakeClock(start=0.0)
    lines = (FIXTURES / "rate_limited.jsonl").read_text(encoding="utf-8").splitlines()
    times = [0.0, 5.0, 6.0, 10.0, 12.0, 20.0, 25.0, 85.0, 140.0, 150.0, 180.0, 190.0]
    delays = tuple(b - a for a, b in zip([0.0, *times[:-1]], times, strict=True))
    session = runtime.ScriptedSession(steps=tuple(lines), delays=delays)
    scripted = runtime.ScriptedRuntime([session], policy=POLICY, clock=clock, sleep=clock.sleep)
    started = time.monotonic()
    handle = scripted.launch(_request())
    assert len([event for event in handle.events() if event is not None]) == 12
    assert time.monotonic() - started < 5.0  # nothing really slept
    receipt = handle.receipt()
    assert receipt.stall_seconds == pytest.approx(150.0)
    assert receipt.started == 0.0 and receipt.ended == pytest.approx(190.0)


def test_scripted_heartbeat_yields_during_long_delays():
    clock = FakeClock(start=0.0)
    session = runtime.ScriptedSession(
        steps=('{"type": "assistant", "message": {}}',), delays=(10.0,)
    )
    handle = runtime.ScriptedRuntime([session], clock=clock, sleep=clock.sleep).launch(_request())
    seen = list(handle.events(heartbeat=3.0))
    assert seen[:4] == [None, None, None, None]
    assert seen[4] == {"type": "assistant", "message": {}}
    assert clock.now == pytest.approx(10.0)


def test_scripted_hang_is_ended_by_the_configured_signal():
    clock = FakeClock(start=0.0)
    session = runtime.ScriptedSession.from_fixture(
        FIXTURES / "happy.jsonl", hang=True, stop_on="terminate"
    )
    handle = runtime.ScriptedRuntime([session], clock=clock, sleep=clock.sleep).launch(_request())
    beats = 0
    for event in handle.events(heartbeat=60.0):
        if event is None:
            beats += 1
            if beats == 2:
                assert handle.interrupt() is True  # delivered, but this session ignores SIGINT
            if beats == 3:
                assert handle.terminate(grace_s=60.0) == 143
    assert handle.signals == ["SIGINT", "SIGTERM"]
    assert handle.returncode == 143
    assert handle.receipt().exit_code == 143


def test_scripted_wait_on_a_hanging_session_times_out():
    session = runtime.ScriptedSession(steps=(), hang=True)
    handle = runtime.ScriptedRuntime([session]).launch(_request())
    with pytest.raises(subprocess.TimeoutExpired):
        handle.wait(timeout=0)
    assert handle.kill() == 137


def test_scripted_wait_plays_the_remaining_steps_before_hanging():
    clock = FakeClock(start=0.0)
    marks: list[str] = []
    session = runtime.ScriptedSession(
        steps=(lambda req: marks.append("ran"), '{"type": "assistant", "message": {}}'),
        delays=(30.0, 30.0),
        hang=True,
    )
    handle = runtime.ScriptedRuntime([session], clock=clock, sleep=clock.sleep).launch(_request())
    with pytest.raises(subprocess.TimeoutExpired):
        handle.wait(timeout=0)
    assert marks == ["ran"] and clock.now == pytest.approx(60.0)
    assert handle.monitor.events == 1
    assert handle.interrupt() is True and handle.wait() == 130


def test_scripted_receipt_keeps_an_exit_at_time_zero():
    clock = FakeClock(start=0.0)
    session = runtime.ScriptedSession(steps=())
    handle = runtime.ScriptedRuntime([session], clock=clock, sleep=clock.sleep).launch(_request())
    assert handle.wait() == 0
    clock.now = 500.0
    receipt = handle.receipt()
    assert receipt.started == 0.0 and receipt.ended == 0.0


def test_scripted_callable_steps_run_in_order(tmp_path):
    marks: list[str] = []
    session = runtime.ScriptedSession(
        steps=(
            lambda req: marks.append(f"first:{req.segment_id}"),
            '{"type": "assistant", "message": {}}',
            lambda req: (tmp_path / "SUBMISSION.json").write_text("{}"),
        ),
        exit_code=3,
    )
    handle = runtime.ScriptedRuntime([session]).launch(_request())
    assert handle.wait() == 3
    assert marks == ["first:r1-research-000"]
    assert (tmp_path / "SUBMISSION.json").exists()


def test_scripted_runtime_factory_and_exhaustion():
    seen: list[str] = []

    def factory(req: runtime.SessionRequest) -> runtime.ScriptedSession:
        seen.append(req.segment_id)
        return runtime.ScriptedSession(steps=())

    scripted = runtime.ScriptedRuntime(factory)
    scripted.launch(_request(segment_id="a")).wait()
    scripted.launch(_request(segment_id="b")).wait()
    assert seen == ["a", "b"]
    finite = runtime.ScriptedRuntime([runtime.ScriptedSession(steps=())])
    finite.launch(_request())
    with pytest.raises(runtime.SessionLaunchError):
        finite.launch(_request())


def test_scripted_runtime_refuses_a_request_for_another_teams_jail(tmp_path):
    spec = jail.JailSpec(
        team="team-08",
        stage=tmp_path / "stage" / "tok",
        cpus=tuple(sorted(os.sched_getaffinity(0))),
        memory_max="8G",
        cpu_quota="200%",
        binds=(),
    )
    with pytest.raises(runtime.SessionLaunchError, match="team"):
        runtime.ScriptedRuntime([runtime.ScriptedSession(steps=())]).launch(_request(), spec)


_CHILD = r"""
import os, signal, sys, time
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
def on_int(signum, frame):
    # The signal may arrive during print's flush. Avoid re-entering its buffered writer.
    os.write(1, b'{"type": "result", "subtype": "error_during_execution", "total_cost_usd": 0.5}\n')
    sys.exit(130)
signal.signal(signal.SIGINT, on_int)
prompt = sys.stdin.read()
sys.stderr.write("stdin=%d bytes\n" % len(prompt))
for line in lines:
    print(line, flush=True)
if sys.argv[2] == "hang":
    while True:
        time.sleep(0.05)
sys.exit(int(sys.argv[2]))
"""


def _child_handle(tmp_path: Path, fixture: str, mode: str) -> runtime.SessionHandle:
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script), str(FIXTURES / fixture), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = runtime.SessionHandle(
        process,
        monitor=streams.SessionMonitor(POLICY),
        target_argv0=None,
        stream_log=tmp_path / "stream.jsonl",
    )
    handle.send_prompt("hello prompt")
    return handle


_STALLING_CHILD = r"""
import sys, time
print(open(sys.argv[1], encoding="utf-8").readline().strip(), flush=True)
print('{"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}}', flush=True)
time.sleep(1.0)
print('{"type":"assistant","message":{"model":"gpt-6.1-sol","content":[]}}', flush=True)
print('{"type":"result","subtype":"success","total_cost_usd":0}', flush=True)
"""


def _stalling_handle(tmp_path: Path) -> runtime.SessionHandle:
    script = tmp_path / "stalling.py"
    script.write_text(_STALLING_CHILD, encoding="utf-8")
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script), str(FIXTURES / "happy.jsonl")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = runtime.SessionHandle(
        process, monitor=streams.SessionMonitor(POLICY), target_argv0=None
    )
    handle.send_prompt("x")
    return handle


def _late_reader(handle: runtime.SessionHandle) -> None:
    time.sleep(1.8)  # busy elsewhere (a witness copy, another team) through the whole stall
    for event in handle.events(heartbeat=0.1):
        if event is None and handle.poll() is not None:
            break


def _busy_mid_stall(handle: runtime.SessionHandle) -> None:
    seen = 0
    for event in handle.events(heartbeat=0.05):
        if event is not None:
            seen += 1
            if seen == 2:  # has just read the rejection, then goes busy for longer than the stall
                time.sleep(2.0)
        elif handle.poll() is not None:
            break


def _receipt_only(handle: runtime.SessionHandle) -> None:
    return None  # never iterates events(); receipt() folds the queued lines in at the end


@pytest.mark.parametrize("consume", [_late_reader, _busy_mid_stall, _receipt_only])
def test_stall_credit_uses_arrival_time_not_read_time(tmp_path, consume):
    handle = _stalling_handle(tmp_path)
    consume(handle)
    assert handle.wait(timeout=30) == 0
    receipt = handle.receipt()
    assert receipt.stalls == 1
    assert 0.8 <= receipt.stall_seconds <= 1.6, receipt.stall_seconds


def test_stalls_are_timed_on_the_monotonic_clock_not_the_wall(tmp_path):
    """R-HOST-SUSPEND: a host that sleeps inside a stall jumps the wall clock but not the
    monotonic one. The stall is stamped on the monotonic clock, so the sleep -- credited apart by
    the runner -- is never in it."""

    script = tmp_path / "stalling.py"
    script.write_text(_STALLING_CHILD, encoding="utf-8")
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script), str(FIXTURES / "happy.jsonl")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    jumped = {"by": 0.0}
    handle = runtime.SessionHandle(
        process,
        monitor=streams.SessionMonitor(POLICY),
        target_argv0=None,
        clock=lambda: time.time() + jumped["by"],
    )
    handle.send_prompt("x")
    seen = 0
    for event in handle.events(heartbeat=0.05):
        if event is not None:
            seen += 1
            if seen == 2:  # the rejection: the host sleeps an hour now
                jumped["by"] = 3600.0
        elif handle.poll() is not None:
            break
    assert handle.wait(timeout=30) == 0
    receipt = handle.receipt()
    assert receipt.stalls == 1
    assert 0.8 <= receipt.stall_seconds <= 1.6, receipt.stall_seconds
    assert handle.stall_seconds() == pytest.approx(receipt.stall_seconds)
    assert receipt.ended - receipt.started >= 3600.0  # the wall clock saw the sleep
    # the exit is stamped on both clocks together, and the receipt says which reading it used
    assert handle.ended == receipt.ended
    assert handle.receipt_monotonic == handle.ended_monotonic
    assert abs(handle.ended_monotonic - time.monotonic()) < 30.0


def test_scripted_stalls_are_timed_on_the_injected_monotonic_clock():
    wall, mono = FakeClock(start=0.0), FakeClock(start=500.0)

    def sleep(seconds: float) -> None:
        wall.sleep(seconds)
        mono.sleep(seconds)

    def host_sleeps(_request) -> None:
        wall.now += 3600.0  # the wall clock only

    rejected = '{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}'
    session = runtime.ScriptedSession(
        steps=(rejected, host_sleeps, '{"type": "assistant", "message": {}}'),
        delays=(10.0, 20.0, 30.0),
    )
    scripted = runtime.ScriptedRuntime(
        [session], policy=POLICY, clock=wall, sleep=sleep, monotonic=mono
    )
    handle = scripted.launch(_request())
    for _ in handle.events():
        pass
    receipt = handle.receipt()
    assert receipt.stall_seconds == pytest.approx(50.0)
    assert receipt.ended - receipt.started == pytest.approx(3660.0)
    assert (handle.ended_monotonic, handle.receipt_monotonic) == (560.0, 560.0)


def test_known_secrets_are_redacted_from_the_stream_log_events_and_stderr(tmp_path):
    script = tmp_path / "leaky.py"
    script.write_text(
        "import sys\n"
        f"secret = {TOKEN!r}\n"
        'print(\'{"type": "assistant", "message": {"content": [{"type": "text", \''
        "'\"text\": \"' + secret + '\"}]}}', flush=True)\n"
        "sys.stderr.write('stderr has ' + secret + '\\n')\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    log, err = tmp_path / "stream.jsonl", tmp_path / "stderr.log"
    handle = runtime.SessionHandle(
        process,
        monitor=streams.SessionMonitor(POLICY),
        target_argv0=None,
        stream_log=log,
        stderr_log=err,
        redact=(TOKEN,),
    )
    handle.send_prompt("x")
    events = [event for event in handle.events(heartbeat=5.0) if event is not None]
    assert handle.wait(timeout=10) == 0
    handle._err_reader.join(timeout=5)
    assert events[0]["message"]["content"][0]["text"] == "[REDACTED]"
    for text in (log.read_text(), err.read_text(), "\n".join(handle.stderr_tail())):
        assert TOKEN not in text
        assert "[REDACTED]" in text


def test_session_handle_streams_events_and_builds_a_receipt(tmp_path):
    handle = _child_handle(tmp_path, "happy.jsonl", "0")
    events = [event for event in handle.events(heartbeat=5.0) if event is not None]
    assert handle.wait(timeout=10) == 0
    assert len(events) == 11
    receipt = handle.receipt()
    assert receipt.exit_code == 0 and receipt.init_ok and receipt.subtype == "success"
    assert (tmp_path / "stream.jsonl").read_text(encoding="utf-8").count("\n") == 11
    assert any("stdin=12 bytes" in line for line in handle.stderr_tail())


def test_session_completion_waits_for_host_service_cleanup(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class Relay:
        def stop(self):
            entered.set()
            assert release.wait(10)

    process = subprocess.Popen(
        [sys.executable, "-c", "pass"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    handle = runtime.SessionHandle(
        process, monitor=streams.SessionMonitor(POLICY), target_argv0=None, relay=Relay()
    )
    receipts = []
    reader = threading.Thread(target=lambda: receipts.append(handle.receipt()))
    try:
        assert entered.wait(2) and process.poll() == 0
        assert handle.poll() is None and handle.returncode is None
        with pytest.raises(subprocess.TimeoutExpired):
            handle.wait(timeout=0.05)
        reader.start()
        reader.join(timeout=0.05)
        assert not receipts and reader.is_alive()
        release.set()
        assert handle.wait(timeout=2) == 0
        reader.join(timeout=2)
        assert len(receipts) == 1 and handle.poll() == handle.returncode == 0
    finally:
        release.set()
        handle.wait(timeout=2)
        if reader.is_alive():
            reader.join(timeout=2)


def test_session_cleanup_failure_refuses_successful_process_completion():
    class Relay:
        def stop(self):
            raise RuntimeError("dispatcher survived")

    process = subprocess.Popen(
        [sys.executable, "-c", "pass"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    handle = runtime.SessionHandle(
        process, monitor=streams.SessionMonitor(POLICY), target_argv0=None, relay=Relay()
    )
    assert handle._cleanup_done.wait(2)
    for operation in (lambda: handle.wait(timeout=2), handle.poll, handle.receipt):
        with pytest.raises(runtime.SessionLaunchError, match="cleanup failed"):
            operation()


def test_session_handle_interrupt_reaches_the_target(tmp_path):
    handle = _child_handle(tmp_path, "crash.jsonl", "hang")
    seen = 0
    for event in handle.events(heartbeat=0.2):
        if event is not None:
            seen += 1
            if seen == 3:
                assert handle.interrupt() is True
    assert handle.wait(timeout=10) == 130
    receipt = handle.receipt()
    assert receipt.subtype == "error_during_execution"


def test_session_handle_terminate_escalates_to_kill(tmp_path):
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        'print(\'{"type": "assistant", "message": {}}\', flush=True)\n'
        "while True:\n    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = runtime.SessionHandle(
        process, monitor=streams.SessionMonitor(POLICY), target_argv0=None
    )
    handle.send_prompt("x")
    next(event for event in handle.events(heartbeat=5.0) if event is not None)
    started = time.monotonic()
    code = handle.terminate(grace_s=0.5)
    assert code == -9
    assert time.monotonic() - started < 10


def test_find_descendant_matches_argv0_shallowest_first(tmp_path):
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(script)], stdout=subprocess.PIPE, text=True
    )
    try:
        child_pid = int(process.stdout.readline())
        assert runtime.find_descendant(process.pid, sys.executable) == child_pid
        assert runtime.find_descendant(process.pid, "/opt/t8/release/bin/codex") is None
    finally:
        os.kill(child_pid, 9)
        process.kill()
        process.wait()


@pytest.mark.parametrize("planted", ["file-symlink", "dir-symlink", "ancestor-symlink"])
def test_write_cfg_refuses_symlinks_and_never_touches_their_targets(tmp_path, planted):
    """Re-review 2: write_cfg used to follow a planted symlink, writing the JSON into (and
    chmod-ing) whatever it pointed at."""

    stage = tmp_path / "tok"
    for sub in ("home", "lane"):
        (stage / sub).mkdir(parents=True)
    victim_file = tmp_path / "victim.txt"
    victim_file.write_text("precious host content\n")
    victim_file.chmod(0o600)
    victim_dir = tmp_path / "victim-dir"
    victim_dir.mkdir()
    (victim_dir / "keep.txt").write_text("x")
    victim_dir.chmod(0o750)
    if planted == "file-symlink":
        cfg = stage / "cfg"
        cfg.mkdir()
        (cfg / "settings.json").symlink_to(victim_file)
    elif planted == "dir-symlink":
        cfg = stage / "cfg"
        cfg.symlink_to(victim_dir)
    else:
        (stage / "cfgs").symlink_to(victim_dir)
        cfg = stage / "cfgs" / "current"
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    with pytest.raises(runtime.SessionLaunchError, match="symlink"):
        runtime.write_cfg(cfg, POLICY, settings=settings, stage=stage)
    assert victim_file.read_text() == "precious host content\n"
    assert stat.S_IMODE(victim_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(victim_dir.stat().st_mode) == 0o750
    assert sorted(p.name for p in victim_dir.iterdir()) == ["keep.txt"]


@pytest.mark.parametrize("where", ["lane/cfg", "lane", "home/cfg", "home"])
def test_write_cfg_refuses_a_place_the_team_can_write_before_writing_anything(tmp_path, where):
    stage = tmp_path / "tok"
    for sub in ("home", "lane"):
        (stage / sub).mkdir(parents=True)
    target = stage / where

    def snapshot():  # every path and its mode, compared with itself: independent of the umask
        return sorted(
            (str(p.relative_to(stage)), stat.S_IMODE(p.lstat().st_mode))
            for p in (stage, *stage.rglob("*"))
        )

    before = snapshot()
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    with pytest.raises(runtime.SessionLaunchError, match="team can write"):
        runtime.write_cfg(target, POLICY, settings=settings, stage=stage)
    assert snapshot() == before  # nothing written and nothing chmod-ed


def test_write_cfg_never_writes_through_an_existing_hard_link(tmp_path):
    stage = tmp_path / "tok"
    for sub in ("home", "lane"):
        (stage / sub).mkdir(parents=True)
    evil = stage / "lane" / "evil.json"
    evil.write_text("team content\n")
    cfg = stage / "cfg"
    cfg.mkdir()
    os.link(evil, cfg / "settings.json")  # a host mistake left a hard link behind
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    written = runtime.write_cfg(cfg, POLICY, settings=settings, stage=stage)
    assert evil.read_text() == "team content\n"  # the lane name still holds its own inode
    assert written["settings.json"].stat().st_nlink == 1
    assert json.loads(written["settings.json"].read_text()) == settings


def test_write_cfg_leaves_read_only_files_in_a_read_only_directory(tmp_path):
    for sub in ("home", "lane"):
        (tmp_path / sub).mkdir()
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    written = runtime.write_cfg(tmp_path / "cfg", POLICY, settings=settings, stage=tmp_path)
    assert set(written) == {"agents.json", "settings.json"}
    assert stat.S_IMODE((tmp_path / "cfg").stat().st_mode) == 0o555
    for path in written.values():
        assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert json.loads(written["settings.json"].read_text()) == settings
    # Re-provisioning rewrites in place and leaves the same modes.
    again = runtime.write_cfg(tmp_path / "cfg", POLICY, settings=settings, stage=tmp_path)
    assert again == written
    assert stat.S_IMODE((tmp_path / "cfg").stat().st_mode) == 0o555


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("no-home", "home is not a real directory"),
        ("no-lane", "lane is not a real directory"),
        ("home-is-a-symlink", "home is not a real directory"),
        ("lane-is-a-file", "lane is not a real directory"),
        ("cfg-outside-the-stage", "must lie inside the stage"),
        ("cfg-is-the-stage", "must lie inside the stage"),
    ],
)
def test_write_cfg_requires_the_jail_stage_layout(tmp_path, case, reason):
    """Re-review 3, nit 2: ``stage`` is the team's JailSpec.stage. A wrong one would aim the
    pre-write overlap check at the wrong HOME and lane, so its layout is checked first."""

    stage = tmp_path / "tok"
    stage.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if case != "no-home":
        if case == "home-is-a-symlink":
            (stage / "home").symlink_to(elsewhere)
        else:
            (stage / "home").mkdir()
    if case == "lane-is-a-file":
        (stage / "lane").write_text("")
    elif case != "no-lane":
        (stage / "lane").mkdir()
    directory = {"cfg-outside-the-stage": tmp_path / "cfg", "cfg-is-the-stage": stage}.get(
        case, stage / "cfg"
    )
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    with pytest.raises(runtime.SessionLaunchError, match=reason):
        runtime.write_cfg(directory, POLICY, settings=settings, stage=stage)
    assert not (stage / "cfg").exists() and not (tmp_path / "cfg").exists()


def test_write_cfg_removes_leftover_partials_and_never_reuses_their_names(tmp_path):
    """Re-review 3, nit 3: a partial left by an interrupted run, under a pid that is now reused,
    used to fail the next write with FileExistsError and leave the directory 0755."""

    for sub in ("home", "lane"):
        (tmp_path / sub).mkdir()
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    cfg = tmp_path / "cfg"
    runtime.write_cfg(cfg, POLICY, settings=settings, stage=tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious\n")
    cfg.chmod(0o755)
    (cfg / f".settings.json.{os.getpid()}.partial").write_text("half a write")  # the old naming
    (cfg / f".agents.json.{os.getpid()}.0123456789abcdef.partial").symlink_to(victim)
    cfg.chmod(0o555)
    written = runtime.write_cfg(cfg, POLICY, settings=settings, stage=tmp_path)
    assert sorted(p.name for p in cfg.iterdir()) == ["agents.json", "settings.json"]
    assert victim.read_text() == "precious\n"  # the leftover link was removed, not followed
    assert json.loads(written["settings.json"].read_text()) == settings
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o555


def test_write_cfg_leaves_the_directory_read_only_when_a_write_fails(tmp_path):
    for sub in ("home", "lane"):
        (tmp_path / sub).mkdir()
    settings = runtime.settings_json(writable=["/work/lane"], deny_read=[])
    cfg = tmp_path / "cfg"
    runtime.write_cfg(cfg, POLICY, settings=settings, stage=tmp_path)
    cfg.chmod(0o755)
    (cfg / ".settings.json.1.partial").mkdir()  # a leftover that cannot be unlinked
    cfg.chmod(0o555)
    with pytest.raises(OSError):
        runtime.write_cfg(cfg, POLICY, settings=settings, stage=tmp_path)
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o555  # restored in the finally, fail closed
    assert not [p for p in cfg.iterdir() if p.name.startswith(".") and p.is_file()]


def test_uuid_helper_mints_canonical_session_ids():
    sid = runtime.new_session_id()
    assert str(uuid.UUID(sid)) == sid
