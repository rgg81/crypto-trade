"""The closed environment of a team's agent. Everything it can see comes from ``STAGE``.

No network, no variables of ours, no path that says what this is, 2 GB for each program.
"""

from __future__ import annotations

import compileall
import hashlib
import re
import shutil
import subprocess
import time
from pathlib import Path

import run_v63_hermes_tournament as v63
from v73_gate import Gate
from v73_inside import PORT

HOST = "token-plan.ap-southeast-1.maas.aliyuncs.com"
OLD_STAGE = Path.home() / ".top40v65-stage"  # its Python has every package the teams use
INSIDE = Path(__file__).with_name("v73_inside.py")
# V67 used ~/.book-lab while its field ran; V68 gets its own neutral stage so two editions
# never share a live stage (prepare() replaces ~/.book-lab/kit in place — V68 must not).
STAGE = Path.home() / ".desk-lab3"
v63.STAGE_ROOT = STAGE
v63.TEAM_CONFIG_YAML = "\n".join(
    line for line in v63.TEAM_CONFIG_YAML.split("\n") if not line.lstrip().startswith("#")
)

# 2 GB a program; more gives a MemoryError. If memory runs out anyway, a team's program goes first.
LIMIT = ["choom", "-n", "1000", "--", "prlimit", f"--data={2 << 30}", "--"]
# A program inside can read the variables that the jail itself was started with.
NOTHING = {"PATH": "/usr/bin:/bin"}


def jail(stage: Path, *, kit: Path, data: Path, home: Path, command: list[str]) -> list[str]:
    me, venv, python = Path.home(), STAGE / "venv", STAGE / "python"
    out = f"http://127.0.0.1:{PORT}"
    environment = {
        "HOME": me,
        "HERMES_HOME": me / ".hermes",
        "PATH": f"{venv / 'bin'}:/usr/bin:/bin",
        "PYTHONPATH": "/work/kit",
        "PYTHONDONTWRITEBYTECODE": 1,
        # Plain http, so that the gate can read the request; the gate itself uses https.
        "ALIBABA_TOKEN_PLAN_BASE_URL": f"http://{HOST}/compatible-mode/v1",
    } | {f"{name}_NUM_THREADS": 1 for name in ("OMP", "OPENBLAS", "MKL", "NUMEXPR")}
    environment |= dict.fromkeys(("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"), out)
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


def run_jailed(argv: list[str], log: Path, seconds: float) -> int:
    """Run ``argv`` and add its output to ``log`` through a pipe: the log itself stays outside."""

    with log.open("a") as out:
        writer = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=out)
        try:
            return subprocess.run(
                argv, env=NOTHING, stdin=subprocess.DEVNULL, stdout=writer.stdin,
                stderr=subprocess.STDOUT, timeout=seconds,
            ).returncode  # fmt: skip
        except subprocess.TimeoutExpired:
            return 124
        finally:
            writer.stdin.close()
            writer.wait()


def run_agent(
    stage: Path, *, kit: Path, data: Path, home: Path, prompt: str, model: str, cpu: int,
    seconds: int, log: Path,
) -> tuple[int, float, list[str]]:  # fmt: skip
    """One agent session. Returns its exit code, its duration and what the gate took away."""

    (stage / "prompt.md").write_text(prompt)
    (home / ".hermes/config.yaml").write_text(v63.team_config_text(max(120, seconds - 120), model))
    (stage / "gate.sock").unlink(missing_ok=True)
    gate = Gate(stage / "gate.sock", host=HOST, key=v63.host_alibaba_key(), model=model)
    agent = [
        str(v63.HERMES_LAUNCHER), "chat", "--oneshot", "--query-file", "/work/prompt.md",
        "--model", model, "--provider", "alibaba-token-plan", "--reasoning", "max",
        "--format", "stream-json", "--toolsets", "terminal,file,code_execution,todo",
        "--max-turns", "600", "--in", "/work/lane", "--ignore-rules", "--yolo",
    ]  # fmt: skip
    argv = ["taskset", "-c", str(cpu), *jail(stage, kit=kit, data=data, home=home, command=agent)]
    with log.open("a") as out:
        out.write(f"\n=== {v63.utc_now()} model {model}, cpu {cpu}, {seconds} s ===\n")
    started = time.monotonic()
    try:
        code = run_jailed(argv, log, seconds + 180)
    finally:
        gate.shutdown()
        gate.server_close()
    return code, time.monotonic() - started, gate.refused + sorted(gate.removed)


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
        _toolchain(OLD_STAGE)
    shutil.copyfile(INSIDE, STAGE / "gate.py")
    if not (STAGE / "kit").exists() or digest(STAGE / "kit") != digest(kit):
        shutil.rmtree(STAGE / "kit", ignore_errors=True)
        shutil.copytree(kit, STAGE / "kit", ignore=shutil.ignore_patterns("__pycache__"))
    return STAGE / "kit"


def _toolchain(old: Path) -> None:
    """A copy of the Python that earlier teams used, with its own paths and compiled files."""

    skip = shutil.ignore_patterns("__pycache__", "t9-*")
    for name in ("python", "venv"):
        shutil.rmtree(STAGE / name, ignore_errors=True)
        shutil.copytree(old / name, STAGE / f"{name}.part", symlinks=True, ignore=skip)
    venv = STAGE / "venv.part"
    for folder in (
        p for p in (*venv.rglob("*"), venv, *STAGE.glob("python.part/**/*")) if p.is_dir()
    ):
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
    for name in ("python", "venv"):
        compileall.compile_dir(STAGE / name, quiet=2)
