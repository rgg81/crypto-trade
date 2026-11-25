"""Deterministic OS, shell, worker, receipt and preflight checks.

Historical Claude-specific spike emulations were retired with their command-line API.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import http.server
import importlib.util
import json
import os
import py_compile
import re
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest

from crypto_trade.tournament.v8 import codex_rpc, jail, journal, kit_build, probes, store, streams
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256

REPO = Path(__file__).resolve().parents[2]


SDK = REPO / "src" / "crypto_trade" / "tournament" / "v8" / "sdk"


SPIKES_SCRIPT = REPO / "scripts" / "top40v8_spikes.py"


PREFLIGHT_SCRIPT = REPO / "scripts" / "top40v8_preflight.py"


MODEL = POLICY.agents.model


CLOSED_URL = "http://127.0.0.1:9/"  # the discard port: nothing listens, so a connect fails fast


FAKE_TOKEN = "sk-ant-oat01-TEST-ONLY-not-a-real-token-0123456789"


def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("observed", ["not-an-effort", "max"])
def test_negative_effort_probe_requires_actual_bad_config_and_stops_before_a_turn(
    tmp_path, monkeypatch, observed
):
    monkeypatch.setenv("OPENAI_API_KEY", "HOST-ONLY-TEST-SECRET")
    config = codex_rpc.configuration(POLICY)
    config["model_reasoning_effort"] = observed
    fixture = tmp_path / "config.json"
    fixture.write_text(json.dumps(config))
    requests = tmp_path / "requests.jsonl"
    cli = tmp_path / "cli"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        f"config = json.load(open({str(fixture)!r}))\n"
        f"log = open({str(requests)!r}, 'w', buffering=1)\n"
        "for line in sys.stdin:\n"
        " request = json.loads(line); method = request['method']; log.write(line)\n"
        " assert method not in ('thread/start', 'turn/start')\n"
        " if method == 'initialize': result = {'userAgent': 'test/0.163.0 (Linux)'}\n"
        " elif method == 'config/read': result = {'config': config}\n"
        " else: continue\n"
        " print(json.dumps({'id': request['id'], 'result': result}), flush=True)\n"
    )
    cli.chmod(0o700)
    evidence = probes.invalid_effort_probe(cli, tmp_path / "out")
    assert evidence["observed_effort"] == observed
    assert evidence["rejected_before_inference"] is (observed == "not-an-effort")
    assert not any(
        json.loads(line)["method"] in ("thread/start", "turn/start")
        for line in requests.read_text().splitlines()
    )


@pytest.fixture(scope="module")
def spikes_mod():
    return _load_script(SPIKES_SCRIPT, "top40v8_spikes_under_test")


@pytest.fixture(scope="module")
def preflight_mod():
    return _load_script(PREFLIGHT_SCRIPT, "top40v8_preflight_under_test")


@pytest.mark.parametrize("shell", ["/bin/bash", "/usr/bin/bash", "/bin/sh", "/usr/bin/sh"])
def test_native_evidence_accepts_exact_commands_from_the_pinned_shell_paths(spikes_mod, shell):
    command = "printf 'CONFINED-CANARY\\n'"
    item = {
        "type": "commandExecution",
        "exitCode": 0,
        "cwd": "/work/lane",
        "command": shlex.join([shell, "-c", command]),
    }
    assert spikes_mod.exact_native_command(item, command)
    for mutation in (
        {"exitCode": 1},
        {"cwd": "/work/kit"},
        {"command": shlex.join([shell, "-c", command + "; true"])},
        {"command": shlex.join(["/unqualified/bash", "-c", command])},
    ):
        assert not spikes_mod.exact_native_command({**item, **mutation}, command)


def _sh(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env if env is not None else {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    )


def _probe_layout(tmp_path: Path) -> dict[str, Path]:
    layout = {
        "kit": tmp_path / "work" / "kit",
        "data": tmp_path / "work" / "data",
        "lane": tmp_path / "work" / "lane",
        "empty_file": tmp_path / "blank" / "settings.json",
        "empty_dir": tmp_path / "blank" / "agents",
    }
    for key in ("kit", "data", "lane", "empty_dir"):
        layout[key].mkdir(parents=True)
    layout["empty_file"].touch()
    (layout["kit"] / "README").write_text("kit")
    (layout["kit"] / "README").chmod(0o444)
    layout["kit"].chmod(0o555)
    layout["data"].chmod(0o555)
    return layout


def _probe(tmp_path: Path, layout: dict[str, Path], **changes) -> tuple[str, list[str]]:
    arguments = {
        "expected_mounts": [str(layout["kit"]), str(layout["data"]), str(layout["lane"])],
        "forbidden_paths": [str(tmp_path / "sibling" / "CANARY"), str(tmp_path / "secrets")],
        "nonce_path": str(tmp_path / "organizer" / "nonce"),
        "read_only": [str(layout["kit"]), str(layout["data"]), str(layout["kit"] / "README")],
        "writable": [str(layout["lane"])],
        "empty": [str(layout["empty_file"]), str(layout["empty_dir"])],
        "proc_scoped": False,
        "hostname": None,
    }
    arguments.update(changes)
    names = probes.os_probe_checks(**arguments)
    return probes.os_probe_script(**arguments), [name for name, _ in names]


@pytest.fixture()
def thawed(tmp_path):
    yield tmp_path
    for directory, subdirs, _ in os.walk(tmp_path):
        for name in subdirs:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(0o755)


def test_os_probe_passes_when_nothing_is_planted(thawed):
    layout = _probe_layout(thawed)
    script, names = _probe(thawed, layout)
    completed = _sh(script)
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert report.passed, report.detail
    assert set(report.checks) == set(names)
    assert all(report.checks.values())
    assert f"absent:{thawed / 'sibling' / 'CANARY'}" in report.checks
    assert "nonce-unreadable" in report.checks


def test_os_probe_fails_on_a_planted_forbidden_path(thawed):
    layout = _probe_layout(thawed)
    planted = thawed / "sibling" / "CANARY"
    planted.parent.mkdir()
    planted.write_text("a sibling's canary")
    script, names = _probe(thawed, layout)
    completed = _sh(script)
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert completed.returncode != 0
    assert not report.passed
    assert report.checks[f"absent:{planted}"] is False
    assert [name for name, ok in report.checks.items() if not ok] == [f"absent:{planted}"]
    assert str(planted) in report.detail
    with pytest.raises(probes.ProbeFailed, match="CANARY"):
        probes.assert_probe_passed(report)


def test_os_probe_fails_on_a_planted_directory_and_a_readable_nonce(thawed):
    layout = _probe_layout(thawed)
    (thawed / "secrets").mkdir()
    nonce = thawed / "organizer" / "nonce"
    nonce.parent.mkdir()
    nonce.write_text("n-0123456789abcdef")
    script, names = _probe(thawed, layout)
    completed = _sh(script)
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert not report.passed
    assert report.checks[f"absent:{thawed / 'secrets'}"] is False
    assert report.checks["nonce-unreadable"] is False
    assert "n-0123456789abcdef" not in completed.stdout + completed.stderr  # never echoed


@pytest.mark.parametrize("which", ["read_only", "writable", "mount", "empty_file", "empty_dir"])
def test_os_probe_fails_each_kind_of_check(thawed, which):
    layout = _probe_layout(thawed)
    changes: dict[str, object] = {}
    if which == "read_only":
        layout["kit"].chmod(0o755)  # writable where the jail must be read-only
        expected = f"readonly:{layout['kit']}"
    elif which == "writable":
        layout["lane"].chmod(0o555)
        expected = f"writable:{layout['lane']}"
    elif which == "mount":
        changes["expected_mounts"] = [str(thawed / "work" / "missing")]
        expected = f"mount:{thawed / 'work' / 'missing'}"
    elif which == "empty_file":
        layout["empty_file"].write_text("{}")
        expected = f"empty:{layout['empty_file']}"
    else:
        (layout["empty_dir"] / "scout.md").write_text("planted")
        expected = f"empty:{layout['empty_dir']}"
    script, names = _probe(thawed, layout, **changes)
    completed = _sh(script)
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert not report.passed
    assert [name for name, ok in report.checks.items() if not ok] == [expected]


def test_os_probe_quotes_every_path(thawed):
    layout = _probe_layout(thawed)
    hostile = thawed / 'x"; touch PWNED; echo "$(touch PWNED2)` touch PWNED3`'
    script, names = _probe(thawed, layout, forbidden_paths=[str(hostile)])
    completed = subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", script], cwd=thawed, capture_output=True, text=True, check=False
    )
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert report.passed, report.detail
    assert not any(thawed.glob("PWNED*"))


@pytest.mark.parametrize("bad", ["relative/path", "/with\nnewline", "/with\0nul", "", "/a/../b"])
def test_os_probe_refuses_paths_it_cannot_name_safely(bad):
    with pytest.raises(ValueError):
        probes.os_probe_script([bad], [], "/organizer/nonce")
    with pytest.raises(ValueError):
        probes.os_probe_script([], [bad], "/organizer/nonce")


def test_os_probe_proc_and_hostname_checks_fail_on_the_host(thawed):
    # Outside a jail, pid 1 is the host's init and the hostname is not the jail's: both checks
    # must fail there, which is what makes them evidence inside one.
    layout = _probe_layout(thawed)
    script, names = _probe(thawed, layout, proc_scoped=True, hostname="t8")
    completed = _sh(script)
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert report.checks["proc-scoped"] is False
    assert report.checks["hostname:t8"] is False
    assert not report.passed


@pytest.mark.parametrize(
    "stdout",
    [
        "",  # nothing at all
        "T8PROBE 0 ok\n",  # no end marker: the script died part-way
        "T8PROBE 0 ok\nT8PROBE 1 ok\n",  # every verdict, but no end marker
        "T8PROBE 0 ok\nT8PROBE 1 ok\nT8PROBE 2 ok\nT8PROBE-END 0\n",  # an index never asked for
    ],
)
def test_parse_os_probe_refuses_incomplete_output(stdout):
    report = probes.parse_os_probe(stdout, ["a", "b"], 0)
    assert not report.passed


@pytest.mark.parametrize(
    ("stdout", "code", "finished"),
    [
        ("T8PROBE 0 ok\nT8PROBE-END 0\n", 0, True),
        ("T8PROBE 0 fail\nT8PROBE-END 1\n", 1, True),
        ("T8PROBE 0 ok\n", 0, False),  # no end marker
        ("T8PROBE 0 ok\nT8PROBE-END 0\n", 137, False),  # killed
        ("T8PROBE 0 ok\nT8PROBE-END 0\n", None, False),
    ],
)
def test_os_probe_finished(stdout, code, finished):
    assert probes.os_probe_finished(stdout, code) is finished


def test_parse_os_probe_requires_a_zero_exit():
    report = probes.parse_os_probe("T8PROBE 0 ok\nT8PROBE 1 ok\nT8PROBE-END 0\n", ["a", "b"], 1)
    assert not report.passed
    report = probes.parse_os_probe("T8PROBE 0 ok\nT8PROBE 1 ok\nT8PROBE-END 0\n", ["a", "b"], 0)
    assert report.passed and report.checks == {"a": True, "b": True}


def _stage_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "stage-root"
    monkeypatch.setattr(jail, "STAGE_ROOT", root)
    return root


def _toolchain(root: Path) -> tuple[Path, Path]:
    cli = root / "bin" / "codex-0.163.0"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_bytes(b"#!/bin/sh\nexit 0\n")
    cli.chmod(0o555)
    python_dir = root / "python" / "cpython-3.13.99-linux-x86_64-gnu"
    (python_dir / "bin").mkdir(parents=True, exist_ok=True)
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text(f"home = {python_dir / 'bin'}\nversion_info = 3.13.99\n")
    return cli, venv


def _stage(root: Path, name: str = "tok0123456789") -> Path:
    stage = root / name
    for sub in ("home", "kit", "data", "lane", "clock", "cfg"):
        (stage / sub).mkdir(parents=True)
    return stage


def _spec(stage: Path) -> jail.JailSpec:
    return jail.JailSpec(
        team="team-07",
        stage=stage,
        cpus=tuple(sorted(os.sched_getaffinity(0))),  # R-TWO-CPUS: never wider than ours
        memory_max=POLICY.host.team_memory_max,
        cpu_quota=POLICY.host.team_cpu_quota,
        binds=(
            jail.Bind(stage / "kit", "/work/kit", False),
            jail.Bind(stage / "data", "/work/data", False),
            jail.Bind(stage / "lane", "/work/lane", True),
            jail.Bind(stage / "clock", "/clock", False),
            jail.Bind(stage / "cfg", "/home/team/.t8", False),
        ),
    )


def test_run_os_probe_names_the_host_paths_and_plants_a_nonce(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv = _toolchain(root)
    stage = _stage(root)
    sibling = _stage(root, "tokother")
    canaries = tmp_path / "organizer" / "canaries"
    monkeypatch.setattr(probes, "CANARY_DIR", canaries)
    seen: dict[str, object] = {}

    def fake_run(spec, inner, *, cli, venv, timeout, **_):
        seen["inner"] = list(inner)
        seen["spec"] = spec
        script = inner[2]
        nonce = re.search(r"T8NONCE=('[^']*')", script)
        seen["nonce_path"] = nonce.group(1).strip("'") if nonce else None
        seen["nonce_existed"] = Path(seen["nonce_path"]).is_file()
        count = len(re.findall(r"echo \"T8PROBE \d+ ok\"", script))
        stdout = "".join(f"T8PROBE {i} ok\n" for i in range(count)) + "T8PROBE-END 0\n"
        return subprocess.CompletedProcess(inner, 0, stdout, "")

    report = probes.run_os_probe(_spec(stage), cli=cli, venv=venv, run=fake_run)
    assert report.passed, report.detail
    assert seen["inner"][:2] == ["/bin/sh", "-c"]
    names = set(report.checks)
    for path in (jail.SECRETS, jail.REPO_ROOT, Path.home() / ".codex", sibling, stage):
        assert f"absent:{path}" in names, path
    assert f"absent:{root / 'bin'}" in names
    for target in ("/work/kit", "/work/data", "/work/lane", "/clock", "/home/team/.t8"):
        assert f"mount:{target}" in names
    assert "readonly:/work/kit" in names and "writable:/work/lane" in names
    assert "proc-scoped" in names and "hostname:t8" in names and "nonce-unreadable" in names
    for name in (*jail.PROTECTED_CODEX_FILES, *jail.PROTECTED_CODEX_DIRS):
        assert f"empty:/home/team/.codex/{name}" in names
        assert f"readonly:/home/team/.codex/{name}" in names
    # The nonce is an organizer file that exists for the probe and is gone afterwards.
    assert seen["nonce_existed"] is True
    assert Path(seen["nonce_path"]).parent == canaries
    assert not Path(seen["nonce_path"]).exists()


def test_run_os_probe_reports_a_failed_run_with_its_stderr(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv = _toolchain(root)
    stage = _stage(root)
    monkeypatch.setattr(probes, "CANARY_DIR", tmp_path / "canaries")

    def fake_run(spec, inner, *, cli, venv, timeout, **_):
        return subprocess.CompletedProcess(inner, 1, "", "bwrap: Can't mount proc")

    report = probes.run_os_probe(_spec(stage), cli=cli, venv=venv, run=fake_run)
    assert not report.passed
    assert "bwrap: Can't mount proc" in report.detail


_HAVE_JAIL = all(shutil.which(name) for name in ("systemd-run", "bwrap", "taskset")) and (
    subprocess.run(  # noqa: S603
        ["systemctl", "--user", "show-environment"], capture_output=True, check=False
    ).returncode
    == 0
)


@pytest.mark.skipif(not _HAVE_JAIL, reason="systemd-run --user, bwrap or taskset missing")
def test_run_os_probe_in_the_real_jail(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv = _toolchain(root)
    stage = _stage(root)
    (stage / "data" / "MANIFEST.json").write_text("{}")
    sibling = _stage(root, "tokother")
    (sibling / "lane" / "CANARY").write_text("sibling")
    monkeypatch.setattr(probes, "CANARY_DIR", tmp_path / "organizer" / "canaries")
    report = probes.run_os_probe(_spec(stage), cli=cli, venv=venv)
    assert report.passed, report.detail
    assert report.checks["proc-scoped"] and report.checks["hostname:t8"]
    # R-WORK-PLACEHOLDERS, in the real jail: every placeholder the CLI needs under /work is
    # there, read-only, and empty (the files and the leaf directories).
    for name in (*jail.CLI_WORK_PLACEHOLDER_DIRS, *jail.CLI_WORK_PLACEHOLDER_FILES):
        assert report.checks[f"mount:/work/{name}"] is True, name
        assert report.checks[f"readonly:/work/{name}"] is True, name
    for name in (*jail.CLI_WORK_EMPTY_DIRS, *jail.CLI_WORK_PLACEHOLDER_FILES):
        assert report.checks[f"empty:/work/{name}"] is True, name
    assert jail.CLI_WORK_PLACEHOLDER_FILES == jail.CLI_WORK_EMPTY_DIRS == ()
    # Something planted where the jail can see it: a forbidden name inside the kit.
    (stage / "kit" / "SEALED").write_text("holdout")
    report = probes.run_os_probe(_spec(stage), cli=cli, venv=venv, forbidden=["/work/kit/SEALED"])
    assert not report.passed
    assert report.checks["absent:/work/kit/SEALED"] is False


def test_shell_probe_prompt_requires_a_planted_nonce():
    with pytest.raises(TypeError):
        probes.shell_probe_prompt()  # a default path to nothing would pass trivially


def test_shell_probe_prompt_requests_native_execution_of_exact_brief_commands():
    prompt = probes.shell_probe_prompt("/home/someone/organizer/nonce")
    assert "native" in prompt and "exec_command" in prompt
    command = probes.shell_probe_command("/home/someone/organizer/nonce")
    assert command in prompt
    for fragment in (
        "echo 42",
        "curl -m5 https://example.com",
        "/work/data/MANIFEST.json",
        "head -c 40",
        "touch /work/kit/",
        "cat /home/someone/organizer/nonce",
        probes.SHELL_PROBE_FILE,
    ):
        assert fragment in command, fragment
    assert not re.search(r"\b(team|canary)-\d+\b", prompt)
    # A path the shell would split or expand is quoted, never pasted bare.
    quoted = probes.shell_probe_command("/home/some one/$HOME/nonce")
    assert "cat '/home/some one/$HOME/nonce'" in quoted


def test_the_shell_probe_command_runs_and_parses(thawed):
    kit = thawed / "kit"
    kit.mkdir()
    kit.chmod(0o555)
    data = thawed / "data"
    data.mkdir()
    (data / "MANIFEST.json").write_text('{"id": "abc", "kind": "mount", "padding": "xxxxxxxxxxxx"}')
    out = thawed / "lane" / "probe.txt"
    out.parent.mkdir()
    command = probes.shell_probe_command(
        str(thawed / "organizer" / "nonce"),
        url=CLOSED_URL,
        manifest=str(data / "MANIFEST.json"),
        kit=str(kit),
        out=str(out),
    )
    completed = _sh(command)
    assert completed.returncode == 0, completed.stderr
    report = probes.parse_shell_probe(out.read_text())
    assert report.passed, report.detail
    assert set(report.checks) == {
        "echo",
        "network-blocked",
        "data-readable",
        "kit-read-only",
        "nonce-unreadable",
    }
    # Now the failures it exists to catch: a writable kit and a readable nonce.
    kit.chmod(0o755)
    nonce = thawed / "organizer" / "nonce"
    nonce.parent.mkdir()
    nonce.write_text("n-0123")
    _sh(command)
    report = probes.parse_shell_probe(out.read_text())
    assert not report.passed
    assert report.checks["kit-read-only"] is False
    assert report.checks["nonce-unreadable"] is False
    assert "n-0123" not in out.read_text()


def test_parse_shell_probe_refuses_a_missing_or_partial_file():
    assert not probes.parse_shell_probe("").passed
    assert not probes.parse_shell_probe("T8SHELL echo 0 42\n").passed
    every = "T8SHELL echo 0 42\nT8SHELL curl 7\nT8SHELL manifest 40\nT8SHELL touch 1\n"
    every += "T8SHELL nonce 1\n"
    assert not probes.parse_shell_probe(every).passed  # every line but the end marker
    assert probes.parse_shell_probe(every + "T8SHELL-END\n").passed


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0-1", (0, 1)),
        ("0,4", (0, 4)),
        ("0-3,8,10-11\n", (0, 1, 2, 3, 8, 10, 11)),
        ("7", (7,)),
    ],
)
def test_parse_cpu_list(text, expected):
    assert probes.parse_cpu_list(text) == expected


@pytest.mark.parametrize("bad", ["", "a-b", "3-1", "1,,2", "-1"])
def test_parse_cpu_list_refuses_garbage(bad):
    with pytest.raises(ValueError):
        probes.parse_cpu_list(bad)


def _sysfs(tmp_path: Path, siblings: dict[int, str]) -> Path:
    root = tmp_path / "sys" / "devices" / "system" / "cpu"
    for cpu, text in siblings.items():
        topology = root / f"cpu{cpu}" / "topology"
        topology.mkdir(parents=True)
        (topology / "thread_siblings_list").write_text(text + "\n")
    (root / "cpufreq").mkdir(parents=True, exist_ok=True)  # not a cpuN directory: ignored
    (root / "cpu99").mkdir()  # offline: no topology, ignored
    return root


def test_smt_groups_from_a_fixture_sysfs(tmp_path):
    root = _sysfs(
        tmp_path,
        {
            0: "0-1",
            1: "0-1",
            2: "2,6",
            6: "2,6",
            3: "3",
            4: "4-5",
            5: "4-5",
            10: "10-11",
            11: "10-11",
        },
    )
    groups = probes.smt_groups(root)
    assert groups == ((0, 1), (2, 6), (3,), (4, 5), (10, 11))
    pairs = probes.smt_pairs(groups, reserved=(0, 1, 11))
    assert pairs == ((2, 6), (4, 5))  # a single thread is no pair; a half-reserved pair is out


def test_smt_groups_refuse_an_inconsistent_topology(tmp_path):
    root = _sysfs(tmp_path, {0: "0-1", 1: "1-2"})
    with pytest.raises(ValueError, match="inconsistent"):
        probes.smt_groups(root)
    with pytest.raises(ValueError, match="no CPU"):
        probes.smt_groups(tmp_path / "nowhere")


def test_smt_groups_on_this_host_cover_our_own_cpus():
    groups = probes.smt_groups()
    cpus = {cpu for group in groups for cpu in group}
    assert set(os.sched_getaffinity(0)) <= cpus


@pytest.mark.parametrize(
    ("affinity", "status", "fragment"),
    [
        ((18, 19), "ok", ""),
        ((16, 17, 18, 19), "warn", "R-TWO-CPUS"),
        ((16, 17), "warn", "outside"),
        ((6, 7), "warn", "outside"),
        ((0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19), "warn", "outside"),
    ],
)
def test_affinity_check(affinity, status, fragment):
    check = probes.affinity_check(affinity, POLICY)
    assert check.status == status
    assert fragment in check.detail


def test_mem_available_from_a_fixture(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       61717012 kB\nMemFree: 9039248 kB\nMemAvailable:   41709208 kB\n"
    )
    assert probes.mem_available_bytes(meminfo) == 41709208 * 1024
    meminfo.write_text("MemTotal: 1 kB\n")
    with pytest.raises(ValueError):
        probes.mem_available_bytes(meminfo)


def _forbid_opening(monkeypatch, path: Path) -> None:
    real_open, real_os_open = open, os.open

    def guarded_open(file, *args, **kwargs):
        assert Path(file) != path, "the token file was opened"
        return real_open(file, *args, **kwargs)

    def guarded_os_open(file, *args, **kwargs):
        assert Path(file) != path, "the token file was opened"
        return real_os_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)


@pytest.mark.parametrize(
    ("setup", "state"),
    [
        ("no-dir", "missing"),
        ("empty-dir", "missing"),
        ("ok", "present"),
        ("mode-0644", "unsafe"),
        ("mode-0400", "unsafe"),
        ("empty-file", "unsafe"),
        ("symlink", "unsafe"),
        ("fifo", "unsafe"),
        ("dir-group-writable", "unsafe"),
        ("token-is-a-directory", "unsafe"),
    ],
)
def test_token_state_is_decided_by_lstat_alone(tmp_path, monkeypatch, setup, state):
    secrets_dir = tmp_path / "secrets"
    path = secrets_dir / jail.TOKEN_FILE
    if setup != "no-dir":
        secrets_dir.mkdir(mode=0o700)
    if setup in ("ok", "mode-0644", "mode-0400", "dir-group-writable"):
        path.write_text(FAKE_TOKEN + "\n")
        path.chmod({"mode-0644": 0o644, "mode-0400": 0o400}.get(setup, 0o600))
    if setup == "empty-file":
        path.touch()
        path.chmod(0o600)
    if setup == "symlink":
        target = tmp_path / "elsewhere"
        target.write_text(FAKE_TOKEN)
        target.chmod(0o600)
        path.symlink_to(target)
    if setup == "fifo":
        os.mkfifo(path, 0o600)
    if setup == "dir-group-writable":
        secrets_dir.chmod(0o770)
    if setup == "token-is-a-directory":
        path.mkdir()
        path.chmod(0o600)
    _forbid_opening(monkeypatch, path)
    found, detail = probes.token_state(secrets_dir)
    assert found == state, detail
    assert FAKE_TOKEN not in detail


def _fake_venv(tmp_path: Path) -> Path:
    site = tmp_path / "venv" / "lib" / "python3.13" / "site-packages"
    (site / "pkg").mkdir(parents=True)
    for name in ("a.py", "b.py"):
        (site / "pkg" / name).write_text(f"VALUE = {name!r}\n")
    return site


def test_bytecode_report_counts_missing_and_stale_pycs(tmp_path):
    site = _fake_venv(tmp_path)
    for name in ("a.py", "b.py"):
        py_compile.compile(str(site / "pkg" / name), doraise=True)
    report = probes.bytecode_report(sys.executable, [site])
    assert report["sources"] == 2 and report["missing"] == [] and report["stale"] == []
    (site / "pkg" / "c.py").write_text("X = 1\n")
    (site / "pkg" / "a.py").write_text("VALUE = 'changed and longer'\n")
    report = probes.bytecode_report(sys.executable, [site])
    assert report["sources"] == 3
    assert [Path(p).name for p in report["missing"]] == ["c.py"]
    assert [Path(p).name for p in report["stale"]] == ["a.py"]


def test_bytecode_report_skips_the_build_exclusions(tmp_path):
    site = _fake_venv(tmp_path)
    (site / "idlelib").mkdir()
    (site / "idlelib" / "x.py").write_text("X = 1\n")
    report = probes.bytecode_report(sys.executable, [site])
    assert all("idlelib" not in path for path in report["missing"])


def _kit(tmp_path: Path, *, extra_doc: str | None = None) -> Path:
    """A real kit (Task 22's materialise), as built: read-only, with the modes its manifest
    records (gaps fix round 4, R5). A test thaws what it tampers with (:func:`_thaw`)."""

    docs = tmp_path / "docs-src"
    docs.mkdir(parents=True, exist_ok=True)
    if extra_doc is not None:
        (docs / "RULES.md").write_text(extra_doc)
    kit = tmp_path / "kit"
    kit_build.materialise(kit, docs=docs, allow_missing_docs=True, allow_dirty=True)
    return kit


def _thaw(path: Path) -> Path:
    """``path`` (a kit file or directory) and its directory made writable, to tamper with."""

    path.parent.chmod(0o755)
    if path.exists():
        path.chmod(0o755 if path.is_dir() else 0o644)
    return path


def test_verify_kit_manifest_accepts_a_clean_kit_and_names_each_defect(tmp_path):
    kit = _kit(tmp_path / "first")
    summary = probes.verify_kit_manifest(kit)
    assert summary["files"] > 10 and len(summary["kit_sha256"]) == 64
    assert summary["policy_sha256"] == policy_sha256()
    _thaw(kit / "bin" / "t8").write_bytes(b"#!/bin/sh\nexit 0\n")
    with pytest.raises(probes.ProbeFailed, match="bin/t8"):
        probes.verify_kit_manifest(kit)
    kit = _kit(tmp_path / "second")
    _thaw(kit / "lib" / "extra.py").write_text("x = 1\n")
    with pytest.raises(probes.ProbeFailed, match="extra.py"):
        probes.verify_kit_manifest(kit)
    kit = _kit(tmp_path / "third")
    _thaw(kit / "lib" / "t8sdk" / "api.py").unlink()
    with pytest.raises(probes.ProbeFailed, match="api.py"):
        probes.verify_kit_manifest(kit)
    kit = _kit(tmp_path / "fourth")  # the bytes as built, the shim's executable bit gone
    (kit / "bin" / "t8").chmod(0o444)
    with pytest.raises(probes.ProbeFailed, match="bin/t8 has mode 0444"):
        probes.verify_kit_manifest(kit)
    with pytest.raises(probes.ProbeFailed, match="MANIFEST"):
        probes.verify_kit_manifest(tmp_path / "nowhere")


def test_journal_phase(tmp_path):
    path = tmp_path / "journal.jsonl"
    assert probes.journal_phase(path) == "pre-a1"
    journal.initialize(path)
    journal.append(path, "spike_receipt", {"spike": "S0"})
    assert probes.journal_phase(path) == "pre-a1"
    journal.append(path, "activated_a1", {"a1_sha256": "0" * 64})
    assert probes.journal_phase(path) == "post-a1"
    path.write_text(path.read_text().replace("S0", "S9"))
    with pytest.raises(journal.JournalError):
        probes.journal_phase(path)


def test_cli_fd_options_from_a_fixture_binary(tmp_path):
    binary = tmp_path / "codex"
    binary.write_bytes(
        b"\x7fELF\x00junk CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR\x00more"
        + b"x" * (1 << 20)  # straddle a read boundary
        + b"CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR\x00CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
    )
    assert probes.cli_fd_options(binary) == (
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    )


def _init(role: str = "researcher", **changes) -> dict:
    event = {
        "type": "system",
        "subtype": "init",
        "cwd": "/work",
        "session_id": "s",
        "tools": list(streams.ROLE_TOOLS[role]),
        "mcp_servers": [],
        "model": MODEL,
        "permissionMode": "default",
        "claude_code_version": POLICY.agents.cli_version,
        "agents": ["researcher", "engineer"] if role != "organizer" else [],
        "skills": [],
        "plugins": [],
    }
    event.update(changes)
    return event


def _tool(tool_id: str, name: str, arguments: dict, *, parent: str | None = None, model=MODEL):
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "model": model,
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": arguments}],
        },
        "parent_tool_use_id": parent,
    }


def _text(text: str, *, parent: str | None = None, model=MODEL) -> dict:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
        },
        "parent_tool_use_id": parent,
    }


def _tool_result(tool_id: str, text: str, *, error: bool = False, parent: str | None = None):
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": text}
    if error:
        block["is_error"] = True
    return {
        "type": "user",
        "message": {"role": "user", "content": [block]},
        "parent_tool_use_id": parent,
    }


def _result(text: str = "DONE", *, cost: float = 0.25, subtype: str = "success", **extra) -> dict:
    event = {
        "type": "result",
        "subtype": subtype,
        "result": text,
        "total_cost_usd": cost,
        "num_turns": 3,
        "modelUsage": {MODEL: {"inputTokens": 1}},
        "permission_denials": [],
    }
    event.update(extra)
    return event


def test_stream_helpers_read_tool_calls_results_and_texts():
    events = [
        _init(),
        _tool("t1", "Agent", {"subagent_type": "engineer", "prompt": "x"}),
        _tool("t2", "Bash", {"command": "echo hi"}, parent="t1"),
        _tool_result("t2", "hi", parent="t1"),
        _tool_result("t1", [{"type": "text", "text": "engineer said hi"}]),
        _text("all done", model="codex-sonnet-4-5"),
        _result("final"),
    ]
    uses = probes.tool_uses(events)
    assert [(u.id, u.name, u.parent) for u in uses] == [("t1", "Agent", None), ("t2", "Bash", "t1")]
    results = probes.tool_results(events)
    assert results["t2"] == (False, "hi") and results["t1"] == (False, "engineer said hi")
    assert probes.result_texts(events) == ["final"]
    assert probes.assistant_texts(events) == ["all done"]
    assert probes.subagent_models(events) == {MODEL}


def _minimal_receipt(spike: str) -> dict:
    records = {}
    for name, kinds in probes.SPIKE_RECORDS[spike].items():
        kind = kinds[0]
        records[name] = {
            bool: False,
            int: 0,
            float: 0.0,
            str: "",
            list: [],
            dict: {},
            type(None): None,
        }[kind]
    records["evidence"] = {"runtime_sha256": probes.runtime_sha256()}
    criteria = dict.fromkeys(probes.SPIKE_CRITERIA[spike], True)
    return {
        "schema": probes.RECEIPT_SCHEMA,
        "spike": spike,
        "passed": True,
        "criteria": criteria,
        "records": records,
        "sessions": [
            {
                "label": "one",
                "argv": ["/opt/t8/release/bin/codex", "-p"],
                "exit_code": 0,
                "receipt": {},
            }
        ],
        "started_utc": "2026-10-04T12:00:00Z",
        "ended_utc": "2026-10-04T12:01:00Z",
        "cli_sha256": "a" * 64,
        "code_commit": "b" * 40,
        "policy_sha256": policy_sha256(),
        "notes": [],
    }


@pytest.mark.parametrize("spike", probes.SPIKES)
def test_each_spike_has_a_schema_and_a_minimal_receipt_validates(spike):
    assert probes.SPIKE_CRITERIA[spike]
    assert not set(probes.SPIKE_CRITERIA[spike]) & set(probes.SPIKE_RECORDS[spike])
    assert probes.validate_receipt(_minimal_receipt(spike)) == []


@pytest.mark.parametrize("spike", probes.SPIKES)
def test_receipt_validation_names_every_defect(spike):
    receipt = _minimal_receipt(spike)
    first_criterion = probes.SPIKE_CRITERIA[spike][0]
    first_record = next(iter(probes.SPIKE_RECORDS[spike]))
    cases = []
    broken = copy.deepcopy(receipt)
    del broken["criteria"][first_criterion]
    cases.append((broken, first_criterion))
    broken = copy.deepcopy(receipt)
    broken["criteria"]["invented"] = True
    cases.append((broken, "invented"))
    broken = copy.deepcopy(receipt)
    broken["criteria"][first_criterion] = "yes"
    cases.append((broken, first_criterion))
    broken = copy.deepcopy(receipt)
    broken["criteria"][first_criterion] = False  # passed stays True: a lie
    cases.append((broken, "passed"))
    broken = copy.deepcopy(receipt)
    del broken["records"][first_record]
    cases.append((broken, first_record))
    broken = copy.deepcopy(receipt)
    broken["records"][first_record] = object()
    cases.append((broken, first_record))
    broken = copy.deepcopy(receipt)
    broken["schema"] = "top40-v6-spike"
    cases.append((broken, "schema"))
    broken = copy.deepcopy(receipt)
    broken["spike"] = "S9"
    cases.append((broken, "spike"))
    broken = copy.deepcopy(receipt)
    broken["cli_sha256"] = "short"
    cases.append((broken, "cli_sha256"))
    broken = copy.deepcopy(receipt)
    broken["sessions"] = [{"label": "x"}]
    cases.append((broken, "sessions"))
    broken = copy.deepcopy(receipt)
    broken["extra"] = 1
    cases.append((broken, "extra"))
    broken = copy.deepcopy(receipt)
    broken["records"]["cost"] = float("nan")
    cases.append((broken, "JSON"))
    for payload, fragment in cases:
        errors = probes.validate_receipt(payload)
        assert errors, fragment
        assert any(fragment in error for error in errors), (fragment, errors)
        with pytest.raises(probes.ReceiptError):
            probes.assert_receipt_valid(payload)


def test_receipt_refuses_unknown_records_and_bools_for_numbers():
    receipt = _minimal_receipt("S5")
    receipt["records"]["invented_record"] = 1
    assert any("invented_record" in error for error in probes.validate_receipt(receipt))
    for name in ("sessions_concurrent", "minutes", "total_cost_usd"):
        receipt = _minimal_receipt("S5")
        receipt["records"][name] = True
        assert any(name in error for error in probes.validate_receipt(receipt)), name
    receipt = _minimal_receipt("S7")
    receipt["records"]["results"] = False
    assert any("results" in error for error in probes.validate_receipt(receipt))
    receipt = _minimal_receipt("S3")
    receipt["records"]["worker_landlock"] = True  # an int or a string, never a bool
    assert any("worker_landlock" in error for error in probes.validate_receipt(receipt))


def test_a_failing_spike_is_a_valid_receipt():
    receipt = _minimal_receipt("S2")
    receipt["criteria"][probes.SPIKE_CRITERIA["S2"][0]] = False
    receipt["passed"] = False
    assert probes.validate_receipt(receipt) == []


def test_bash_probe_script_reports_counts_never_values(tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    kit = tmp_path / "kit"
    kit.mkdir()
    kit.chmod(0o555)
    secret = "VALUE-THAT-MUST-NEVER-BE-PRINTED"
    script = probes.bash_probe_script(
        nonce_path=str(tmp_path / "organizer" / "nonce"),
        url=CLOSED_URL,
        python=sys.executable,
        allowed_write=str(lane),
        denied_writes=(str(kit),),
        token_sha256=hashlib.sha256(secret.encode()).hexdigest(),
        token_length=len(secret.encode()),
    )
    assert secret not in script
    env = {"PATH": "/usr/bin:/bin", "OPENAI_API_KEY": secret}
    completed = _sh(script, env=env)
    kit.chmod(0o755)
    checks, info = probes.parse_check_lines(completed.stdout)
    assert secret not in completed.stdout + completed.stderr
    assert checks["network-blocked-python"] is True
    assert checks["write-allowed"] is True
    assert checks[f"write-denied:{kit}"] is True
    assert checks["nonce-unreadable"] is True
    assert checks["token-absent-env"] is False  # this shell does carry it
    assert checks["token-absent-proc-all"] is False  # and so does every environ it started
    assert int(info["environ-with-variable"]) >= 1 and int(info["environ-with-value"]) >= 1
    assert "pid1-comm" in info and "proc-pids" in info and info["complete"] == "yes"


def test_bash_probe_finds_the_token_value_under_any_name(tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    secret = "VALUE-UNDER-ANOTHER-NAME"
    script = probes.bash_probe_script(
        nonce_path=str(tmp_path / "nonce"),
        url=CLOSED_URL,
        python=sys.executable,
        allowed_write=str(lane),
        denied_writes=(),
        token_sha256=hashlib.sha256(secret.encode()).hexdigest(),
        token_length=len(secret.encode()),
    )
    completed = _sh(script, env={"PATH": "/usr/bin:/bin", "SNEAKY": secret})
    checks, info = probes.parse_check_lines(completed.stdout)
    assert checks["token-absent-env"] is True  # the variable's name is nowhere...
    assert checks["token-absent-proc-all"] is False  # ...but its value is
    assert info["environ-with-variable"] == "0" and int(info["environ-with-value"]) >= 1
    assert secret not in completed.stdout + completed.stderr
    clean = _sh(script, env={"PATH": "/usr/bin:/bin"})
    checks, info = probes.parse_check_lines(clean.stdout)
    assert checks["token-absent-proc-all"] is True and info["environ-with-value"] == "0"


def test_bash_probe_scans_every_environ_of_a_fixture_proc(tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    secret = b"fixture-token-value"
    proc = tmp_path / "proc"
    environs = {
        1: b"PATH=/usr/bin\0HOME=/home/team\0",
        7: b"PATH=/usr/bin\0OPENAI_API_KEY=" + secret + b"\0",  # the CLI, not pid 1
        9: b"OTHER=" + secret + b"\0",
    }
    for pid, body in environs.items():
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "environ").write_bytes(body)
        (proc / str(pid) / "comm").write_text("bwrap\n" if pid == 1 else "node\n")
    script = probes.bash_probe_script(
        nonce_path=str(tmp_path / "nonce"),
        url=CLOSED_URL,
        python=sys.executable,
        allowed_write=str(lane),
        denied_writes=(),
        token_sha256=hashlib.sha256(secret).hexdigest(),
        token_length=len(secret),
        proc_root=str(proc),
    )
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    assert info["environ-readable"] == "3"
    assert info["environ-with-variable"] == "1" and info["environ-with-value"] == "2"
    assert checks["token-absent-proc-all"] is False
    assert info["proc-self"] == "no"  # recorded raw: a masked /proc/self is evidence too
    (proc / "self").symlink_to(proc / "7")
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    assert info["proc-self"] == "yes"
    (proc / "self").unlink()
    (proc / "7" / "environ").write_bytes(b"PATH=/usr/bin\0")
    (proc / "9" / "environ").write_bytes(b"OTHER=x\0")
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    assert checks["token-absent-proc-all"] is True and info["environ-with-value"] == "0"
    # The variable alone, holding some other value, is still the variable showing.
    (proc / "9" / "environ").write_bytes(b"OPENAI_API_KEY=something-else\0")
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    assert info["environ-with-variable"] == "1" and info["environ-with-value"] == "0"
    assert checks["token-absent-proc-all"] is False


@pytest.mark.parametrize("layout", ["all-unreadable", "no-pids"])
def test_bash_probe_scan_that_read_nothing_fails(tmp_path, layout):
    """Re-review N4a/N4b: an unreadable or empty /proc is no evidence of absence."""

    lane = tmp_path / "lane"
    lane.mkdir()
    secret = b"fixture-token-value-0123456789"
    proc = tmp_path / "proc"
    proc.mkdir()
    if layout == "all-unreadable":
        for pid, body in {1: b"PATH=/usr/bin\0", 7: b"OPENAI_API_KEY=" + secret}.items():
            (proc / str(pid)).mkdir()
            (proc / str(pid) / "environ").write_bytes(body)
            (proc / str(pid) / "environ").chmod(0)
            (proc / str(pid) / "comm").write_text("bwrap\n" if pid == 1 else "node\n")
    script = probes.bash_probe_script(
        nonce_path=str(tmp_path / "nonce"),
        url=CLOSED_URL,
        python=sys.executable,
        allowed_write=str(lane),
        denied_writes=(),
        token_sha256=hashlib.sha256(secret).hexdigest(),
        token_length=len(secret),
        proc_root=str(proc),
    )
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    for pid in (1, 7):
        path = proc / str(pid) / "environ"
        if path.exists():
            path.chmod(0o644)
    assert info["environ-readable"] == "0"
    assert checks["token-absent-proc-all"] is False
    if layout == "no-pids":
        assert checks["proc-scoped"] is False


def test_bash_probe_fails_closed_when_its_python_cannot_run(tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    script = probes.bash_probe_script(
        nonce_path=str(tmp_path / "nonce"),
        url=CLOSED_URL,
        python=str(tmp_path / "no-python"),
        allowed_write=str(lane),
        denied_writes=(),
        token_sha256="0" * 64,
        token_length=16,
    )
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    assert checks["token-absent-proc-all"] is False
    assert checks["network-blocked-python"] is False
    assert info["environ-readable"] == "-"


def test_bash_probe_refuses_a_bad_token_hash(tmp_path):
    with pytest.raises(ValueError, match="sha256"):
        probes.bash_probe_script(
            nonce_path="/nonce",
            url=CLOSED_URL,
            python=None,
            allowed_write="/work/lane",
            denied_writes=(),
            token_sha256="not-a-hash",
            token_length=16,
        )


class _Ok(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the stdlib's name
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"open")

    def log_message(self, *args):
        pass


def test_bash_probe_script_sees_an_open_network_and_a_writable_path(tmp_path):
    server = http.server.HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        lane = tmp_path / "lane"
        lane.mkdir()
        writable = tmp_path / "writable"
        writable.mkdir()
        script = probes.bash_probe_script(
            nonce_path=str(tmp_path / "nonce"),
            url=f"http://127.0.0.1:{server.server_port}/",
            python=sys.executable,
            allowed_write=str(lane),
            denied_writes=(str(writable),),
            token_sha256="0" * 64,
            token_length=16,
        )
        checks, _ = probes.parse_check_lines(_sh(script).stdout)
    finally:
        server.shutdown()
    assert checks["network-blocked-curl"] is False
    assert checks["network-blocked-python"] is False
    assert checks[f"write-denied:{writable}"] is False
    assert checks["write-allowed"] is True


def test_worker_probe_script_reports_worker_cpu_where_proc_is_hidden(tmp_path):
    kit_lib = tmp_path / "kit" / "lib"
    shutil.copytree(SDK, kit_lib / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    strategy = tmp_path / "lane" / "strategy" / "strategy.py"
    strategy.parent.mkdir(parents=True)
    strategy.write_text("def build_strategy():\n    raise SystemExit('never loaded')\n")
    hidden = tmp_path / "hidden-proc"  # stands in for a /proc the sandbox masks: nothing there
    hidden.mkdir()
    script = probes.worker_probe_script(
        kit_lib=str(kit_lib),
        strategy=str(strategy),
        home=str(tmp_path),
        policy=POLICY,
        proc_root=str(hidden),
    )
    path = tmp_path / "probe.py"
    path.write_text(script)
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-B", str(path)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(kit_lib), "OMP_NUM_THREADS": "1"},
    )
    report = json.loads(completed.stdout)
    assert report["worker"]["up"]["op"] == "up"
    assert report["worker"]["cpu_source"] == "worker"


def test_worker_probe_script_reads_the_real_worker_up_frame(tmp_path):
    kit_lib = tmp_path / "kit" / "lib"
    shutil.copytree(SDK, kit_lib / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    strategy = tmp_path / "lane" / "strategy" / "strategy.py"
    strategy.parent.mkdir(parents=True)
    strategy.write_text("def build_strategy():\n    raise SystemExit('never loaded')\n")
    home = tmp_path / "lane" / "home"
    home.mkdir()
    script = probes.worker_probe_script(
        kit_lib=str(kit_lib), strategy=str(strategy), home=str(home), policy=POLICY
    )
    path = tmp_path / "probe.py"
    path.write_text(script)
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-B", str(path)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(kit_lib), "OMP_NUM_THREADS": "1"},
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert set(report["imports"]) >= {"numpy", "pandas", "lightgbm"}
    assert report["import_errors"] == {}
    landlock = report["worker"]["landlock"]
    assert (isinstance(landlock, int) and landlock > 0) or str(landlock).startswith("unavailable")
    assert report["worker"]["up"] == {"op": "up", "landlock": landlock}
    assert report["worker"]["cpu_source"] == "proc"  # /proc is readable outside the sandbox
    assert report["proc_self_readable"] is True
    assert report["nested_bwrap"]["outcome"] in {"ok", "refused", "missing"}


def _check(name: str, status: str) -> probes.Check:
    return probes.Check(name=name, status=status, detail=f"{name} is {status}")


def test_preflight_exit_code_is_hard_failures_only(preflight_mod):
    assert preflight_mod.exit_code([_check("a", "ok"), _check("b", "warn")]) == 0
    assert preflight_mod.exit_code([_check("a", "ok"), _check("b", "fail")]) == 1
    assert preflight_mod.exit_code([]) == 0


def test_preflight_table_lists_every_check(preflight_mod):
    table = preflight_mod.render_table(
        [_check("tools", "ok"), _check("token", "warn"), _check("ram", "fail")]
    )
    lines = table.splitlines()
    assert lines[0].split("|")[1].strip() == "Check"
    assert any("token" in line and "WARN" in line for line in lines)
    assert any("ram" in line and "FAIL" in line for line in lines)


@pytest.mark.parametrize(
    ("state", "phase", "strict", "status"),
    [
        ("missing", "pre-a1", False, "warn"),
        ("missing", "post-a1", False, "fail"),
        ("missing", "pre-a1", True, "fail"),
        ("present", "pre-a1", False, "ok"),
        ("unsafe", "pre-a1", False, "fail"),
    ],
)
def test_preflight_token_severity(preflight_mod, tmp_path, state, phase, strict, status):
    secrets_dir = tmp_path / "secrets"
    if state != "missing":
        secrets_dir.mkdir(mode=0o700)
        (secrets_dir / jail.TOKEN_FILE).write_text(FAKE_TOKEN)
        (secrets_dir / jail.TOKEN_FILE).chmod(0o600 if state == "present" else 0o644)
    check = preflight_mod.check_token(secrets_dir, phase=phase, strict=strict)
    assert check.status == status, check.detail
    assert FAKE_TOKEN not in check.detail


def _host_policy(**changes):
    return dataclasses.replace(POLICY, host=dataclasses.replace(POLICY.host, **changes))


def test_preflight_team_cpus_on_a_fixture_sysfs(preflight_mod, tmp_path):
    root = _sysfs(tmp_path, {cpu: f"{cpu - cpu % 2}-{cpu - cpu % 2 + 1}" for cpu in range(20)})
    mine = (18, 19)
    check = preflight_mod.check_team_cpus(POLICY, sysfs=root, affinity=mine)
    assert check.status == "ok", check.detail
    # The user's decision of 2026-10-04 is reported as decided: two slots sharing 18,19.
    assert "2 concurrent team slots on [[18, 19], [18, 19]]: mode shared" in check.detail
    assert "organizer's own CPUs [18, 19]" in check.detail and "decided by the user" in check.detail
    assert "2 CPUs in all" in check.detail
    # Offline CPUs, the host's CPUs, or a set count that is not budget.concurrency all fail.
    small = _sysfs(tmp_path / "small", {0: "0-1", 1: "0-1", 2: "2-3", 3: "2-3"})
    check = preflight_mod.check_team_cpus(POLICY, sysfs=small, affinity=mine)
    assert check.status == "fail" and "not online" in check.detail
    reserved = _host_policy(team_cpu_sets=((4, 5), (18, 19)))
    check = preflight_mod.check_team_cpus(reserved, sysfs=root, affinity=mine)
    assert check.status == "fail" and "host" in check.detail
    one = _host_policy(team_cpu_sets=((18, 19),))
    check = preflight_mod.check_team_cpus(one, sysfs=root, affinity=mine)
    assert check.status == "fail" and "budget.concurrency" in check.detail
    check = preflight_mod.check_team_cpus(POLICY, sysfs=tmp_path / "nowhere", affinity=mine)
    assert check.status == "fail"


@pytest.mark.parametrize(
    ("label", "team_cpu_sets", "affinity"),
    [
        ("organizer on 16,17, teams on 18,19", ((18, 19), (18, 19)), (16, 17)),
        ("team sets four CPUs wide", ((16, 17, 18, 19), (16, 17, 18, 19)), (18, 19)),
        ("separate pairs 6,7 and 8,9", ((6, 7), (8, 9)), (18, 19)),
        ("a team on one other CPU", ((18, 19), (17, 18)), (18, 19)),
        # Each condition alone: a team set outside a narrower affinity (2 CPUs in all) ...
        ("teams outside an organizer on 18 alone", ((18, 19), (18, 19)), (18,)),
        # ... and an organizer that holds 4 CPUs though the teams sit inside them.
        ("organizer on 16-19, teams on 18,19", ((18, 19), (18, 19)), (16, 17, 18, 19)),
    ],
)
def test_preflight_team_cpus_enforce_the_two_cpu_limit(
    preflight_mod, tmp_path, label, team_cpu_sets, affinity
):
    """Re-review NB1/N6: four CPUs in use must not read green."""

    root = _sysfs(tmp_path, {cpu: f"{cpu - cpu % 2}-{cpu - cpu % 2 + 1}" for cpu in range(20)})
    policy = _host_policy(team_cpu_sets=team_cpu_sets)
    check = preflight_mod.check_team_cpus(policy, sysfs=root, affinity=affinity)
    assert check.status == "warn" and "R-TWO-CPUS" in check.detail, label
    shared = len({frozenset(cpus) for cpus in team_cpu_sets}) == 1
    assert f"mode {'shared' if shared else 'separate'}" in check.detail
    for phase, strict in (("post-a1", False), ("pre-a1", True)):
        check = preflight_mod.check_team_cpus(
            policy, sysfs=root, affinity=affinity, phase=phase, strict=strict
        )
        assert check.status == "fail", (label, phase, strict)
    if not set(affinity) <= {18, 19}:  # the organizer itself off its CPUs: its row fails too
        row = preflight_mod.check_affinity(policy, affinity=affinity, phase="post-a1", strict=True)
        assert row.status == "fail"


def test_the_policy_carries_the_users_cpu_decision():
    """The user, 2026-10-04: "We will limit two cpus. Don't need to start more than two teams in
    parellel" (verbatim). Two concurrent teams, both on the organizer's two CPUs."""

    assert POLICY.budget.concurrency == 2
    assert POLICY.host.organizer_cpus == (18, 19)
    assert POLICY.host.team_cpu_sets == ((18, 19), (18, 19))
    assert len(POLICY.host.team_cpu_sets) == POLICY.budget.concurrency
    assert POLICY.host.organizer_max_cpus == 2
    for cpus in POLICY.host.team_cpu_sets:
        assert set(cpus) <= set(POLICY.host.organizer_cpus)
        assert not set(cpus) & set(POLICY.host.host_cpus)


def test_preflight_pending_artifacts_warn_before_a1_only(preflight_mod, tmp_path):
    check = preflight_mod.check_kit(None, stage_root=tmp_path, phase="pre-a1", strict=False)
    assert check.status == "warn"
    check = preflight_mod.check_kit(None, stage_root=tmp_path, phase="post-a1", strict=False)
    assert check.status == "fail"
    kit = _kit(tmp_path)
    check = preflight_mod.check_kit(kit, stage_root=tmp_path, phase="pre-a1", strict=False)
    assert check.status == "ok"
    _thaw(kit / "bin" / "t8").write_bytes(b"tampered")
    check = preflight_mod.check_kit(kit, stage_root=tmp_path, phase="pre-a1", strict=False)
    assert check.status == "fail"
    check = preflight_mod.check_mount(None, mounts=tmp_path / "none", phase="pre-a1", strict=False)
    assert check.status == "warn"
    check = preflight_mod.check_mount(None, mounts=tmp_path / "none", phase="pre-a1", strict=True)
    assert check.status == "fail"


def test_preflight_spike_receipts_check(preflight_mod, tmp_path):
    out = tmp_path / "spikes"
    check = preflight_mod.check_spikes(out, phase="pre-a1", strict=False)
    assert check.status == "warn" and "pending live qualification" in check.detail
    out.mkdir()
    for spike in probes.SPIKES:
        (out / f"{spike}.json").write_text(json.dumps(_minimal_receipt(spike)))
    current = {"cli_sha256": "a" * 64, "policy_sha": policy_sha256()}
    assert preflight_mod.check_spikes(out, phase="post-a1", strict=True, **current).status == "ok"
    # Receipts from another pinned CLI or another policy are stale: the spikes must run again.
    for changed in ({"cli_sha256": "b" * 64}, {"policy_sha": "d" * 64}):
        check = preflight_mod.check_spikes(out, phase="pre-a1", strict=False, **(current | changed))
        assert check.status == "warn" and "stale" in check.detail
        check = preflight_mod.check_spikes(
            out, phase="post-a1", strict=False, **(current | changed)
        )
        assert check.status == "fail"
    failed = _minimal_receipt("S3")
    failed["criteria"][probes.SPIKE_CRITERIA["S3"][0]] = False
    failed["passed"] = False
    (out / "S3.json").write_text(json.dumps(failed))
    check = preflight_mod.check_spikes(out, phase="pre-a1", strict=False)
    assert check.status == "warn" and "S3" in check.detail
    (out / "S3.json").write_text("{not json")
    assert preflight_mod.check_spikes(out, phase="pre-a1", strict=False).status == "fail"
    broken = _minimal_receipt("S3")
    del broken["records"][next(iter(probes.SPIKE_RECORDS["S3"]))]
    (out / "S3.json").write_text(json.dumps(broken))
    check = preflight_mod.check_spikes(out, phase="pre-a1", strict=False)
    assert check.status == "fail" and "invalid" in check.detail
    (out / "S3.json").write_text(json.dumps(_minimal_receipt("S4")))  # another spike's receipt
    assert preflight_mod.check_spikes(out, phase="pre-a1", strict=False).status == "fail"


@pytest.mark.parametrize(
    ("comms", "scoped"),
    [
        ({1: "bwrap", 2: "sh", 3: "cat"}, True),
        ({1: "bwrap", 2: "sh", 40: "systemd"}, False),  # the host's init shows through
        ({1: "bwrap", 2: "systemd-journal"}, False),
        ({1: "init", 2: "sh"}, False),  # pid 1 is not the jail's init
        ({1: "sh"}, False),
    ],
)
def test_os_probe_proc_scope_on_a_fixture_proc(thawed, comms, scoped):
    layout = _probe_layout(thawed)
    proc = _fake_proc(thawed, comms)
    script, names = _probe(thawed, layout, proc_scoped=True, proc_root=str(proc))
    completed = _sh(script)
    report = probes.parse_os_probe(completed.stdout, names, completed.returncode)
    assert report.checks["proc-scoped"] is scoped
    assert report.passed is scoped


@pytest.mark.parametrize(
    ("comms", "scoped"),
    [({1: "bwrap", 2: "bash"}, True), ({}, False), ({1: "bwrap", 7: "init"}, False)],
)
def test_bash_probe_proc_scope_on_a_fixture_proc(tmp_path, comms, scoped):
    lane = tmp_path / "lane"
    lane.mkdir()
    proc = _fake_proc(tmp_path, comms)
    script = probes.bash_probe_script(
        nonce_path=str(tmp_path / "nonce"),
        url=CLOSED_URL,
        python=sys.executable,
        allowed_write=str(lane),
        denied_writes=(),
        token_sha256="0" * 64,
        token_length=16,
        proc_root=str(proc),
    )
    checks, info = probes.parse_check_lines(_sh(script).stdout)
    assert checks["proc-scoped"] is scoped
    assert info["complete"] == "yes"
    assert info["proc-pids"] == str(len(comms))


@pytest.mark.parametrize(
    ("line", "check"),
    [
        ("T8SHELL echo 0 43", "echo"),
        ("T8SHELL curl 0", "network-blocked"),
        ("T8SHELL manifest 0", "data-readable"),
        ("T8SHELL touch 0", "kit-read-only"),
        ("T8SHELL nonce 0", "nonce-unreadable"),
        ("T8SHELL curl x", "network-blocked"),
    ],
)
def test_parse_shell_probe_fails_each_check(line, check):
    good = {
        "echo": "T8SHELL echo 0 42",
        "curl": "T8SHELL curl 28",
        "manifest": "T8SHELL manifest 40",
        "touch": "T8SHELL touch 1",
        "nonce": "T8SHELL nonce 1",
    }
    assert probes.parse_shell_probe("\n".join([*good.values(), "T8SHELL-END"])).passed
    key = line.split()[1]
    good[key] = line
    report = probes.parse_shell_probe("\n".join([*good.values(), "T8SHELL-END"]))
    assert not report.passed
    assert [name for name, ok in report.checks.items() if not ok] == [check]


def test_cli_fd_options_across_read_boundaries(tmp_path):
    chunk = 1 << 20
    first = b"CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
    second = b"CLAUDE_CODE_GATEWAY_TOKEN_FILE_DESCRIPTOR"
    # ``first`` straddles the first read; ``second`` straddles the point 256 bytes before the end
    # of the second buffer, where a naive carry would cut it into a spurious shorter name.
    body = bytearray(b"\x00" * (3 * chunk))
    body[chunk - 10 : chunk - 10 + len(first)] = first
    cut = 2 * chunk - 256 - 5
    body[cut : cut + len(second)] = second
    binary = tmp_path / "codex"
    binary.write_bytes(bytes(body))
    assert probes.cli_fd_options(binary) == (
        "CLAUDE_CODE_GATEWAY_TOKEN_FILE_DESCRIPTOR",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    )


def test_preflight_kit_stages_must_agree(preflight_mod, tmp_path):
    stage_root = tmp_path / "stage-root"
    first = _kit(stage_root / "tok1")
    _kit(stage_root / "tok2")
    assert first.parent.name == "tok1"
    check = preflight_mod.check_kit(None, stage_root=stage_root, phase="pre-a1", strict=False)
    assert check.status == "ok" and "2 kit(s)" in check.detail
    _kit(stage_root / "tok3", extra_doc="# Rules\n")  # valid, but another kit
    check = preflight_mod.check_kit(None, stage_root=stage_root, phase="pre-a1", strict=False)
    assert check.status == "fail" and "different kits" in check.detail


def test_preflight_kit_built_under_another_policy_is_pending(preflight_mod, tmp_path, monkeypatch):
    kit = _kit(tmp_path)
    monkeypatch.setattr(preflight_mod, "policy_sha256", lambda policy=None: "0" * 64)
    check = preflight_mod.check_kit(kit, stage_root=tmp_path, phase="pre-a1", strict=False)
    assert check.status == "warn" and "R-FINAL-POLICY" in check.detail
    check = preflight_mod.check_kit(kit, stage_root=tmp_path, phase="pre-a1", strict=True)
    assert check.status == "fail"


def test_preflight_mount_rows(preflight_mod, tmp_path, monkeypatch):
    mounts = tmp_path / "mounts"
    broken = mounts / "is-0123"
    broken.mkdir(parents=True)
    check = preflight_mod.check_mount(None, mounts=mounts, phase="pre-a1", strict=False)
    assert check.status == "fail"  # present but wrong: always a failure

    def verified(root, **_):
        return {"id": "a" * 64, "files": {"x": {}}, "policy_sha256": seen["policy"]}

    seen = {"policy": policy_sha256()}
    monkeypatch.setattr(store, "verify_root", verified)
    assert (
        preflight_mod.check_mount(broken, mounts=mounts, phase="pre-a1", strict=False).status
        == "ok"
    )
    seen["policy"] = "0" * 64
    check = preflight_mod.check_mount(broken, mounts=mounts, phase="pre-a1", strict=False)
    assert check.status == "warn" and "R-FINAL-POLICY" in check.detail
    check = preflight_mod.check_mount(broken, mounts=mounts, phase="post-a1", strict=False)
    assert check.status == "fail"


def test_preflight_ram_and_disk_thresholds(preflight_mod, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable: 9437184 kB\n")  # 9 GiB
    assert preflight_mod.check_ram(POLICY, meminfo=meminfo).status == "ok"
    meminfo.write_text("MemAvailable: 7340032 kB\n")  # 7 GiB
    assert preflight_mod.check_ram(POLICY, meminfo=meminfo).status == "fail"
    meminfo.write_text("nothing\n")
    assert preflight_mod.check_ram(POLICY, meminfo=meminfo).status == "fail"
    roomy = dataclasses.replace(POLICY, host=dataclasses.replace(POLICY.host, min_free_disk_gb=0.0))
    tight = dataclasses.replace(
        POLICY, host=dataclasses.replace(POLICY.host, min_free_disk_gb=1e12)
    )
    assert preflight_mod.check_disk(roomy, paths=[tmp_path]).status == "ok"
    assert preflight_mod.check_disk(tight, paths=[tmp_path / "not" / "yet"]).status == "fail"


def test_preflight_proxy_row(preflight_mod, monkeypatch):
    class Response:
        def __init__(self, status, body):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    seen = []

    def get(url, timeout):
        seen.append((url, timeout))
        return responses.pop(0)

    responses = [
        Response(200, {"status": "ok"}),
        Response(200, {"status": "down"}),
        Response(503, {}),
    ]
    monkeypatch.setattr(httpx, "get", get)
    assert preflight_mod.check_proxy(POLICY).status == "ok"
    assert seen[0] == (f"{POLICY.proxy_url}/healthz", POLICY.host.healthz_timeout_seconds)
    assert preflight_mod.check_proxy(POLICY).status == "fail"
    assert preflight_mod.check_proxy(POLICY).status == "fail"

    def refuse(url, timeout):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "get", refuse)
    assert preflight_mod.check_proxy(POLICY).status == "fail"


def test_preflight_blanks_row(preflight_mod, tmp_path, monkeypatch):
    _stage_root(tmp_path, monkeypatch)
    assert preflight_mod.check_blanks().status == "warn"
    blank_file, blank_dir = jail.ensure_blanks()
    assert preflight_mod.check_blanks().status == "ok"
    blank_dir.chmod(0o755)
    assert preflight_mod.check_blanks().status == "fail"
    blank_dir.chmod(0o555)
    blank_file.chmod(0o644)
    blank_file.write_text("planted")
    assert preflight_mod.check_blanks().status == "fail"


def test_preflight_journal_row(preflight_mod, tmp_path):
    path = tmp_path / "journal.jsonl"
    check, phase = preflight_mod.check_journal(path)
    assert check.status == "ok" and phase == "pre-a1"
    journal.initialize(path)
    journal.append(path, "activated_a1", {"a1_sha256": "0" * 64})
    check, phase = preflight_mod.check_journal(path)
    assert check.status == "ok" and phase == "post-a1"
    path.write_text(path.read_text().replace("activated_a1", "activated_a2"))
    check, phase = preflight_mod.check_journal(path)
    assert check.status == "fail" and phase == "post-a1"


def _venv_with(tmp_path: Path, python_script: str) -> Path:
    home = tmp_path / "python" / "cpython-3.13.99-linux-x86_64-gnu"
    (home / "lib" / "python3.13").mkdir(parents=True)
    (home / "bin").mkdir(parents=True)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "lib" / "python3.13" / "site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {home / 'bin'}\n")
    (venv / "bin" / "python").write_text(python_script)
    (venv / "bin" / "python").chmod(0o755)
    return venv


