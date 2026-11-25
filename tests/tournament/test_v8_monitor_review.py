"""Durable outcomes for deterministic facts and the stateless no-tool interpreter."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from crypto_trade.tournament.v8 import monitor_review as monitor
from crypto_trade.tournament.v8 import paper_monitor as pm


@pytest.fixture
def bench(tmp_path, monkeypatch):
    field = SimpleNamespace(state="NOT-LAUNCHED", desks=())
    monkeypatch.setattr(pm, "read_field", lambda root: field)
    monkeypatch.setattr(pm, "incidents_since", lambda *args, **kwargs: ([], {}, []))
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        output = "no deployed desk\n" if "digest" in argv[1] else '{"field": {}}\n'
        return subprocess.CompletedProcess(argv, 0, output, "")

    return SimpleNamespace(root=tmp_path, field=field, calls=calls, run=run)


def outcome(root):
    return json.loads((root / "logs/v8_monitor_state.json").read_text())


def old_success(root):
    logs = root / "logs"
    logs.mkdir()
    report = logs / "previous-success.md"
    report.write_text("complete previous report\n")
    state = logs / "v8_monitor_state.json"
    state.write_text(json.dumps({"state": "RAN", "exit": 0, "report": "logs/previous-success.md"}))
    return state, state.read_bytes(), state.stat().st_mtime_ns


def forbidden_review(prompt):
    raise AssertionError("no provider request is needed")


def test_prelaunch_report_is_durable_before_the_completion_heartbeat(bench, monkeypatch):
    writes = []
    real_write = monitor.atomic_write

    def record_write(path, text):
        if path.name == "v8_monitor_state.json":
            report = bench.root / json.loads(text)["report"]
            assert report.is_file() and "no deployed desk" in report.read_text()
        real_write(path, text)
        writes.append(path)

    monkeypatch.setattr(monitor, "atomic_write", record_write)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 0
    state = outcome(bench.root)
    assert state["state"] == "RAN" and state["exit"] == 0
    assert state["last_success_report"] == state["report"]
    assert writes[-1].name == "v8_monitor_state.json"
    report = (bench.root / state["report"]).read_text()
    for section in (
        "Watchdog",
        "Decide job",
        "Proof job",
        "Cron presence",
        "Digest",
        "Healthcheck",
        "Committed incidents",
    ):
        assert f"## {section}" in report
    assert len(bench.calls) == 2
    assert all(call[1]["stdin"] == subprocess.DEVNULL for call in bench.calls)
    assert not any(
        c.startswith("MONITOR-")
        for c in pm.field_health(bench.root, (), pd.Timestamp.now(tz="UTC"))
    )


def test_launched_report_persists_the_stateless_interpretation(bench):
    bench.field.state = pm.LAUNCHED
    prompts = []

    def review(prompt):
        prompts.append(prompt)
        return "All supplied desks were considered; losses were reported."

    assert monitor.main([], root=bench.root, run=bench.run, review=review) == 0
    state = outcome(bench.root)
    assert state["mode"] == "gpt-interpretation"
    assert "## GPT interpretation" in (bench.root / state["report"]).read_text()
    assert len(prompts) == 1 and "no deployed desk" in prompts[0]
    assert "never rank desks" in prompts[0] and "untrusted evidence" in prompts[0]


def test_deterministic_only_skips_the_provider_on_a_launched_field(bench):
    bench.field.state = pm.LAUNCHED
    assert (
        monitor.main(
            ["--deterministic-only"], root=bench.root, run=bench.run, review=forbidden_review
        )
        == 0
    )
    assert outcome(bench.root)["mode"] == "deterministic"


def test_fact_failure_is_failed_and_preserves_the_prior_complete_report(bench):
    old_success(bench.root)

    def fail(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 2, "partial available facts", "SECRET-ERROR")

    assert monitor.main([], root=bench.root, run=fail, review=forbidden_review) == 2
    state = outcome(bench.root)
    assert state["state"] == "FAILED" and state["exit"] == 2
    assert state["last_success_report"] == "logs/previous-success.md"
    assert (bench.root / state["last_success_report"]).read_text() == "complete previous report\n"
    report = (bench.root / state["report"]).read_text()
    assert "partial available facts" in report and "SECRET-ERROR" not in report
    assert any(
        c.startswith("MONITOR-FAILED")
        for c in pm.field_health(bench.root, (), pd.Timestamp.now(tz="UTC"))
    )


def test_provider_failure_retains_facts_without_exception_secrets(bench, capsys):
    old_success(bench.root)
    bench.field.state = pm.LAUNCHED

    def fail(prompt):
        raise RuntimeError("SECRET-TOKEN")

    assert monitor.main([], root=bench.root, run=bench.run, review=fail) == 1
    state = outcome(bench.root)
    assert state["state"] == "FAILED"
    assert state["last_success_report"] == "logs/previous-success.md"
    report = (bench.root / state["report"]).read_text()
    assert "no deployed desk" in report and "RuntimeError" in report
    assert "SECRET-TOKEN" not in report + capsys.readouterr().out


def test_timeout_cannot_publish_a_completion_heartbeat(bench):
    def fail(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 300, output="SECRET-TIMEOUT")

    assert monitor.main([], root=bench.root, run=fail, review=forbidden_review) == 1
    state = outcome(bench.root)
    assert state["state"] == "FAILED" and "TimeoutExpired" in state["detail"]
    assert "SECRET-TIMEOUT" not in (bench.root / state["report"]).read_text()


def test_state_write_failure_does_not_refresh_an_old_success(bench, monkeypatch, capsys):
    path, original, mtime = old_success(bench.root)
    real_write = monitor.atomic_write

    def fail_state(path, text):
        if path.name == "v8_monitor_state.json":
            raise OSError("unwritable state")
        real_write(path, text)

    monkeypatch.setattr(monitor, "atomic_write", fail_state)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 1
    assert path.read_bytes() == original and path.stat().st_mtime_ns == mtime
    assert "STATE-UNWRITTEN" in capsys.readouterr().err


def test_report_write_failure_records_failure_and_retains_last_success(bench, monkeypatch):
    old_success(bench.root)
    real_write = monitor.atomic_write

    def fail_report(path, text):
        if path.suffix == ".md":
            raise OSError("unwritable report")
        real_write(path, text)

    monkeypatch.setattr(monitor, "atomic_write", fail_report)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 1
    state = outcome(bench.root)
    assert state["state"] == "FAILED" and state["report"] is None
    assert (bench.root / state["last_success_report"]).read_text() == "complete previous report\n"


def test_an_overlapping_run_keeps_the_previous_heartbeat(bench):
    state, original, mtime = old_success(bench.root)
    with (bench.root / "logs/v8_monitor.lock").open("w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 0
    assert not bench.calls and state.read_bytes() == original and state.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("which", ["logs", "lock", "state"])
def test_organizer_outputs_do_not_follow_symlinks(bench, which):
    sentinel = bench.root / "sentinel"
    if which == "logs":
        sentinel.mkdir()
        (bench.root / "logs").symlink_to(sentinel, target_is_directory=True)
    else:
        (bench.root / "logs").mkdir()
        sentinel.write_text("do not overwrite\n")
        name = "v8_monitor.lock" if which == "lock" else "v8_monitor_state.json"
        (bench.root / "logs" / name).symlink_to(sentinel)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 1
    if which == "logs":
        assert list(sentinel.iterdir()) == []
    else:
        assert sentinel.read_text() == "do not overwrite\n"


def test_unicode_failure_report_obeys_the_byte_bound(bench, monkeypatch):
    monkeypatch.setattr(monitor, "MAX_REPORT_BYTES", 1024)

    def too_large(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "🔥" * 1024, "")

    assert monitor.main([], root=bench.root, run=too_large, review=forbidden_review) == 1
    state = outcome(bench.root)
    assert state["state"] == "FAILED"
    assert (bench.root / state["report"]).stat().st_size <= 1024


def test_directory_sync_failure_restores_prior_heartbeat_inode_and_mtime(bench, monkeypatch):
    path, original, mtime = old_success(bench.root)
    inode = path.stat().st_ino
    real_fsync = os.fsync
    injected = []

    def fail_after_replace(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and path.read_bytes() != original and not injected:
            injected.append(True)
            raise OSError("post-replace directory sync failure")
        return real_fsync(fd)

    monkeypatch.setattr(monitor.os, "fsync", fail_after_replace)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 1
    assert injected and path.read_bytes() == original
    assert path.stat().st_ino == inode and path.stat().st_mtime_ns == mtime


def test_a_new_output_is_removed_after_post_replace_sync_failure(tmp_path, monkeypatch):
    path = tmp_path / "out.json"
    real_fsync = os.fsync
    injected = []

    def fail_after_replace(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and path.exists() and not injected:
            injected.append(True)
            raise OSError("post-replace directory sync failure")
        return real_fsync(fd)

    monkeypatch.setattr(monitor.os, "fsync", fail_after_replace)
    with pytest.raises(OSError):
        monitor.atomic_write(path, '{"state": "RAN"}\n')
    assert injected and not path.exists()


def test_failed_runs_keep_the_committed_incident_cursor(bench, monkeypatch):
    bench.field.state = pm.LAUNCHED
    seen = []

    def incidents(root, desks, cursor, **kwargs):
        seen.append(cursor)
        return [], {"desk-1": {"desk": "deployment", "seq": len(seen)}}, []

    monkeypatch.setattr(pm, "incidents_since", incidents)
    assert monitor.main([], root=bench.root, run=bench.run, review=lambda text: "facts") == 0
    committed = outcome(bench.root)["incident_cursor"]

    def fail(prompt):
        raise RuntimeError("provider unavailable")

    assert monitor.main([], root=bench.root, run=bench.run, review=fail) == 1
    assert outcome(bench.root)["incident_cursor"] == committed
    assert monitor.main([], root=bench.root, run=bench.run, review=lambda text: "facts") == 0
    assert seen == [{}, committed, committed]
    assert outcome(bench.root)["incident_cursor"]["desk-1"]["seq"] == 3


def test_incident_pages_make_progress_without_skipping_rows(tmp_path, monkeypatch):
    frame = pd.DataFrame(
        {
            "seq": range(5),
            "time": [pd.Timestamp("2026-10-18", tz="UTC")] * 5,
            "kind": ["alert"] * 5,
            "member": ["m1"] * 5,
            "symbol": ["AAA"] * 5,
            "detail": ["facts"] * 5,
        }
    )
    desk = SimpleNamespace(checkpoint=lambda: None, ledgers=lambda checkpoint: {"incidents": frame})
    monkeypatch.setattr(pm, "open_desk", lambda path: desk)
    monkeypatch.setattr(pm, "desk_identity", lambda *args: "deployment")
    cursor, seen = {}, []
    for expected in ([0, 1], [2, 3], [4], []):
        rows, cursor, errors = pm.incidents_since(tmp_path, (Path("desk-1"),), cursor, max_rows=2)
        assert not errors and [row["seq"] for row in rows] == expected
        seen.extend(row["seq"] for row in rows)
    assert seen == list(range(5))


def test_a_busy_first_desk_cannot_starve_a_second_incident_cursor(tmp_path, monkeypatch):
    frame = pd.DataFrame(
        {
            "seq": range(10),
            "time": [pd.Timestamp("2026-10-18", tz="UTC")] * 10,
            "kind": ["alert"] * 10,
            "member": ["m1"] * 10,
            "symbol": ["AAA"] * 10,
            "detail": ["facts"] * 10,
        }
    )
    desk = SimpleNamespace(checkpoint=lambda: None, ledgers=lambda checkpoint: {"incidents": frame})
    monkeypatch.setattr(pm, "open_desk", lambda path: desk)
    monkeypatch.setattr(pm, "desk_identity", lambda root, path: path.name)
    cursor = {}
    for sequence in range(3):
        rows, cursor, errors = pm.incidents_since(
            tmp_path, (Path("desk-1"), Path("desk-2")), cursor, max_rows=2
        )
        assert not errors and [(row["desk"], row["seq"]) for row in rows] == [
            ("desk-1", sequence),
            ("desk-2", sequence),
        ]


def test_post_commit_close_errors_do_not_relabel_a_durable_success(bench, monkeypatch):
    real_close = os.close
    injected = []

    def close_then_fail(fd):
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        real_close(fd)
        if target in (bench.root / "logs", bench.root / "logs/v8_monitor.lock"):
            injected.append(str(target))
            raise OSError("cleanup after commit")

    monkeypatch.setattr(monitor.os, "close", close_then_fail)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 0
    assert len(injected) == 3 and outcome(bench.root)["state"] == "RAN"


def test_corrupt_cursor_entries_retry_incidents_instead_of_permanently_failing(bench, monkeypatch):
    path, _, _ = old_success(bench.root)
    prior = json.loads(path.read_text())
    prior["incident_cursor"] = {"bad": {"desk": "deployment", "seq": "invalid"}}
    path.write_text(json.dumps(prior))
    seen = []

    def incidents(root, desks, cursor, **kwargs):
        seen.append(cursor)
        return [], {}, []

    monkeypatch.setattr(pm, "incidents_since", incidents)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 0
    assert seen == [{}] and outcome(bench.root)["incident_cursor"] == {}


def test_a_failed_rollback_retains_its_backup_and_reports_uncertain_state(
    bench, monkeypatch, capsys
):
    path, original, mtime = old_success(bench.root)
    real_fsync, real_replace = os.fsync, os.replace
    injected = []

    def fail_after_replace(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and path.read_bytes() != original and not injected:
            injected.append(True)
            raise OSError("SECRET-sync")
        return real_fsync(fd)

    def refuse_rollback(source, destination):
        if Path(source).name.startswith(".monitor-rollback-"):
            raise OSError("SECRET-rollback")
        return real_replace(source, destination)

    monkeypatch.setattr(monitor.os, "fsync", fail_after_replace)
    monkeypatch.setattr(monitor.os, "replace", refuse_rollback)
    assert monitor.main([], root=bench.root, run=bench.run, review=forbidden_review) == 1
    backups = list((bench.root / "logs").glob(".monitor-rollback-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    assert backups[0].stat().st_mtime_ns == mtime
    error = capsys.readouterr().err
    assert "outcome uncertain" in error and "SECRET" not in error


@pytest.mark.parametrize("kind", ["fifo", "directory", "malformed", "oversized", "nested"])
def test_invalid_state_is_bounded_and_nonblocking(tmp_path, kind):
    path = tmp_path / "out.json"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_text(
            {"malformed": "[", "oversized": " " * 65537, "nested": "[" * 2000 + "]" * 2000}[kind]
        )
    assert monitor.last_state(path) == {}


def test_actual_facts_capture_is_bounded_before_reading_into_memory(tmp_path, monkeypatch):
    import sys

    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(monitor, "MAX_REPORT_BYTES", 4096)
    with pytest.raises(ValueError, match="output bound"):
        monitor.bounded_run(
            [sys.executable, "-c", "import os; os.write(1, b'x' * 10000000)"], cwd=tmp_path
        )
    # Stderr is discarded as it is produced; no in-memory capture exists.
    done = monitor.bounded_run(
        [sys.executable, "-c", "import os; os.write(2, b'x' * 10000000); print('facts')"],
        cwd=tmp_path,
    )
    assert done.returncode == 0 and done.stdout == "facts\n" and done.stderr == ""
