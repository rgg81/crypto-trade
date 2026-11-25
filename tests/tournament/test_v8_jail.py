"""The per-team OS jail, the pinned CLI, the jail venv and the OAuth token.

The jail is the layer that closes V6's hole (file tools ran outside bubblewrap), so what it binds
is pinned here source by source: never the repository, never ``$HOME``, never anything named
``.codex``, never another team's stage, never the secrets. The smoke test at the bottom runs the
real ``systemd-run`` + ``bwrap`` command around ``/bin/sh`` -- no model is involved.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import jail

REPO = Path(__file__).resolve().parents[2]
REAL_HOME = Path.home()
TOKEN = "sk-ant-oat01-TEST-ONLY-not-a-real-token-0123456789"


def _stage_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "stage-root"
    monkeypatch.setattr(jail, "STAGE_ROOT", root)
    return root


def _toolchain(root: Path) -> tuple[Path, Path, Path]:
    """A pinned CLI, a venv and the interpreter it points at, laid out as build_jail_venv does."""

    cli = root / "bin" / "codex-0.163.0"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_bytes(b"#!/bin/sh\nexit 0\n")
    cli.chmod(0o555)
    python_dir = root / "python" / "cpython-3.13.99-linux-x86_64-gnu"
    (python_dir / "bin").mkdir(parents=True, exist_ok=True)
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text(f"home = {python_dir / 'bin'}\nversion_info = 3.13.99\n")
    return cli, venv, python_dir


# R-TWO-CPUS: a jail is pinned to CPUs this process may already use (the organizer's, 18,19 on
# the tournament host), never to others -- a real jail on a fixed set would widen the affinity.
CPUS = tuple(sorted(os.sched_getaffinity(0)))
CPU_ARG = ",".join(str(cpu) for cpu in CPUS)


def _kernel_cpu_list(cpus: tuple[int, ...]) -> str:
    """``cpus`` as the kernel's ``Cpus_allowed_list`` prints them: runs as ``a-b``, comma-joined."""

    runs: list[list[int]] = []
    for cpu in sorted(cpus):
        if runs and cpu == runs[-1][1] + 1:
            runs[-1][1] = cpu
        else:
            runs.append([cpu, cpu])
    return ",".join(f"{a}-{b}" if a != b else f"{a}" for a, b in runs)


def _spec(stage: Path, *binds: jail.Bind, team: str = "team-07") -> jail.JailSpec:
    if not binds:
        binds = (
            jail.Bind(stage / "kit", "/work/kit", False),
            jail.Bind(stage / "data", "/work/data", False),
            jail.Bind(stage / "lane", "/work/lane", True),
            jail.Bind(stage / "clock", "/clock", False),
            jail.Bind(stage / "cfg", "/home/team/.t8", False),
        )
    return jail.JailSpec(
        team=team, stage=stage, cpus=CPUS, memory_max="8G", cpu_quota="200%", binds=binds
    )


def test_the_jail_tests_pin_only_cpus_this_process_may_use():
    """R-TWO-CPUS: every jail these tests build or run is pinned inside this process's affinity
    (a fixed set such as 6,7 would widen it on a host pinned elsewhere)."""

    assert CPUS and set(CPUS) <= os.sched_getaffinity(0)
    assert _spec(Path("/nowhere")).cpus == CPUS
    assert _kernel_cpu_list((18, 19)) == "18-19"
    assert _kernel_cpu_list((0, 2, 3, 4, 7)) == "0,2-4,7"


def _binds(argv: list[str]) -> list[tuple[str, str, str]]:
    found = []
    for i, item in enumerate(argv):
        if item in ("--bind", "--ro-bind"):
            found.append((item, argv[i + 1], argv[i + 2]))
    return found


# --- constants -------------------------------------------------------------------------------


def test_stage_and_secrets_live_in_the_users_home():
    assert Path.home() / ".top40v8-stage" == jail.STAGE_ROOT
    assert Path.home() / ".top40v8-secrets" == jail.SECRETS
    assert jail.REPO_ROOT == REPO


# --- jail_argv -------------------------------------------------------------------------------


