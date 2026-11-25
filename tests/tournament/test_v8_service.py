"""Gap G5: ``scripts/top40v8_service.sh`` -- the systemd USER unit of a round.

The real script runs with ``bash`` on a committed mirror of the sources (so its tournament journal,
``probes.JOURNAL``, and its rehearsal journal are the mirror's own), under a fake ``$HOME`` (the
unit directory is ``$HOME/.config/systemd/user``) and a fake ``systemctl`` first on ``PATH``, which
records every call and keeps each unit's active state in a file. The real ``systemctl --user`` is
never called and nothing is installed: an autouse fixture checks the real user unit directory is
byte-identical after every test.

The gate (``round.unit_gate``) is tested in process too, on a tournament journal that holds a
real, signed A1 (``finals.activate_scratch``): the success path the CLI cannot reach without a
real activation in its own checkout.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals

from crypto_trade.tournament.v8 import freeze_record, jail, journal, probes
from crypto_trade.tournament.v8 import round as round_mod
from crypto_trade.tournament.v8.policy import POLICY

REPO = Path(__file__).resolve().parents[2]
SERVICE = "scripts/top40v8_service.sh"
TEMPLATE = REPO / "tournament" / "top40-v8" / "systemd" / "top40v8-round.service"
REAL_UNITS = Path.home() / ".config" / "systemd" / "user"
UNIT = "top40v8-round.service"
REHEARSAL_UNIT = "top40v8-round-rehearsal.service"
FOREIGN = "top40v6-paper.service"
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
# a fake systemctl: records argv, keeps each unit's state in $FAKE_STATE/<unit>
printf '%s\n' "$*" >> "$FAKE_CALLS"
[[ "$1" == "--user" ]] || { echo "fake systemctl: --user only" >&2; exit 64; }
shift
verb="$1"; shift || true
quiet=0
args=()
for a in "$@"; do
    case "$a" in
        --quiet) quiet=1 ;;
        --no-pager|--lines=*) ;;
        *) args+=("$a") ;;
    esac
done
unit="${args[0]:-}"
state_file="$FAKE_STATE/$unit"
case "$verb" in
    daemon-reload) exit 0 ;;
    is-active)
        state="inactive"; [[ -f "$state_file" ]] && state="$(cat "$state_file")"
        [[ "$quiet" == 1 ]] || echo "$state"
        [[ "$state" == "active" ]] && exit 0 || exit 3 ;;
    start)
        [[ -f "$HOME/.config/systemd/user/$unit" ]] || { echo "Unit $unit not found." >&2; exit 5; }
        [[ -n "${FAKE_FAIL_START:-}" ]] && exit 1
        echo active > "$state_file"; exit 0 ;;
    stop) echo inactive > "$state_file"; exit 0 ;;
    status) echo "* $unit - fake"; exit 3 ;;
    *) echo "fake systemctl: unexpected verb $verb" >&2; exit 64 ;;
esac
"""


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    if root.exists():
        for path in sorted(root.rglob("*")):
            digest.update(str(path.relative_to(root)).encode())
            if path.is_file() and not path.is_symlink():
                digest.update(path.read_bytes())
    return digest.hexdigest()


@pytest.fixture(autouse=True, scope="module")
def real_units_untouched():
    """The execution boundary, tested: the real user unit directory is unchanged."""

    before = _tree_digest(REAL_UNITS)
    yield
    assert _tree_digest(REAL_UNITS) == before


@pytest.fixture(scope="module")
def mirror(tmp_path_factory) -> Path:
    root = finals.make_mirror(tmp_path_factory.mktemp("svc") / "repo")
    shutil.copytree(TEMPLATE.parent, root / "tournament" / "top40-v8" / "systemd")
    return root


