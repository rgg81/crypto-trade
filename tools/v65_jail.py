"""V63's jail for a team's agent, without its open network. Everything else comes from V63."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import run_v63_hermes_tournament as v63
import v65_gate as gate

STAGE = Path.home() / ".top40v65-stage"
MODEL_URL = os.environ.get(
    "ALIBABA_TOKEN_PLAN_BASE_URL", "https://token-plan.ap-southeast-1.maas.aliyuncs.com"
)
v63.STAGE_ROOT = STAGE
v63.TEAM_CONFIG_YAML = v63.TEAM_CONFIG_YAML.replace("V63", "V65")


def jail(stage: Path, *, kit: Path, data: Path, home: Path, command: list[str]) -> list[str]:
    """The bwrap command line. The jail holds the lane, the kit, the data and the agent."""

    me, venv, python = Path.home(), STAGE / "venv", STAGE / "python"
    proxy = f"http://127.0.0.1:{gate.PORT}"
    environment = {
        "HOME": me,
        "HERMES_HOME": me / ".hermes",
        "PATH": f"{venv / 'bin'}:/usr/bin:/bin",
        "PYTHONPATH": "/work/kit",
        "PYTHONDONTWRITEBYTECODE": 1,
        "T14_TRAINING_DATA": "/work/data/training",
        "HTTPS_PROXY": proxy,
        "https_proxy": proxy,
    } | {f"{name}_NUM_THREADS": 1 for name in ("OMP", "OPENBLAS", "MKL", "NUMEXPR")}
    argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--clearenv"]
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
        (data, "data/training"),
        (stage / "prompt.md", "prompt.md"),
        (Path(gate.__file__), "gate.py"),
        (stage / "gate.sock", "gate.sock"),
    ):
        argv += ["--ro-bind", str(source), f"/work/{name}"]
    for name, value in environment.items():
        argv += ["--setenv", name, str(value)]
    argv += ["--chdir", "/work/lane", str(venv / "bin/python"), "/work/gate.py"]
    return argv + command


def run_agent(
    stage: Path, *, kit: Path, data: Path, home: Path, prompt: str, model: str, cpu: int,
    seconds: int, log: Path,
) -> tuple[int, float, list[str]]:  # fmt: skip
    """One agent session. Returns its exit code, its duration and the addresses it was refused."""

    (stage / "prompt.md").write_text(prompt)
    (home / ".hermes/config.yaml").write_text(v63.team_config_text(max(120, seconds - 120), model))
    (stage / "gate.sock").unlink(missing_ok=True)
    address = urlsplit(MODEL_URL)
    door = gate.Gate(stage / "gate.sock", f"{address.hostname}:{address.port or 443}")
    agent = [
        str(v63.HERMES_LAUNCHER), "chat", "--oneshot", "--query-file", "/work/prompt.md",
        "--model", model, "--provider", "alibaba-token-plan", "--reasoning", "max",
        "--format", "stream-json", "--toolsets", "terminal,file,code_execution,todo",
        "--max-turns", "600", "--in", "/work/lane", "--ignore-rules", "--yolo",
    ]  # fmt: skip
    argv = ["taskset", "-c", str(cpu), *jail(stage, kit=kit, data=data, home=home, command=agent)]
    started = time.monotonic()
    try:
        with log.open("a") as out:
            out.write(f"\n=== {v63.utc_now()} model {model}, cpu {cpu}, {seconds} s ===\n")
            out.flush()
            try:
                code = subprocess.run(
                    argv, stdout=out, stderr=subprocess.STDOUT, timeout=seconds + 180
                ).returncode
            except subprocess.TimeoutExpired:
                code = 124
    finally:
        door.shutdown()
        door.server_close()
    return code, time.monotonic() - started, door.refused