def test_jail_argv_golden(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, python_dir = _toolchain(root)
    stage = root / "tokabc"
    argv = jail.jail_argv(
        _spec(stage), ["/opt/t8/release/bin/codex", "-p"],
        cli=cli, venv=venv, unit="top40v8-0123456789ab"
    )
    bwrap = argv.index("bwrap")
    assert argv[:bwrap] == [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--unit=top40v8-0123456789ab",
        "-p",
        f"AllowedCPUs={CPU_ARG}",
        "-p",
        "CPUQuota=200%",
        "-p",
        "MemoryMax=8G",
        "-p",
        "TasksMax=1024",
        "taskset",
        "-c",
        CPU_ARG,
    ]
    body = argv[bwrap:]
    assert body[:9] == [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-net",
        "--unshare-cgroup-try",
        "--hostname",
    ]
    binds = _binds(argv)
    assert binds[:7] == [
        ("--ro-bind", "/usr", "/usr"),
        ("--ro-bind", "/lib", "/lib"),
        ("--ro-bind", "/lib64", "/lib64"),
        ("--ro-bind", "/bin", "/bin"),
        ("--ro-bind", "/etc/ssl", "/etc/ssl"),
        ("--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"),
        ("--ro-bind", "/etc/hosts", "/etc/hosts"),
    ]
    assert ("--ro-bind", str(cli), "/opt/t8/release/bin/codex") in binds
    assert ("--ro-bind", str(venv), str(venv)) in binds
    assert ("--ro-bind", str(python_dir), str(python_dir)) in binds
    assert ("--bind", str(stage / "home"), "/home/team") in binds
    assert ("--ro-bind", str(stage / "kit"), "/work/kit") in binds
    assert ("--ro-bind", str(stage / "data"), "/work/data") in binds
    assert ("--bind", str(stage / "lane"), "/work/lane") in binds
    assert ("--ro-bind", str(stage / "clock"), "/clock") in binds
    assert ("--ro-bind", str(stage / "cfg"), "/home/team/.t8") in binds
    pairs = set(zip(argv, argv[1:], strict=False))
    assert ("--proc", "/proc") in pairs and ("--dev", "/dev") in pairs
    assert ("--tmpfs", "/tmp") in pairs
    i = argv.index("--setenv")
    assert argv[i : i + 3] == ["--setenv", "HOME", "/home/team"]
    assert argv[-4:] == ["--chdir", "/work", "/opt/t8/release/bin/codex", "-p"]
    assert argv[-6:-4] == ["--remount-ro", "/"]  # the last mount operation
    # R-SETTING-SOURCES (amended): read-only blanks over everything in ~/.codex that could
    # configure a later segment, mounted right after the private HOME itself.
    blank_file, blank_dir = jail.blank_paths()
    home_at = binds.index(("--bind", str(stage / "home"), "/home/team"))
    protective = [
        *(
            ("--ro-bind", str(blank_file), f"/home/team/.codex/{name}")
            for name in ("config.toml", "AGENTS.md")
        ),
        *(
            ("--ro-bind", str(blank_dir), f"/home/team/.codex/{name}")
            for name in ("agents", "skills", "plugins", "hooks", "rules", "memories")
        ),
    ]
    assert binds[home_at + 1 : home_at + 1 + len(protective)] == protective
    assert not any(target == "/home/team/.codex/projects" for _, _, target in binds)
    assert not any(target == "/home/team/.codex" for _, _, target in binds)
    # R-WORK-PLACEHOLDERS: right after /work itself, the CLI's working-directory placeholders --
    # bare directories, then the blank file over each placeholder file -- all before the team's
    # binds and the final remount, which leaves every one of them read-only.
    work_at = argv.index("--dir")
    assert argv[work_at : work_at + 2] == ["--dir", "/work"]
    expected = []
    # Codex's native sandbox is qualified separately; V8 creates no Claude placeholders.
    assert jail.CLI_WORK_PLACEHOLDER_DIRS == () and jail.CLI_WORK_PLACEHOLDER_FILES == ()
    assert argv[work_at + 2 : work_at + 2 + len(expected)] == expected
    following = argv[work_at + 2 + len(expected) : work_at + 5 + len(expected)]
    assert following[0] in ("--bind", "--ro-bind")  # the team's own binds follow
    assert Path(following[1]).is_relative_to(stage), following
    for path in jail.OPTIONAL_SYSTEM_RO_BINDS:
        assert ("--ro-bind-try", path) in pairs
    assert "/etc/alternatives" in jail.OPTIONAL_SYSTEM_RO_BINDS  # awk resolves through it


def test_jail_argv_binds_home_before_the_cfg_inside_it(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    spec = _spec(
        stage,
        jail.Bind(stage / "cfg", "/home/team/.t8", False),
        jail.Bind(stage / "lane", "/work/lane", True),
        jail.Bind(stage / "kit", "/work/kit", False),
    )
    targets = [
        target for _, _, target in _binds(jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv))
    ]
    assert targets.index("/home/team") < targets.index("/home/team/.t8")


def _fake_home(tmp_path: Path, monkeypatch) -> Path:
    """Point ``$HOME`` (hence ``Path.home()``), ``STAGE_ROOT`` and ``SECRETS`` at a layout the test
    owns, so the real code runs against a real-shaped home without touching the user's."""

    home = tmp_path / "home" / "someone"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(jail.SECRETS_ENV, raising=False)
    assert Path.home() == home
    monkeypatch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
    monkeypatch.setattr(jail, "SECRETS", home / ".top40v8-secrets")
    return home


def test_jail_argv_never_exposes_home_repo_claude_or_secrets(tmp_path, monkeypatch):
    home = str(_fake_home(tmp_path, monkeypatch))
    cli, venv, _ = _toolchain(jail.STAGE_ROOT)
    stage = jail.STAGE_ROOT / "tok0123456789"
    argv = jail.jail_argv(_spec(stage), ["/opt/t8/release/bin/codex", "-p"], cli=cli, venv=venv)
    assert "--unshare-pid" in argv
    for _, source, _ in _binds(argv):
        assert source != home
        assert not Path(home).is_relative_to(source), source  # no ancestor of $HOME either
        if source.startswith(home + "/"):
            relative = Path(source).relative_to(jail.STAGE_ROOT)  # nothing else of $HOME
            assert relative.parts[0] in jail.SHARED_STAGE_DIRS or Path(source).is_relative_to(
                stage
            ), source  # the team's own stage, or the read-only toolchain
    protected = {
        f"/home/team/.codex/{name}"
        for name in (*jail.PROTECTED_CODEX_FILES, *jail.PROTECTED_CODEX_DIRS)
    }
    # The CLI's working-directory placeholders (R-WORK-PLACEHOLDERS) are bare directories the jail
    # creates itself (``--dir``, no source), so /work/.codex carries nothing from anywhere.
    placeholder_dirs = {
        f"/work/{name}" for name in jail.CLI_WORK_PLACEHOLDER_DIRS if ".codex" in name
    }
    assert placeholder_dirs == set()

    for _, source, target in _binds(argv):
        assert ".codex" not in source
        assert ".codex" not in target or target in protected, target
    for i, item in enumerate(argv):
        if item in placeholder_dirs:
            assert argv[i - 1] == "--dir", (argv[i - 1], item)
            continue
        assert ".codex" not in item or item in protected
        assert str(REPO) not in item
        assert str(jail.SECRETS) not in item
        assert "team-07" not in item  # the team id is never on a command line


@pytest.mark.parametrize(
    "source",
    [
        lambda home, root: home,
        lambda home, root: home.parent,
        lambda home, root: Path("/"),
        lambda home, root: Path("/etc"),
        lambda home, root: Path("/mnt"),
        lambda home, root: REPO,
        lambda home, root: REPO / "src",
        lambda home, root: REPO / "data",
        lambda home, root: home / ".codex",
        lambda home, root: home / ".codex.json",
        lambda home, root: home / ".local" / "share" / "codex",
        lambda home, root: home / ".ssh",
        lambda home, root: jail.SECRETS,
        lambda home, root: jail.SECRETS / "oauth_token",
        lambda home, root: root / "tokother",
        lambda home, root: root / "tokother" / "lane",
        lambda home, root: root,
        lambda home, root: root / "tokmine" / ".codex",
        lambda home, root: REAL_HOME,
        lambda home, root: REAL_HOME / ".codex",
    ],
)
def test_jail_argv_refuses_forbidden_sources(tmp_path, monkeypatch, source):
    home = _fake_home(tmp_path, monkeypatch)
    root = jail.STAGE_ROOT
    cli, venv, _ = _toolchain(root)
    stage = root / "tokmine"
    # The control: the same spec with a legitimate source passes, so a refusal below is caused by
    # the forbidden source and not by anything else in the setup.
    jail.jail_argv(
        _spec(stage, jail.Bind(stage / "data", "/work/data", False)),
        ["/bin/true"],
        cli=cli,
        venv=venv,
    )
    spec = _spec(stage, jail.Bind(source(home, root), "/work/data", False))
    with pytest.raises(jail.JailError):
        jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)


