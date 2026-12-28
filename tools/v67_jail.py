"""The closed environment of a team's agent: V65's, under names that say nothing.

Everything a team can see, also in its process and mount lists, comes from ``STAGE``.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

import run_v63_hermes_tournament as v63
import v65_gate as gate
import v65_jail

STAGE = Path.home() / ".book-lab"
v63.STAGE_ROOT = STAGE
v63.TEAM_CONFIG_YAML = "\n".join(
    line for line in v63.TEAM_CONFIG_YAML.split("\n") if not line.lstrip().startswith("#")
)

# 2 GB a program; more gives a MemoryError. If memory runs out anyway, a team's program goes first.
LIMIT = ["choom", "-n", "1000", "--", "prlimit", f"--data={2 << 30}", "--"]


def jail(stage: Path, *, kit: Path, data: Path, home: Path, command: list[str]) -> list[str]:
    me, venv, python = Path.home(), STAGE / "venv", STAGE / "python"
    environment = {
        "HOME": me,
        "HERMES_HOME": me / ".hermes",
        "PATH": f"{venv / 'bin'}:/usr/bin:/bin",
        "PYTHONPATH": "/work/kit",
        "PYTHONDONTWRITEBYTECODE": 1,
        "HTTPS_PROXY": f"http://127.0.0.1:{gate.PORT}",
        "https_proxy": f"http://127.0.0.1:{gate.PORT}",
    } | {f"{name}_NUM_THREADS": 1 for name in ("OMP", "OPENBLAS", "MKL", "NUMEXPR")}
    argv = [*LIMIT, "bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--clearenv"]
    for path in v63.SYSTEM_RO_BINDS:
        argv += ["--ro-bind", path, path]
    for path in v63.OPTIONAL_RO_BINDS:
        argv += ["--ro-bind-try", path, path]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--bind", str(home), str(me)]
    for path in (v63.HERMES_AGENT, v63.HERMES_TOOLS, venv, python):
        argv += ["--ro-bind", str(path), str(path)]
    argv += ["--dir", "/work", "--bind", str(stage / "lane"), "/work/lane"]
    for source, name in (
        (kit, "kit"),
        (data, "data"),
        (stage / "prompt.md", "prompt.md"),
        (STAGE / "gate.py", "gate.py"),
        (stage / "gate.sock", "gate.sock"),
    ):
        argv += ["--ro-bind", str(source), f"/work/{name}"]
    for name, value in environment.items():
        argv += ["--setenv", name, str(value)]
    argv += ["--chdir", "/work/lane", str(venv / "bin/python"), "/work/gate.py"]
    return argv + command


v65_jail.jail = jail
run_agent = v65_jail.run_agent


def digest(folder: Path) -> str:
    found = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        if "__pycache__" not in path.parts:
            found.update(str(path.relative_to(folder)).encode() + b"\0" + path.read_bytes())
    return found.hexdigest()


def prepare(kit: Path) -> Path:
    """The stage's own Python, proxy and kit. Returns the kit that the teams see."""

    STAGE.mkdir(mode=0o700, exist_ok=True)
    if not (STAGE / "venv").exists():
        _toolchain(v65_jail.STAGE)
    shutil.copyfile(gate.__file__, STAGE / "gate.py")
    if not (STAGE / "kit").exists() or digest(STAGE / "kit") != digest(kit):
        shutil.rmtree(STAGE / "kit", ignore_errors=True)
        shutil.copytree(kit, STAGE / "kit", ignore=shutil.ignore_patterns("__pycache__"))
    return STAGE / "kit"


def _toolchain(old: Path) -> None:
    """A copy of the Python that earlier teams used, with its own paths."""

    for name in ("python", "venv"):
        shutil.copytree(old / name, STAGE / f"{name}.part", symlinks=True)
    venv = STAGE / "venv.part"
    for folder in (venv, venv / "bin"):
        folder.chmod(0o755)
    link = venv / "bin/python"
    target = str(link.readlink()).replace(str(old), str(STAGE))
    link.unlink()
    link.symlink_to(target)
    for path in [venv / "pyvenv.cfg", *(p for p in (venv / "bin").iterdir() if not p.is_symlink())]:
        text = path.read_text()
        if (neutral := re.sub(r"\.top40v\d+-stage", STAGE.name, text)) != text:
            mode = path.stat().st_mode
            path.unlink()
            path.write_text(neutral)
            path.chmod(mode)
    (STAGE / "python.part").rename(STAGE / "python")
    venv.rename(STAGE / "venv")