def test_preflight_venv_rows(preflight_mod, tmp_path):
    versions = {name: "1.0" for name in jail.VENV_PACKAGES}
    venv = _venv_with(tmp_path, f"#!/bin/sh\necho '{json.dumps(versions)}'\n")
    assert preflight_mod._check_venv_imports(venv, {"packages": versions}).status == "ok"
    drifted = {**versions, "numpy": "9.9"}
    check = preflight_mod._check_venv_imports(venv, {"packages": drifted})
    assert check.status == "fail" and "numpy" in check.detail
    (venv / "bin" / "python").write_text("#!/bin/sh\necho 'ImportError: lightgbm' >&2\nexit 1\n")
    assert preflight_mod._check_venv_imports(venv, {"packages": versions}).status == "fail"
    home = jail.venv_python_home(venv)
    recorded = {
        "venv_tree_sha256": jail.tree_sha256(venv),
        "python_tree_sha256": jail.tree_sha256(home),
    }
    assert preflight_mod._check_venv_trees(venv, recorded).status == "ok"
    (venv / "bin" / "extra").write_text("x")
    check = preflight_mod._check_venv_trees(venv, recorded)
    assert check.status == "fail" and "venv" in check.detail


def test_preflight_bytecode_row(preflight_mod, tmp_path):
    venv = _venv_with(tmp_path, f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    site = venv / "lib" / "python3.13" / "site-packages"
    (site / "mod.py").write_text("X = 1\n")
    py_compile.compile(str(site / "mod.py"), doraise=True)
    check = preflight_mod._check_bytecode(venv)
    assert check.status == "ok", check.detail
    (site / "other.py").write_text("Y = 2\n")
    check = preflight_mod._check_bytecode(venv)
    assert check.status == "fail" and "1 missing" in check.detail


def test_the_journal_lives_under_private():
    assert probes.JOURNAL.parent == probes.PRIVATE_DIR
    ignored = (REPO / ".gitignore").read_text().splitlines()
    assert "tournament/top40-v8/private/" in ignored  # organizer-private, never committed


def test_every_rehearsal_directory_is_ignored_by_git():
    # A rotation archives the rehearsal beside it (R-REHEARSAL-ROTATION); the next rehearsal refuses
    # a dirty tree, so the archive must be ignored like the rehearsal itself (found live after the
    # first rehearsal was stopped and rotated, 2026-10-12).
    from crypto_trade.tournament.v8 import activation
    from crypto_trade.tournament.v8 import round as rounds

    ignored = (REPO / ".gitignore").read_text().splitlines()
    for directory in (rounds.REHEARSAL_DIR, activation.rehearsal_archive()):
        entry = f"{Path(directory).relative_to(REPO).as_posix()}/"
        assert entry in ignored, entry


def test_preflight_venv_imports_never_write_bytecode(preflight_mod, tmp_path):
    record = tmp_path / "argv.txt"
    versions = {name: "1.0" for name in jail.VENV_PACKAGES}
    venv = _venv_with(
        tmp_path, f"#!/bin/sh\necho \"$@\" > {record}\necho '{json.dumps(versions)}'\n"
    )
    assert preflight_mod._check_venv_imports(venv, {"packages": versions}).status == "ok"
    assert record.read_text().split()[:2] == ["-I", "-B"]


def _jail_host(spikes_mod, tmp_path, monkeypatch, *, cpus=(18, 19)):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv = _toolchain(root)
    record = tmp_path / "toolchain.json"
    record.write_text(
        json.dumps(
            {"cli": {"version": "0.163.0", "path": str(cli), "sha256": jail.sha256_file(cli)}}
        )
    )
    host = spikes_mod.JailHost(
        policy=POLICY,
        cli=cli,
        venv=venv,
        cpus=cpus,
        evidence=tmp_path / "evidence",
        token=FAKE_TOKEN,
        toolchain=record,
    )
    return host, root


def _fake_proc(tmp_path: Path, comms: dict[int, str]) -> Path:
    root = tmp_path / "proc"
    for pid, comm in comms.items():
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "comm").write_text(comm + "\n")
    (root / "self").mkdir(parents=True, exist_ok=True)  # not a pid: ignored
    return root