def test_stage_root_must_not_contain_home_or_the_repo(tmp_path, monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(jail.STAGE_ROOT)
    monkeypatch.setattr(jail, "STAGE_ROOT", home.parent)
    with pytest.raises(jail.JailError, match="STAGE_ROOT"):
        jail.jail_argv(_spec(home.parent / "tok"), ["/bin/true"], cli=cli, venv=venv)


def test_a_stage_must_be_a_direct_child_of_the_stage_root(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    for stage in (root / "a" / "b", root / "venv", tmp_path / "elsewhere"):
        with pytest.raises(jail.JailError, match="direct child"):
            jail.jail_argv(_spec(stage), ["/bin/true"], cli=cli, venv=venv)


def test_jail_argv_refuses_a_symlink_that_escapes_the_stage(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    stage.mkdir(parents=True)
    (stage / "data").symlink_to(Path.home())
    with pytest.raises(jail.JailError):
        jail.jail_argv(
            _spec(stage, jail.Bind(stage / "data", "/work/data", False)),
            ["/bin/true"],
            cli=cli,
            venv=venv,
        )


def test_jail_argv_refuses_a_cli_or_venv_from_outside_the_stage(tmp_path, monkeypatch):
    _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(tmp_path / "stage-root")
    stage = jail.STAGE_ROOT / "tokabc"
    real_cli = Path.home() / ".local" / "share" / "codex" / "versions" / "0.163.0"
    with pytest.raises(jail.JailError):
        jail.jail_argv(_spec(stage), ["/bin/true"], cli=real_cli, venv=venv)


_OUTSIDE_THE_LANE = "writable bind .* is outside /work/lane"
_OUTSIDE_THE_ROOTS = r"is outside \('/work', '/clock', '/home/team'\)"
_NOT_NORMAL = "must be a normalised absolute path"
_CLAUDE_CONFIG = "names Codex's own configuration"
_INSIDE_CFG = "lies inside the cfg directory /home/team/.t8"
# Each refused target and the reason it is refused for.
_TARGET_REFUSALS = {
    ("/work/kit", True): _OUTSIDE_THE_LANE,
    ("/work/data", True): _OUTSIDE_THE_LANE,
    ("/home/team/.t8", True): _OUTSIDE_THE_LANE,
    ("/clock", True): _OUTSIDE_THE_LANE,
    ("/usr/local", False): _OUTSIDE_THE_ROOTS,
    ("/etc/passwd", False): _OUTSIDE_THE_ROOTS,
    ("/opt/t8/release/bin/codex", False): _OUTSIDE_THE_ROOTS,
    ("/proc/self", False): _OUTSIDE_THE_ROOTS,
    ("work/lane", False): _NOT_NORMAL,
    ("/work/../etc", False): _NOT_NORMAL,
    ("/work/lane/", False): _NOT_NORMAL,
    ("/work", False): "/work itself is never bound",
    ("/home/team/.codex", False): _CLAUDE_CONFIG,
    ("/home/team/.codex/settings.json", False): _CLAUDE_CONFIG,
    ("/home/team/.codex.json", False): _CLAUDE_CONFIG,
    ("/work/.codex", False): _CLAUDE_CONFIG,
    # Nothing may be mounted inside the cfg directory: it would shadow settings.json.
    ("/home/team/.t8/settings.json", False): _INSIDE_CFG,
    ("/home/team/.t8/agents.json", False): _INSIDE_CFG,
    ("/home/team/.t8/sub/x", False): _INSIDE_CFG,
    ("/home/team/.t8/settings.json", True): _INSIDE_CFG,
}


@pytest.mark.parametrize(("target", "writable"), list(_TARGET_REFUSALS))
def test_bind_targets_and_writability_are_confined(tmp_path, monkeypatch, target, writable):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    # A writable source lies in the lane, where R-WRITABLE-SOURCES wants it, so the source rules
    # pass and cannot mask the target rules (round 3's sweep caught exactly that masking).
    source = stage / "lane" / "x" if writable else stage / "x"
    # The control: the same source at a legitimate target passes, so each refusal below is the
    # target's doing, and it must name the target's own reason.
    control = "/work/lane/extra" if writable else "/work/extra"
    jail.jail_argv(
        _spec(stage, jail.Bind(source, control, writable)), ["/bin/true"], cli=cli, venv=venv
    )
    spec = _spec(stage, jail.Bind(source, target, writable))
    with pytest.raises(jail.JailError, match=_TARGET_REFUSALS[(target, writable)]):
        jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)


@pytest.mark.parametrize("shared", ["venv", "python", "bin"])
def test_a_writable_bind_of_the_shared_toolchain_is_refused(tmp_path, monkeypatch, shared):
    """Re-review 2 (probe_shared_writable_source.py): a writable bind sourced from the shared
    toolchain would let one team rewrite every team's Python or CLI (R-WRITABLE-SOURCES)."""

    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    lane = jail.Bind(stage / "lane", "/work/lane", True)
    jail.jail_argv(_spec(stage, lane), ["/bin/true"], cli=cli, venv=venv)  # the control passes
    spec = _spec(stage, lane, jail.Bind(root / shared, f"/work/lane/{shared}", True))
    with pytest.raises(jail.JailError, match="outside the team's lane"):
        jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)


# A writable source that is, lies inside or contains something other than the team's own lane,
# as (source relative to STAGE_ROOT, reason). Another team's stage and STAGE_ROOT itself are
# refused for any bind, writable or not, by the source rules that run before the lane rule.
_WRITABLE_SOURCE_REFUSALS = {
    "kit-as-writable": ("tokabc/kit", "outside the team's lane"),
    "data-as-writable": ("tokabc/data", "outside the team's lane"),
    "inside-kit-as-writable": ("tokabc/kit/bin", "outside the team's lane"),
    "inside-data-as-writable": ("tokabc/data/panel", "outside the team's lane"),
    "stage-as-writable": ("tokabc", "outside the team's lane"),  # contains the kit and the data
    "home-as-writable-lane": ("tokabc/home", "outside the team's lane"),
    "other-team-lane-as-writable": ("tokother/lane", "belongs to another team's stage"),
    "stage-root-as-writable": ("", "would expose every team's stage"),
}


@pytest.mark.parametrize("case", list(_WRITABLE_SOURCE_REFUSALS))
def test_a_writable_source_must_lie_inside_the_teams_lane(tmp_path, monkeypatch, case):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    relative, reason = _WRITABLE_SOURCE_REFUSALS[case]
    spec = _spec(stage, jail.Bind(root / relative, "/work/lane", True))
    with pytest.raises(jail.JailError, match=reason):
        jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)


@pytest.mark.parametrize(
    ("ro_source", "target"),
    [
        ("lane/kit", "/work/kit"),  # the kit lives inside the writable lane
        ("lane/data", "/work/data"),
        ("lane/clock", "/clock"),
        ("lane", "/work/kit"),  # the lane itself also mounted read-only elsewhere
        ("home/notes", "/work/data"),  # the private HOME is writable too
        ("home", "/clock"),
    ],
)
def test_no_writable_source_may_overlap_a_read_only_source(
    tmp_path, monkeypatch, ro_source, target
):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    spec = _spec(
        stage,
        jail.Bind(stage / "lane", "/work/lane", True),
        jail.Bind(stage / ro_source, target, False),
    )
    with pytest.raises(jail.JailError, match="overlaps read-only source"):
        jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)