class Bench:
    """The script on the mirror, a fake HOME and a fake systemctl."""

    def __init__(self, tmp_path: Path, mirror: Path):
        self.mirror = mirror
        self.home = tmp_path / "home"
        self.units = self.home / ".config" / "systemd" / "user"
        self.units.mkdir(parents=True)
        (self.units / FOREIGN).write_text("[Service]\nExecStart=/bin/true\n")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        fake = self.bin / "systemctl"
        fake.write_text(FAKE_SYSTEMCTL)
        fake.chmod(0o755)
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.calls_file = tmp_path / "calls.log"
        self.private = mirror / "tournament" / "top40-v8" / "private"
        self.tournament = self.private / "journal.jsonl"  # the mirror's probes.JOURNAL
        self.rehearsal = mirror / "tournament" / "top40-v8" / "rehearsal" / "journal.jsonl"

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        environment = {
            **{k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME",)},
            **THREADS,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "TOP40V8_PYTHON": sys.executable,
            "PYTHONPATH": str(self.mirror / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "FAKE_CALLS": str(self.calls_file),
            "FAKE_STATE": str(self.state),
            **env,
        }
        return subprocess.run(  # noqa: S603 - fixed argv
            ["bash", str(self.mirror / SERVICE), *args],
            capture_output=True,
            text=True,
            timeout=300,
            env=environment,
            cwd=self.mirror,
            check=False,
        )

    @property
    def calls(self) -> list[str]:
        if not self.calls_file.exists():
            return []
        return self.calls_file.read_text().splitlines()

    def active(self, unit: str) -> bool:
        path = self.state / unit
        return path.exists() and path.read_text().strip() == "active"


@pytest.fixture
def bench(tmp_path, mirror) -> Bench:
    made = Bench(tmp_path, mirror)
    for path in (made.tournament, made.rehearsal):
        if path.exists():
            path.unlink()
    yield made
    # never another unit: every call names ours, or is the reload a unit file needs
    for call in made.calls:
        words = call.split()
        assert words[0] == "--user", call
        named = [w for w in words[2:] if not w.startswith("--")]
        assert words[1] == "daemon-reload" and not named or named in ([UNIT], [REHEARSAL_UNIT])
    assert (made.units / FOREIGN).read_text() == "[Service]\nExecStart=/bin/true\n"


def test_the_rehearsal_unit_installs_starts_stops_and_uninstalls(bench) -> None:
    done = bench.run("install", "--round", "r1", "--rehearsal")
    assert done.returncode == 0, done.stderr
    unit = bench.units / REHEARSAL_UNIT
    text = unit.read_text()
    assert f"WorkingDirectory={bench.mirror}" in text
    assert "scripts/top40v8_round.py run --rehearsal --round r1" in text
    assert "@ROUND@" not in text and "@REPO@" not in text
    assert text == round_mod.render_unit("r1", repo=bench.mirror, rehearsal=True)
    assert not (bench.units / UNIT).exists()
    assert "--user daemon-reload" in bench.calls
    assert not any(" enable " in f" {call} " for call in bench.calls)  # never enabled
    again = bench.run("install", "--round", "r1", "--rehearsal")
    assert again.returncode == 0 and "already installed" in again.stdout

    started = bench.run("start", "--rehearsal")
    assert started.returncode == 0, started.stderr
    assert f"--user start {REHEARSAL_UNIT}" in bench.calls and bench.active(REHEARSAL_UNIT)
    # active: no install over it, no second start, no uninstall
    for args in (("install", "--round", "r2", "--rehearsal"), ("start", "--rehearsal")):
        refused = bench.run(*args)
        assert refused.returncode == 3 and "active" in refused.stderr
    assert bench.run("uninstall", "--rehearsal").returncode == 3
    assert unit.read_text() == text
    status = bench.run("status", "--rehearsal")
    assert status.returncode == 0 and f"{REHEARSAL_UNIT}: active, round r1" in status.stdout

    stopped = bench.run("stop", "--rehearsal")
    assert stopped.returncode == 0 and not bench.active(REHEARSAL_UNIT)
    removed = bench.run("uninstall", "--rehearsal")
    assert removed.returncode == 0 and not unit.exists()
    assert "not installed" in bench.run("status", "--rehearsal").stdout


def test_the_tournament_unit_is_refused_without_a1(bench) -> None:
    done = bench.run("install", "--round", "r1")
    assert done.returncode == 3, done.stderr
    assert "A1" in done.stderr
    assert not (bench.units / UNIT).exists()
    assert not any(
        call.startswith(("--user start", "--user daemon-reload")) for call in bench.calls
    )
    # a journal that holds an activated_a1 that does not verify is no active A1 either
    journal.initialize(bench.tournament)
    journal.append(bench.tournament, journal.USER_DECISION, finals.GREEN_LIGHT)
    journal.append(bench.tournament, "activated_a1", {"record": "/nowhere/a1.json"})
    done = bench.run("install", "--round", "r1")
    assert done.returncode == 3 and "A1" in done.stderr
    assert not (bench.units / UNIT).exists()
    # start, with a unit file put there by hand: the gate refuses before systemctl starts it
    (bench.units / UNIT).write_text(round_mod.render_unit("r1", repo=bench.mirror))
    done = bench.run("start")
    assert done.returncode == 3 and "A1" in done.stderr
    assert not any(call.startswith("--user start") for call in bench.calls)
    assert not bench.active(UNIT)


def test_a_drifted_unit_file_is_not_started(bench) -> None:
    assert bench.run("install", "--round", "r1", "--rehearsal").returncode == 0
    unit = bench.units / REHEARSAL_UNIT
    unit.write_text(unit.read_text().replace("CPUAffinity=18 19", "CPUAffinity=0-19"))
    done = bench.run("start", "--rehearsal")
    assert done.returncode == 3 and "install it again" in done.stderr
    assert not bench.active(REHEARSAL_UNIT)
    assert bench.run("install", "--round", "r1", "--rehearsal").returncode == 0
    assert bench.run("start", "--rehearsal").returncode == 0


def test_a_failed_start_is_reported(bench) -> None:
    assert bench.run("install", "--round", "r1", "--rehearsal").returncode == 0
    done = bench.run("start", "--rehearsal", FAKE_FAIL_START="1")
    assert done.returncode == 1 and "FAILED" in done.stderr


@pytest.mark.parametrize(
    "args",
    [(), ("bogus",), ("install",), ("start", "--round", "r1"), ("install", "--round")],
)
def test_usage_errors_exit_2(bench, args) -> None:
    assert bench.run(*args).returncode == 2


def test_a_bad_round_id_is_refused(bench) -> None:
    done = bench.run("install", "--round", "team-01", "--rehearsal")
    assert done.returncode != 0
    assert not (bench.units / REHEARSAL_UNIT).exists()


# --------------------------------------------------------------------------------------------------
# the gate and the rendering, in process


def test_render_unit_for_the_rehearsal_changes_only_the_command_and_name() -> None:
    plain = round_mod.render_unit("r3", repo=Path("/srv/repo"))
    rehearsal = round_mod.render_unit("r3", repo=Path("/srv/repo"), rehearsal=True)
    diff = [
        (a, b) for a, b in zip(plain.splitlines(), rehearsal.splitlines(), strict=True) if a != b
    ]
    assert diff == [
        (
            "Description=Top-40 V8 round runner (round r3)",
            "Description=Top-40 V8 round runner (rehearsal round r3)",
        ),
        (
            "ExecStart=%h/.local/bin/uv run python scripts/top40v8_round.py run --round r3",
            "ExecStart=%h/.local/bin/uv run python scripts/top40v8_round.py run --rehearsal "
            "--round r3",
        ),
    ]
    assert f"CPUAffinity={' '.join(map(str, POLICY.host.organizer_cpus))}" in rehearsal
    assert round_mod.unit_name(rehearsal=False) == UNIT
    assert round_mod.unit_name(rehearsal=True) == REHEARSAL_UNIT


@pytest.fixture
def isolated(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(jail, "STAGE_ROOT", tmp_path / "home" / ".top40v8-stage")
    monkeypatch.setattr(round_mod, "REHEARSAL_JOURNAL", tmp_path / "rehearsal" / "journal.jsonl")
    # the gate reads the stage map after A1 (R-AMEND-FORCES-REPLACE): never the real one
    monkeypatch.setattr(round_mod, "STAGE_MAP", tmp_path / "private" / "stage-map.json")
    path = tmp_path / "private" / "journal.jsonl"
    monkeypatch.setattr(probes, "JOURNAL", path)
    return path


def test_the_gate_passes_a1_on_the_tournament_journal(tmp_path, isolated, monkeypatch) -> None:
    key = finals.write_key(tmp_path / "private" / "signing.key")
    monkeypatch.setattr(freeze_record, "DEFAULT_KEY_PATH", key)
    finals.use_checkout(tmp_path / "checkout", monkeypatch)
    with pytest.raises(round_mod.RoundRefused, match="no tournament journal"):
        round_mod.unit_gate(rehearsal=False)
    journal.initialize(isolated)
    with pytest.raises(round_mod.RoundRefused, match="records no activated_a1"):
        round_mod.unit_gate(rehearsal=False)
    made = finals.activate_scratch(
        tmp_path / "activation", isolated, generation_id="a" * 64, mount_id="b" * 64
    )
    assert "A1" in round_mod.unit_gate(rehearsal=False)
    # an A1 that no longer holds (a bound file changed) is no gate
    made["a1_file"].write_text("BOUND_BY = 'changed'\n")
    with pytest.raises(round_mod.RoundRefused, match="does not hold"):
        round_mod.unit_gate(rehearsal=False)


def test_the_gate_lets_the_rehearsal_through_without_a1(isolated) -> None:
    assert "rehearsal" in round_mod.unit_gate(rehearsal=True)
    with pytest.raises(round_mod.RoundRefused):
        round_mod.unit_gate(rehearsal=False)


def test_the_unit_subcommand_refuses_path_overrides(tmp_path, mirror) -> None:
    env = {
        **os.environ,
        **THREADS,
        "PYTHONPATH": str(mirror / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": str(tmp_path),
    }
    done = subprocess.run(  # noqa: S603 - fixed argv
        [
            sys.executable,
            str(mirror / "scripts" / "top40v8_round.py"),
            "unit",
            "--round",
            "r1",
            "--rehearsal",
            "--journal",
            str(tmp_path / "j.jsonl"),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
        cwd=mirror,
        check=False,
    )
    assert done.returncode == 3 and "default" in done.stderr


def test_status_reads_the_first_round_from_a_large_unit_without_a_pipe_failure(bench) -> None:
    unit = bench.units / REHEARSAL_UNIT
    unit.write_text("[Service]\n" + "ExecStart=/bin/true --round r1\n" * 40000)
    done = bench.run("status", "--rehearsal")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "round r1" in done.stdout
    assert not bench.active(REHEARSAL_UNIT)