def test_nested_writable_binds_inside_the_lane_are_fine(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    spec = _spec(
        stage,
        jail.Bind(stage / "lane", "/work/lane", True),
        jail.Bind(stage / "lane" / "runs", "/work/lane/runs", True),
        jail.Bind(stage / "kit", "/work/kit", False),
        jail.Bind(stage / "cfg", "/home/team/.t8", False),
    )
    argv = jail.jail_argv(spec, ["/bin/true"], cli=cli, venv=venv)
    assert ("--bind", str(stage / "lane" / "runs"), "/work/lane/runs") in _binds(argv)


def test_duplicate_targets_are_refused_and_the_home_bind_is_deduplicated(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    twice = _spec(
        stage,
        jail.Bind(stage / "kit", "/work/kit", False),
        jail.Bind(stage / "kit2", "/work/kit", False),
    )
    with pytest.raises(jail.JailError, match="twice"):
        jail.jail_argv(twice, ["/bin/true"], cli=cli, venv=venv)
    # Task 28 lists "home rw -> /home/team" among the binds; the identical bind is accepted once.
    same_home = _spec(
        stage,
        jail.Bind(stage / "home", "/home/team", True),
        jail.Bind(stage / "lane", "/work/lane", True),
    )
    binds = _binds(jail.jail_argv(same_home, ["/bin/true"], cli=cli, venv=venv))
    assert [b for b in binds if b[2] == "/home/team"] == [
        ("--bind", str(stage / "home"), "/home/team")
    ]
    other_home = _spec(stage, jail.Bind(stage / "elsewhere", "/home/team", True))
    with pytest.raises(jail.JailError):
        jail.jail_argv(other_home, ["/bin/true"], cli=cli, venv=venv)


def test_jail_argv_unsets_host_plumbing_and_sets_no_secret(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    argv = jail.jail_argv(_spec(root / "tokabc"), ["/bin/true"], cli=cli, venv=venv)
    pairs = set(zip(argv, argv[1:], strict=False))
    assert ("--unsetenv", "XDG_RUNTIME_DIR") in pairs
    assert ("--unsetenv", "DBUS_SESSION_BUS_ADDRESS") in pairs
    assert ("--unsetenv", "INVOCATION_ID") in pairs  # systemd-run injects it into the scope
    setenv = [argv[i + 1] for i, item in enumerate(argv) if item == "--setenv"]
    assert setenv == ["HOME"]  # values on argv are world-readable; nothing secret goes there


def test_jail_argv_refuses_an_empty_inner_command_and_a_unit_with_the_team(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    with pytest.raises(jail.JailError):
        jail.jail_argv(_spec(root / "tokabc"), [], cli=cli, venv=venv)
    with pytest.raises(jail.JailError, match="absolute"):
        jail.jail_argv(_spec(root / "tokabc"), ["true"], cli=cli, venv=venv)
    with pytest.raises(jail.JailError, match="absolute"):
        jail.jail_argv(_spec(root / "tokabc"), ["--bind", "/", "/"], cli=cli, venv=venv)
    with pytest.raises(jail.JailError):
        jail.jail_argv(
            _spec(root / "tokabc"), ["/bin/true"], cli=cli, venv=venv, unit="t8-team-07-x"
        )
    with pytest.raises(jail.JailError):
        jail.jail_argv(
            _spec(root / "tokabc"), ["/bin/true"], cli=cli, venv=venv, unit="bad unit;rm"
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"cpus": ()},
        {"cpus": (-1,)},
        {"cpus": (6, 6)},
        {"cpus": (True,)},
        {"memory_max": "8GB"},
        {"memory_max": "lots"},
        {"cpu_quota": "200"},
        {"cpu_quota": "0%"},
        {"workdir": "/home/team"},
        {"team": ""},
        {"team": "Team 07"},
    ],
)
def test_jail_spec_validation(tmp_path, changes):
    base = {
        "team": "team-07",
        "stage": tmp_path / "s",
        "cpus": CPUS,
        "memory_max": "8G",
        "cpu_quota": "200%",
        "binds": (),
    }
    base.update(changes)
    with pytest.raises(ValueError):
        jail.JailSpec(**base)


def test_jail_spec_is_frozen(tmp_path):
    spec = _spec(tmp_path / "s")
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.team = "team-08"  # type: ignore[misc]


def test_ensure_blanks_creates_empty_read_only_blanks_and_refuses_anything_else(tmp_path):
    root = tmp_path / "stage-root"
    blank_file, blank_dir = jail.ensure_blanks(root)
    assert blank_file.stat().st_size == 0 and stat.S_IMODE(blank_file.stat().st_mode) == 0o444
    assert not any(blank_dir.iterdir()) and stat.S_IMODE(blank_dir.stat().st_mode) == 0o555
    assert jail.ensure_blanks(root) == (blank_file, blank_dir)  # idempotent
    blank_dir.chmod(0o755)
    (blank_dir / "agent.md").write_text("x")
    with pytest.raises(jail.JailError, match="empty directory"):
        jail.ensure_blanks(root)
    (blank_dir / "agent.md").unlink()
    blank_dir.chmod(0o555)
    blank_file.chmod(0o644)
    blank_file.write_text("{}")
    with pytest.raises(jail.JailError, match="empty regular file"):
        jail.ensure_blanks(root)


def test_assert_jail_ready_requires_the_blanks(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    for sub in ("home", "kit", "data", "lane", "clock", "cfg"):
        (stage / sub).mkdir(parents=True)
    with pytest.raises(jail.JailError, match="blank"):
        jail.assert_jail_ready(_spec(stage), cli=cli, venv=venv)
    jail.ensure_blanks()
    jail.assert_jail_ready(_spec(stage), cli=cli, venv=venv)


@pytest.mark.parametrize(
    "plant",
    [
        lambda claude, lane: claude.symlink_to(lane),
        lambda claude, lane: (claude.mkdir(), (claude / "config.toml").symlink_to(lane / "s")),
        lambda claude, lane: (claude.mkdir(), (claude / "hooks").symlink_to(lane)),
        lambda claude, lane: (claude.mkdir(), (claude / "AGENTS.md").mkdir()),
        lambda claude, lane: (claude.mkdir(), (claude / "agents").write_text("not a dir")),
        lambda claude, lane: claude.write_text("~/.codex as a regular file"),
    ],
)
def test_assert_home_untampered_refuses_planted_paths(tmp_path, plant):
    stage = tmp_path / "tok"
    lane = stage / "lane"
    lane.mkdir(parents=True)
    claude = stage / "home" / ".codex"
    claude.parent.mkdir()
    jail.assert_home_untampered(stage)  # a fresh HOME is clean
    plant(claude, lane)
    with pytest.raises(jail.JailError, match="tampering"):
        jail.assert_home_untampered(stage)


def test_assert_home_untampered_accepts_a_used_home(tmp_path):
    stage = tmp_path / "tok"
    claude = stage / "home" / ".codex"
    (claude / "projects" / "-work").mkdir(parents=True)
    (claude / "projects" / "-work" / "s.jsonl").write_text("{}")
    (claude / "agents").mkdir()
    (claude / "settings.json").write_text("")
    (stage / "home" / ".t8").mkdir()  # the cfg mount point bwrap left behind
    jail.assert_home_untampered(stage)


@pytest.mark.parametrize(
    "plant",
    [
        lambda mount, lane: mount.symlink_to("../lane"),
        lambda mount, lane: mount.symlink_to(lane),
        lambda mount, lane: mount.symlink_to(lane / "missing"),
        lambda mount, lane: mount.write_text("a file"),
    ],
    ids=["relative-symlink", "absolute-symlink", "dangling-symlink", "regular-file"],
)
def test_assert_home_untampered_refuses_a_tampered_cfg_mount_point(tmp_path, plant):
    """The cfg is bound read-only at /home/team/.t8, whose mount point stage/home/.t8 sits in the
    team-writable HOME. bwrap follows a symlink there, so it must be absent or a real directory."""

    stage = tmp_path / "tok"
    lane = stage / "lane"
    lane.mkdir(parents=True)
    (stage / "home").mkdir()
    jail.assert_home_untampered(stage)  # absent: bwrap creates it
    plant(stage / "home" / ".t8", lane)
    with pytest.raises(jail.JailError, match="tampering: .*cfg mount point"):
        jail.assert_home_untampered(stage)


@pytest.mark.parametrize(
    ("target", "link"),
    [("/home/team/notes", "notes"), ("/home/team/a/b", "a"), ("/home/team/a/b", "a/b")],
)
def test_assert_home_untampered_refuses_symlinked_mount_points_of_home_binds(
    tmp_path, target, link
):
    stage = tmp_path / "tok"
    (stage / "lane").mkdir(parents=True)
    (stage / "home").mkdir()
    binds = (jail.Bind(stage / "lane", "/work/lane", True), jail.Bind(stage / "x", target, False))
    jail.assert_home_untampered(stage, binds=binds)  # absent mount points are fine
    planted = stage / "home" / link
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.symlink_to(stage / "lane")
    with pytest.raises(jail.JailError, match=f"tampering: .*mount point of {target}"):
        jail.assert_home_untampered(stage, binds=binds)
    planted.unlink()
    planted.mkdir()
    jail.assert_home_untampered(stage, binds=binds)  # real directories are fine
    # Binds outside the HOME have their mount points in the read-only jail root, not here.
    (stage / "home" / "work").symlink_to(stage / "lane")
    jail.assert_home_untampered(stage, binds=binds)


@pytest.mark.parametrize("planted", ["cfg-mount-point", "home-bind-mount-point"])
def test_run_in_jail_refuses_a_tampered_mount_point_before_bwrap(tmp_path, monkeypatch, planted):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tokabc"
    for sub in ("home", "kit", "data", "lane", "clock", "cfg"):
        (stage / sub).mkdir(parents=True)
    binds = _spec(stage).binds
    if planted == "cfg-mount-point":
        (stage / "home" / ".t8").symlink_to("../../work/lane")
        reason = "cfg mount point"
    else:
        binds = (*binds, jail.Bind(stage / "kit", "/home/team/notes", False))
        (stage / "home" / "notes").symlink_to(stage / "lane")
        reason = "mount point of /home/team/notes"

    def never(*args, **kwargs):
        raise AssertionError("bwrap must not run")

    monkeypatch.setattr(jail.subprocess, "run", never)
    with pytest.raises(jail.JailError, match=f"tampering: .*{reason}"):
        jail.run_in_jail(_spec(stage, *binds), ["/bin/true"], cli=cli, venv=venv)


def test_verify_pinned_cli_reads_the_toolchain_record(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, _, _ = _toolchain(root)
    record = tmp_path / "toolchain.json"
    entry = {"version": "0.163.0", "path": str(cli), "sha256": jail.sha256_file(cli)}
    record.write_text(json.dumps({"cli": entry}))
    assert jail.verify_pinned_cli(cli, version="0.163.0", toolchain=record) == entry["sha256"]
    with pytest.raises(jail.JailError, match="codex-2.1.290"):
        jail.verify_pinned_cli(cli, version="2.1.290", toolchain=record)
    for broken in ({}, {"cli": {}}, {"cli": dict(entry, sha256="xyz")}, ["cli"]):
        record.write_text(json.dumps(broken))
        with pytest.raises(jail.JailError):
            jail.verify_pinned_cli(cli, version="0.163.0", toolchain=record)
    with pytest.raises(jail.JailError, match="toolchain record"):
        jail.verify_pinned_cli(cli, version="0.163.0", toolchain=tmp_path / "missing.json")


def test_verify_pinned_cli_refuses_a_symlinked_pin(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, _, _ = _toolchain(root)
    real = tmp_path / "real-claude"
    real.write_bytes(cli.read_bytes())
    cli.chmod(0o755)
    cli.unlink()
    cli.symlink_to(real)
    record = tmp_path / "toolchain.json"
    record.write_text(
        json.dumps(
            {"cli": {"version": "0.163.0", "path": str(cli), "sha256": jail.sha256_file(real)}}
        )
    )
    with pytest.raises(jail.JailError, match="pinned copy"):
        jail.verify_pinned_cli(cli, version="0.163.0", toolchain=record)


def test_venv_python_home_reads_pyvenv_cfg(tmp_path):
    cli, venv, python_dir = _toolchain(tmp_path)
    assert jail.venv_python_home(venv) == python_dir
    (venv / "pyvenv.cfg").unlink()
    with pytest.raises(jail.JailError):
        jail.venv_python_home(venv)
    (venv / "pyvenv.cfg").write_text("home = relative/bin\n")
    with pytest.raises(jail.JailError):
        jail.venv_python_home(venv)


# --- token_env -------------------------------------------------------------------------------


def _secrets(tmp_path: Path, *, mode: int = 0o600, content: str = TOKEN + "\n") -> Path:
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / "oauth_token"
    path.write_text(content, encoding="ascii")
    path.chmod(mode)
    return directory


def test_token_env_reads_a_private_token(tmp_path):
    assert jail.token_env(_secrets(tmp_path)) == {"T8_RELAY_CAPABILITY": TOKEN}


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o400, 0o700, 0o666])
def test_token_env_refuses_any_mode_but_0600(tmp_path, mode):
    with pytest.raises(jail.TokenError) as excinfo:
        jail.token_env(_secrets(tmp_path, mode=mode))
    assert TOKEN not in str(excinfo.value)
    assert "0600" in str(excinfo.value)


def test_token_env_refuses_a_symlink(tmp_path):
    real = _secrets(tmp_path)
    linked = tmp_path / "linked"
    linked.mkdir(mode=0o700)
    (linked / "oauth_token").symlink_to(real / "oauth_token")
    with pytest.raises(jail.TokenError):
        jail.token_env(linked)


def test_token_env_missing_is_its_own_error(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    with pytest.raises(jail.TokenMissing):
        jail.token_env(empty)
    with pytest.raises(jail.TokenMissing):
        jail.token_env(tmp_path / "does-not-exist")


@pytest.mark.parametrize("content", ["", "\n", "two words\n", "a\nb\n", "tok\x00en\n", "é" * 40])
def test_token_env_refuses_a_malformed_token(tmp_path, content):
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o700)
    path = directory / "oauth_token"
    path.write_bytes(content.encode("utf-8"))
    path.chmod(0o600)
    with pytest.raises(jail.TokenError) as excinfo:
        jail.token_env(directory)
    if content.strip():
        assert content.strip() not in str(excinfo.value)


def test_token_env_refuses_a_group_writable_directory(tmp_path):
    directory = _secrets(tmp_path)
    directory.chmod(0o770)
    with pytest.raises(jail.TokenError):
        jail.token_env(directory)


def test_token_env_honours_the_override_variable(tmp_path, monkeypatch):
    monkeypatch.setenv(jail.SECRETS_ENV, str(_secrets(tmp_path)))
    assert jail.token_env()["T8_RELAY_CAPABILITY"] == TOKEN
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    monkeypatch.setenv(jail.SECRETS_ENV, str(empty))
    with pytest.raises(jail.TokenMissing):
        jail.token_env()


# --- pin_cli ---------------------------------------------------------------------------------


def _versions(tmp_path: Path, payload: bytes = b"\x7fELF fake claude 0.163.0") -> Path:
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "0.163.0").write_bytes(payload)
    (versions / "0.163.0").chmod(0o755)
    return versions


def test_pin_cli_copies_read_only_and_returns_the_sha(tmp_path):
    versions = _versions(tmp_path)
    path, digest = jail.pin_cli("0.163.0", source_dir=versions, stage_root=tmp_path / "stage")
    assert path == tmp_path / "stage" / "bin" / "codex-0.163.0"
    assert digest == hashlib.sha256(b"\x7fELF fake claude 0.163.0").hexdigest()
    assert path.read_bytes() == (versions / "0.163.0").read_bytes()
    assert path.stat().st_mode & 0o777 == 0o555
    assert (tmp_path / "stage").stat().st_mode & 0o777 == 0o700


def test_pin_cli_is_idempotent_and_never_overwrites_a_different_pin(tmp_path):
    versions = _versions(tmp_path)
    first = jail.pin_cli("0.163.0", source_dir=versions, stage_root=tmp_path / "stage")
    assert jail.pin_cli("0.163.0", source_dir=versions, stage_root=tmp_path / "stage") == first
    (versions / "0.163.0").write_bytes(b"an auto-update replaced me")
    with pytest.raises(jail.PinnedCliMismatch):
        jail.pin_cli("0.163.0", source_dir=versions, stage_root=tmp_path / "stage")
    assert first[0].read_bytes() == b"\x7fELF fake claude 0.163.0"


@pytest.mark.parametrize("version", ["2.1", "latest", "0.163.0/../x", "../0.163.0", ""])
def test_pin_cli_refuses_a_malformed_version(tmp_path, version):
    with pytest.raises(ValueError):
        jail.pin_cli(version, source_dir=_versions(tmp_path), stage_root=tmp_path / "stage")


def test_pin_cli_refuses_a_missing_source(tmp_path):
    with pytest.raises(FileNotFoundError):
        jail.pin_cli("2.1.288", source_dir=_versions(tmp_path), stage_root=tmp_path / "stage")


def test_verify_cli(tmp_path):
    path, digest = jail.pin_cli(
        "0.163.0", source_dir=_versions(tmp_path), stage_root=tmp_path / "stage"
    )
    jail.verify_cli(path, digest)
    with pytest.raises(jail.JailError, match="sha256"):
        jail.verify_cli(path, "f" * 64)


# --- uv.lock pins and the jail venv ------------------------------------------------------------

_LOCK = """
version = 1
requires-python = ">=3.13"

[[package]]
name = "numpy"
version = "2.2.6"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://example.invalid/numpy.whl" }]

[[package]]
name = "pandas"
version = "2.3.3"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version >= '3.14' and sys_platform == 'win32'",
                      "python_full_version >= '3.14' and sys_platform != 'win32'"]
wheels = [{ url = "https://example.invalid/pandas-2.whl" }]

[[package]]
name = "pandas"
version = "3.0.0"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version < '3.14'"]
wheels = [{ url = "https://example.invalid/pandas-3.whl" }]

[[package]]
name = "tzdata"
version = "2025.2"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://example.invalid/tzdata.whl" }]

[[package]]
name = "tinydep"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://example.invalid/tinydep.tar.gz" }

[[package]]
name = "crypto-trade"
version = "0.1.0"
source = { editable = "." }
"""


def test_lock_pins_reads_versions_and_markers(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(_LOCK)
    pins = jail.lock_pins(lock, packages=("numpy", "pandas"))
    assert pins.requirements == (
        "numpy==2.2.6",
        "pandas==2.3.3 ; (python_full_version >= '3.14' and sys_platform == 'win32') or "
        "(python_full_version >= '3.14' and sys_platform != 'win32')",
        "pandas==3.0.0 ; (python_full_version < '3.14')",
    )
    assert "tzdata==2025.2" in pins.constraints
    assert not any(line.startswith("crypto-trade") for line in pins.constraints)
    assert pins.sdist_only == ("tinydep",)  # the only registry package without a wheel
    with pytest.raises(jail.JailError, match="lightgbm"):
        jail.lock_pins(lock, packages=("numpy", "lightgbm"))


def test_lock_pins_on_the_real_lock_match_the_organizer_environment():
    from importlib import metadata

    pins = jail.lock_pins()
    for name in jail.VENV_PACKAGES:
        lines = [line for line in pins.requirements if line.split("==")[0] == name]
        assert lines, name
        installed = metadata.version(name)
        assert any(line.split("==")[1].split(" ;")[0] == installed for line in lines), name
    assert not any("crypto-trade" in line or "crypto_trade" in line for line in pins.constraints)


class _FakeRun:
    """Records uv invocations and fakes their effects on disk. ``uv pip install`` lays down a
    small ``site-packages`` (``installed``: file -> source). ``python -m compileall`` and the
    bytecode check run for real, on this interpreter (``lazy`` names the compileall runs --
    ``"stdlib"``, ``"venv"`` -- whose success is faked without compiling anything)."""

    def __init__(self, interpreter: Path, *, installed=None, lazy: frozenset[str] = frozenset()):
        self.interpreter = interpreter
        self.installed = {"t8pkg/__init__.py": "VALUE = 1\n"} if installed is None else installed
        self.lazy = lazy
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        kwargs.pop("check", None)
        out = ""
        if argv[:3] == ["uv", "python", "find"]:
            out = str(self.interpreter) + "\n"
        elif argv[:2] == ["uv", "venv"]:
            dest = Path(argv[-1])
            (dest / "bin").mkdir(parents=True)
            python = argv[argv.index("--python") + 1]
            (dest / "pyvenv.cfg").write_text(f"home = {Path(python).parent}\n")
            (dest / "bin" / "python").symlink_to(python)
        elif argv[:3] == ["uv", "pip", "install"]:
            venv = Path(argv[argv.index("--python") + 1]).parent.parent
            site = venv / "lib" / f"python{jail.PYTHON_VERSION}" / "site-packages"
            for name, source in self.installed.items():
                (site / name).parent.mkdir(parents=True, exist_ok=True)
                (site / name).write_text(source)
        elif argv[:3] == ["uv", "pip", "freeze"]:
            out = "numpy==2.2.6\npandas==3.0.0\n"
        elif "compileall" in argv:
            if ("venv" if argv[1:2] == ["-I"] else "stdlib") in self.lazy:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.run([sys.executable, *argv[1:]], check=False, **kwargs)
        elif "-c" in argv and argv[argv.index("-c") + 1] == jail.BYTECODE_CHECK:
            return subprocess.run([sys.executable, *argv[1:]], check=False, **kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")


def _thaw(root: Path) -> None:
    """Give write bits back so pytest can clean the tmp tree (build_jail_venv freezes it)."""

    for directory, subdirs, files in os.walk(root):
        for name in (*subdirs, *files):
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(path.lstat().st_mode | 0o200)
    if root.exists():
        root.chmod(root.stat().st_mode | 0o200)


def test_build_jail_venv_pins_from_the_lock_and_never_installs_the_project(tmp_path, request):
    request.addfinalizer(lambda: _thaw(tmp_path / "stage"))
    source = tmp_path / "uv-python" / "cpython-3.13.99-linux-x86_64-gnu"
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "python3.13").write_bytes(b"python")
    (source / "lib").mkdir()
    (source / "lib" / "libpython3.13.so").write_bytes(b"lib")
    run = _FakeRun(source / "bin" / "python3.13")
    dest = tmp_path / "stage" / "venv"
    out = jail.build_jail_venv(dest, run=run)
    assert out == dest
    copied = tmp_path / "stage" / "python" / "cpython-3.13.99-linux-x86_64-gnu"
    assert (copied / "lib" / "libpython3.13.so").read_bytes() == b"lib"
    # Frozen: nothing in either tree can be written after the shas are recorded.
    for tree in (copied, dest):
        for path in (tree, *tree.rglob("*")):
            if not path.is_symlink():
                assert path.lstat().st_mode & 0o222 == 0, path
    venv_call = next(call for call in run.calls if call[:2] == ["uv", "venv"])
    assert venv_call[venv_call.index("--python") + 1] == str(copied / "bin" / "python3.13")
    install = next(call for call in run.calls if call[:3] == ["uv", "pip", "install"])
    for flag in ("--no-config", "--compile-bytecode"):
        assert flag in install
    # uv sync cannot build this venv, so it compiles its own bytecode and checks every .pyc
    site = dest / "lib" / f"python{jail.PYTHON_VERSION}" / "site-packages"
    compiled = [call for call in run.calls if "compileall" in call and call[1:2] == ["-I"]]
    assert compiled == [
        [str(dest / "bin" / "python"), "-I", "-m", "compileall", "-q", "-j", "0",
         "-x", jail.BYTECODE_EXCLUDE, str(site)]
    ]  # fmt: skip
    assert (site / "t8pkg" / "__pycache__").is_dir()
    assert any(jail.BYTECODE_CHECK in call for call in run.calls)
    pairs = set(zip(install, install[1:], strict=False))
    assert ("--link-mode", "copy") in pairs
    # Wheels only, bar the lock's own sdist-only packages (each one reviewed).
    assert ("--only-binary", ":all:") in pairs
    exempt = [install[i + 1] for i, item in enumerate(install) if item == "--no-binary"]
    assert exempt == list(jail.lock_pins().sdist_only)
    assert set(exempt) <= jail.REVIEWED_SDIST_ONLY
    requirements = Path(install[install.index("-r") + 1]).read_text().splitlines()
    names = {line.split("==")[0] for line in requirements}
    assert names == set(jail.VENV_PACKAGES)
    constraints = Path(install[install.index("-c") + 1]).read_text()
    assert "crypto-trade" not in constraints and "crypto_trade" not in constraints
    assert not any("-e" == item or item == "." for item in install)
    verify = [call for call in run.calls if call[0] == str(dest / "bin" / "python")]
    assert any("crypto_trade" in " ".join(call) for call in verify)


def _uv_python(tmp_path: Path) -> Path:
    source = tmp_path / "uv-python" / "cpython-3.13.99-linux-x86_64-gnu"
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "python3.13").write_bytes(b"python")
    stdlib = source / "lib" / "python3.13"
    stdlib.mkdir(parents=True)
    (stdlib / "t8stdlib.py").write_text("X = 2\n")
    (stdlib / "test").mkdir()
    (stdlib / "test" / "bad.py").write_text("def broken(:\n")  # excluded, like CPython's own
    return source / "bin" / "python3.13"


def test_build_jail_venv_compiles_both_trees_for_real(tmp_path, request):
    """Polish (Task 25): every source of the copied stdlib and the venv bar the exclusions holds a
    current .pyc when the build returns -- compiled and checked, never left to the first import."""

    request.addfinalizer(lambda: _thaw(tmp_path / "stage"))
    run = _FakeRun(_uv_python(tmp_path))
    dest = tmp_path / "stage" / "venv"
    jail.build_jail_venv(dest, run=run)
    stdlib = tmp_path / "stage" / "python" / "cpython-3.13.99-linux-x86_64-gnu" / "lib"
    site = dest / "lib" / f"python{jail.PYTHON_VERSION}" / "site-packages"
    for source in (stdlib / "python3.13" / "t8stdlib.py", site / "t8pkg" / "__init__.py"):
        assert Path(importlib.util.cache_from_source(str(source))).is_file(), source
    assert not (stdlib / "python3.13" / "test" / "__pycache__").exists()  # excluded


def test_build_jail_venv_refuses_sources_left_without_bytecode(tmp_path, request):
    """A compileall that reports success yet leaves a source uncompiled -- or a source that does
    not compile -- stops the build before the trees are frozen."""

    for case in ("a", "b", "c"):
        request.addfinalizer(lambda case=case: _thaw(tmp_path / case))
    for case, lazy in (("a", frozenset({"venv"})), ("c", frozenset({"stdlib"}))):
        run = _FakeRun(_uv_python(tmp_path / case), lazy=lazy)
        with pytest.raises(jail.JailError, match=r"1 source\(s\) of the jail venv have no curr"):
            jail.build_jail_venv(tmp_path / case / "stage" / "venv", run=run)
    broken = _FakeRun(_uv_python(tmp_path / "b"), installed={"t8bad/__init__.py": "def x(:\n"})
    with pytest.raises(jail.JailError, match="jail venv compileall failed"):
        jail.build_jail_venv(tmp_path / "b" / "stage" / "venv", run=broken)


def test_build_jail_venv_refuses_an_unreviewed_sdist_only_package(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(
        jail.UV_LOCK.read_text(encoding="utf-8")
        + '\n[[package]]\nname = "native-thing"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://example.invalid/native-thing.tar.gz" }\n',
        encoding="utf-8",
    )
    run = _FakeRun(tmp_path / "py")
    with pytest.raises(jail.JailError, match="native-thing"):
        jail.build_jail_venv(tmp_path / "stage" / "venv", lock_path=lock, run=run)
    assert run.calls == []  # refused before anything ran


def test_build_jail_venv_refuses_to_overwrite(tmp_path):
    dest = tmp_path / "venv"
    dest.mkdir()
    (dest / "something").write_text("x")
    with pytest.raises(FileExistsError):
        jail.build_jail_venv(dest, run=_FakeRun(tmp_path / "py"))


def test_tree_sha256_sees_content_modes_and_links(tmp_path):
    root = tmp_path / "t"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f").write_text("1")
    (root / "l").symlink_to("a/f")
    first = jail.tree_sha256(root)
    assert first == jail.tree_sha256(root)
    (root / "a" / "f").chmod(0o600)
    second = jail.tree_sha256(root)
    assert second != first
    (root / "a" / "f").write_text("2")
    assert jail.tree_sha256(root) != second


def test_write_private_json_is_atomic_and_private(tmp_path):
    path = tmp_path / "private" / "toolchain.json"
    jail.write_private_json(path, {"cli": {"sha256": "ab"}})
    assert json.loads(path.read_text()) == {"cli": {"sha256": "ab"}}
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    with pytest.raises(ValueError):
        jail.write_private_json(path, {"bad": float("nan")})
    assert json.loads(path.read_text()) == {"cli": {"sha256": "ab"}}


# --- the real jail around /bin/sh (no model) ---------------------------------------------------

_HAVE_JAIL = all(shutil.which(name) for name in ("systemd-run", "bwrap", "taskset")) and (
    subprocess.run(  # noqa: S603
        ["systemctl", "--user", "show-environment"], capture_output=True, check=False
    ).returncode
    == 0
)


@pytest.mark.skipif(not _HAVE_JAIL, reason="systemd-run --user, bwrap or taskset missing")
def test_jail_smoke_namespaces_binds_and_writability(tmp_path, monkeypatch):
    root = _stage_root(tmp_path, monkeypatch)
    cli, venv, _ = _toolchain(root)
    stage = root / "tok0123456789"
    for sub in ("home", "kit", "data", "lane", "clock", "cfg"):
        (stage / sub).mkdir(parents=True)
    (stage / "data" / "MANIFEST.json").write_text("{}")
    # Content a previous segment left in the private HOME: covered, never read.
    (stage / "home" / ".codex" / "agents").mkdir(parents=True)
    (stage / "home" / ".codex" / "config.toml").write_text('model = "planted"')
    (stage / "home" / ".codex" / "agents" / "scout.md").write_text("planted agent")
    sibling = root / "tokother"
    (sibling / "lane").mkdir(parents=True)
    (sibling / "lane" / "CANARY").write_text("sibling")
    script = (
        "echo pid=$$; "
        "ls /proc | grep -E '^[0-9]+$' | wc -l | sed 's/^/procs=/'; "
        "cat /proc/self/status | grep Cpus_allowed_list; "
        "hostname 2>/dev/null || cat /proc/sys/kernel/hostname; "
        "touch /work/lane/ok && echo lane=rw; "
        "touch /work/kit/x 2>/dev/null && echo kit=rw || echo kit=ro; "
        "touch /opt/t8/release/bin/codex 2>/dev/null && echo cli=rw || echo cli=ro; "
        "test -e /work/data/MANIFEST.json && echo data=present; "
        f"test -e {sibling} && echo sibling=visible || echo sibling=absent; "
        f"test -e {Path.home() / '.codex'} && echo claude=visible || echo claude=absent; "
        f"test -e {REPO} && echo repo=visible || echo repo=absent; "
        "echo home=$HOME; echo xdg=${XDG_RUNTIME_DIR:-unset}; "
        "echo invocation=${INVOCATION_ID:-unset}; "
        "touch /work/x 2>/dev/null && echo work=rw || echo work=ro; "
        "touch /x 2>/dev/null && echo root=rw || echo root=ro; "
        "touch /home/team/ok && echo home=rw; touch /tmp/ok && echo tmp=rw; "
        "echo a | awk '{print \"awk=ok\"}'; "
        "echo settings=$(wc -c < /home/team/.codex/config.toml); "
        "echo agents=$(ls -A /home/team/.codex/agents | wc -l); "
        "for f in config.toml AGENTS.md; do "
        "  ( echo x > /home/team/.codex/$f ) 2>/dev/null && echo plant-$f=ok || echo plant-$f=no; "
        "done; "
        "for d in agents skills plugins hooks rules memories; do "
        "  touch /home/team/.codex/$d/x 2>/dev/null && echo plant-$d=ok || echo plant-$d=no; "
        "done; "
        "mkdir -p /home/team/.codex/sessions && touch /home/team/.codex/sessions/t "
        "&& echo sessions=rw"
    )
    completed = jail.run_in_jail(
        _spec(stage), ["/bin/sh", "-c", script], cli=cli, venv=venv, timeout=60
    )
    assert completed.returncode == 0, completed.stderr
    out = completed.stdout
    assert "pid=2" in out or "pid=1" in out  # a fresh PID namespace
    procs = int(next(line for line in out.splitlines() if line.startswith("procs="))[6:])
    assert procs < 10  # only the jail's own processes are visible
    assert f"Cpus_allowed_list:\t{_kernel_cpu_list(CPUS)}" in out
    assert "lane=rw" in out and "kit=ro" in out and "cli=ro" in out
    assert "data=present" in out
    assert "sibling=absent" in out and "claude=absent" in out and "repo=absent" in out
    assert "home=/home/team" in out and "xdg=unset" in out and "invocation=unset" in out
    # A write outside the lane, HOME and /tmp fails instead of vanishing with the session.
    assert "work=ro" in out and "root=ro" in out
    assert "home=rw" in out and "tmp=rw" in out
    assert "awk=ok" in out  # /etc/alternatives is bound
    # The protective binds: planted configuration is shadowed, nothing new can be planted, and
    # session transcripts (needed by --resume) stay writable.
    assert "settings=0" in out and "agents=0" in out
    for name in (*jail.PROTECTED_CODEX_FILES, *jail.PROTECTED_CODEX_DIRS):
        assert f"plant-{name}=no" in out, name
    assert "sessions=rw" in out
    assert (stage / "home" / ".codex" / "config.toml").read_text() == (
        'model = "planted"'
    )  # untouched on the host: covered, not edited
    blank_file, blank_dir = jail.blank_paths()
    assert blank_file.stat().st_size == 0 and not any(blank_dir.iterdir())
    assert (stage / "lane" / "ok").exists()
    assert os.environ.get("XDG_RUNTIME_DIR")  # host plumbing reached systemd-run, not the jail
