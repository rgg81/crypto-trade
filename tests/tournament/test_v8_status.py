"""Task 33: the read-only status command and the orchestrator skill.

``scripts/top40v8_status.py`` runs as a subprocess -- the real script -- on fixture journals at
every stage, from no journal at all through the launch record:

- **before A1**: spike receipts and a rehearsal journal written by ``finals.write_receipts`` and
  ``finals.rehearse``; the green light journaled by ``decide.record_decision``;
- **the rounds**: a module world whose journal holds a real A1 and A2 (``test_v8_round``'s
  ``activated_journal``) and whose rounds the real ``RoundRunner`` runs with scripted sessions --
  a thesis round, its collision review and close, a research round and its close, and a round
  whose teams the OS probe parks -- each stage a prefix of that journal (a journal cut at a
  record still verifies);
- **evaluation to launch**: a module world built as Task 32's finals tests build theirs -- a
  ranked final round (``finals.ranked_round``), published by ``publish.publish``, the user's C2
  and C3 decisions, the real freeze, the sealed batch and its release
  (``finals.InProcessOfficial``), the user's desks, the real catch-up, the C5 go -- each stage
  again a prefix.

The next-action lines are pinned. Every command a next action names is a real script that accepts
the flags shown (its ``--help`` is parsed). The status is shown to be read-only twice over: every
file of the trees it reads is byte-identical (and unmodified) before and after, and an audit hook
in the subprocess records every file it opens -- none for writing in those trees, none a salt, a
key or the OAuth token.

The neutral organizer runbook (``tournament/top40-v8/ORCHESTRATOR.md``) is checked the same way:
every command exists and accepts the flags shown, current authorization and evidence boundaries
are explicit, and every reported stage is in its table. Runtime quote preservation is tested below.
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import functools
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament import test_v8_round as rt
from tests.tournament.v8_fixtures import fixture_facts, fixture_frames, write_canonical

from crypto_trade.tournament.v8 import (
    activation_check,
    catchup,
    critic,
    decide,
    evaluate,
    freeze,
    jail,
    journal,
    probes,
    publish,
    rank,
    sealed,
    workspace,
)
from crypto_trade.tournament.v8 import round as round_mod
from crypto_trade.tournament.v8.desk.launch import DESK_DEPLOYED
from crypto_trade.tournament.v8.desk.records import DESK_FILE
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.scoring import Score
from crypto_trade.tournament.v8.snapshot import build_generation, build_is_mount
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, utc

ROOT = Path(__file__).resolve().parents[2]
STATUS = ROOT / "scripts" / "top40v8_status.py"
RUNBOOK = ROOT / "tournament" / "top40-v8" / "ORCHESTRATOR.md"
NOW = "2026-10-06T12:00:00Z"
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
RUN = "uv run python scripts/top40v8_"
SERVICE = "bash scripts/top40v8_service.sh"
USER_WORDS = "--quote-file <their reply, saved byte for byte>"
WHY = "--reason-file <why, saved byte for byte>"

# the round world
TEAMS = POLICY.teams  # a real round runs every team
THESIS = "r1-thesis"
RESEARCH = "r1"
PARKED = "r2"
WORLD_MOUNT = "data/top40v8/mounts/is-" + "b" * 64  # the mount test_v8_round's A1 binds

# the finals world (test_v8_catchup's shape)
IS_END = stage_bounds(Stage.IS)[1]
WEEKS, START = 335, "2020-01-06"
SEALED_END = utc("2026-05-11")
LAUNCH = utc("2026-06-08")
SOURCES = {"team-01": finals.CHEAP, "team-02": finals.ANTI, "team-03": finals.NULL_BOOK}
SELECTION = {"desk-1": "team-02", "desk-2": "team-01", "desk-3": "team-03"}
DESKS = ("desk-1", "desk-2", "desk-3", catchup.ENSEMBLE)


# --------------------------------------------------------------------------------------------------
# running the status


class Where:
    """What one status run reads: every path explicit, an absent one under ``tmp``."""

    def __init__(self, tmp: Path, **paths: Path) -> None:
        absent = tmp / "absent"
        self.journal = paths.get("journal", absent / "journal.jsonl")
        self.rehearsal = paths.get("rehearsal", absent / "rehearsal.jsonl")
        self.stage_map = paths.get("stage_map", absent / "stage-map.json")
        self.rounds = paths.get("rounds", absent / "rounds")
        self.paper = paths.get("paper", absent / "paper-top40v8")
        self.readiness = paths.get("readiness", absent / "READINESS.md")

    def argv(self) -> list[str]:
        return [
            "--journal",
            str(self.journal),
            "--rehearsal-journal",
            str(self.rehearsal),
            "--stage-map",
            str(self.stage_map),
            "--rounds-dir",
            str(self.rounds),
            "--paper-dir",
            str(self.paper),
            "--readiness",
            str(self.readiness),
            "--now",
            NOW,
        ]


def status(where: Where, *extra: str, env: dict | None = None) -> subprocess.CompletedProcess:
    environment = {
        **os.environ,
        **THREADS,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        **(env or {}),
    }
    return subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, str(STATUS), *where.argv(), *extra],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=ROOT,
        env=environment,
        check=False,
    )


def stage_of(done: subprocess.CompletedProcess) -> tuple[str, str, str]:
    """``(stage, next action line, stdout)`` of a status run that printed (exit 0)."""

    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    (line,) = [line for line in lines if line.startswith("stage: ")]
    match = re.match(r"stage: (\S+) -- step (\d+) of 16 \(", line)
    assert match is not None, line
    assert (
        lines[-1].startswith("next action: ")
        and sum(1 for line in lines if line.startswith("next action: ")) == 1
    )
    check_commands(lines[-1])
    return match.group(1), lines[-1], done.stdout


# --------------------------------------------------------------------------------------------------
# commands: every one named must exist and accept the flags shown


@functools.cache
def help_text(script: str, sub: str | None) -> str:
    argv = [sys.executable, str(ROOT / "scripts" / script)]
    argv += [sub, "--help"] if sub else ["--help"]
    done = subprocess.run(  # noqa: S603 - fixed argv
        argv,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=ROOT,
        env={**os.environ, **THREADS, "PYTHONPATH": str(ROOT / "src")},
        check=False,
    )
    assert done.returncode == 0, f"{script} {sub or ''} --help failed: {done.stderr}"
    return done.stdout


def subcommands(script: str) -> set[str]:
    match = re.search(r"^usage: \S+ \[-h\][^{]*\{([^}]+)\}", help_text(script, None), re.M)
    return set(match.group(1).split(",")) if match else set()


_SCRIPT = re.compile(r"top40v8_[a-z_]+\.(?:py|sh)")
_FLAG = re.compile(r"(?<![\w-])(--[a-z][a-z0-9-]*)")
_STOPS = (";", "&&", "|", "`", ")", "\n", "uv run", "top40v8_")


def commands_in(text: str) -> list[tuple[str, str | None, list[str]]]:
    """``(script, subcommand, flags)`` of every ``top40v8_*`` command in ``text``: a command ends
    at ``;``, ``&&``, ``|``, a backquote, a closing parenthesis, the end of the line or the next
    command."""

    found = []
    for match in _SCRIPT.finditer(text):
        script, rest = match.group(0), text[match.end() :]
        rest = rest[: min([rest.find(s) for s in _STOPS if s in rest] + [len(rest)])]
        words = rest.split()
        sub = None
        real = (ROOT / "scripts" / script).is_file()
        if script.endswith(".py") and real and words and words[0] in subcommands(script):
            sub = words[0]
        found.append((script, sub, _FLAG.findall(rest)))
    return found


def check_commands(text: str) -> int:
    """Every command in ``text`` names a real script, and every flag it shows is one that script
    (or its subcommand) accepts. Returns how many commands were checked."""

    count = 0
    for script, sub, flags in commands_in(text):
        path = ROOT / "scripts" / script
        assert path.is_file(), f"{script} does not exist"
        if script.endswith(".sh"):
            source = path.read_text(encoding="utf-8")
            for flag in flags:
                assert flag in source, f"{script} has no {flag}"
        else:
            accepted = set(_FLAG.findall(help_text(script, sub)))
            for flag in flags:
                assert flag in accepted, f"{script} {sub or ''} accepts no {flag}"
        count += 1
    return count


def test_the_command_check_catches_a_flag_that_does_not_exist() -> None:
    assert check_commands(f"{RUN}round.py open --round r1 --kind thesis") == 1
    with pytest.raises(AssertionError, match="accepts no --bogus"):
        check_commands(f"{RUN}round.py open --round r1 --bogus")
    with pytest.raises(AssertionError, match="does not exist"):
        check_commands(f"{RUN}nothing.py run")
    with pytest.raises(AssertionError, match="accepts no --final"):
        check_commands(f"{RUN}decide.py packet --round r1 --final")


# --------------------------------------------------------------------------------------------------
# before A1


def spikes_only(path: Path, spikes: tuple[str, ...], *, failed: tuple[str, ...] = ()) -> Path:
    """The tournament journal with a ``spike_receipt`` (as the spike script journals it) for each
    of ``spikes``; those in ``failed`` did not pass."""

    if not path.exists():
        journal.initialize(path)
    for spike in spikes:
        receipt = finals.spike_receipt(spike, passed=spike not in failed)
        journal.append(
            path,
            "spike_receipt",
            {
                "spike": spike,
                "passed": receipt["passed"],
                "criteria": receipt["criteria"],
                "receipt": f"{spike}.json",
                "receipt_sha256": finals.sha(json.dumps(receipt)),
                "cli_sha256": receipt["cli_sha256"],
                "code_commit": "unknown",
            },
        )
    return path


def provisioned(path: Path, teams=None) -> Path:
    """A stage map naming ``teams`` (every team of the policy by default), as the organizer's own:
    a regular file of this user's, mode 0600, token -> team."""

    teams = POLICY.teams if teams is None else teams
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({secrets.token_hex(workspace.TOKEN_BYTES): team for team in teams}))
    path.chmod(0o600)
    return path


def ready(tmp: Path, *, failed: tuple[str, ...] = ()) -> Where:
    """Every spike journaled (``failed`` ones failing), a passed rehearsal beside them, and every
    team's stage provisioned."""

    path = tmp / "private" / "journal.jsonl"
    finals.write_receipts(tmp / "private" / "spikes", path, failed=failed)
    return Where(
        tmp,
        journal=path,
        rehearsal=tmp / "private" / "rehearsal" / "journal.jsonl",
        stage_map=provisioned(tmp / "organizer" / "stage-map.json"),
    )


def green_light_wait(rehearsal_sha: str) -> str:
    return (
        "next action: wait for the user's green light (C1) -- launch nothing; on their explicit "
        "reply in this session, journal it verbatim: uv run python scripts/top40v8_decide.py "
        f'record {USER_WORDS} --decision \'{{"action": "activate", "rehearsal_completed": '
        f'"{rehearsal_sha}"}}\''
    )


def rehearsal_head(where: Where) -> str:
    """The record sha256 of the rehearsal journal's latest ``rehearsal_completed``."""

    (last,) = [r for r in journal.read(where.rehearsal) if r.event_type == "rehearsal_completed"][
        -1:
    ]
    return last.record_sha256


def test_no_journal_at_all_is_the_preflight(tmp_path) -> None:
    stage, action, out = stage_of(status(Where(tmp_path)))
    assert stage == "preflight"
    assert action == (
        "next action: run the preflight, then the spikes (they need the user's token): "
        "uv run python scripts/top40v8_preflight.py; uv run python scripts/top40v8_spikes.py"
    )
    assert "journal: " in out and "none yet" in out
    assert not (tmp_path / "absent").exists()


def test_spikes_missing_or_failed_are_named_in_order(tmp_path) -> None:
    path = spikes_only(tmp_path / "journal.jsonl", ("S0", "S1", "S3", "S6"), failed=("S3",))
    stage, action, out = stage_of(status(Where(tmp_path, journal=path)))
    assert stage == "spikes"
    assert action == (
        "next action: run the spikes still missing or failed (a failed one is a finding for the "
        "controller first): uv run python scripts/top40v8_spikes.py --only "
        + ",".join(s for s in probes.SPIKES if s not in ("S0", "S1", "S6"))
    )
    missing = ",".join(s for s in probes.SPIKES if s not in ("S0", "S1", "S3", "S6"))
    assert f"spikes: 3 of {len(probes.SPIKES)} passed; failed S3; missing {missing}" in out


def test_every_spike_run_and_failed_is_the_spikes_stage_not_the_preflight(tmp_path) -> None:
    path = spikes_only(tmp_path / "journal.jsonl", probes.SPIKES, failed=probes.SPIKES)
    stage, action, out = stage_of(status(Where(tmp_path, journal=path)))
    every = ",".join(probes.SPIKES)  # the spikes probes lists, however many (S8 may join)
    assert stage == "spikes" and action.endswith(f"--only {every}")
    assert f"spikes: 0 of {len(probes.SPIKES)} passed; failed {every}" in out


def test_a_spike_that_passes_on_a_later_run_counts_by_its_latest_receipt(tmp_path) -> None:
    where = ready(tmp_path, failed=("S5",))
    assert stage_of(status(where))[0] == "spikes"
    spikes_only(where.journal, ("S5",))
    assert stage_of(status(where))[0] == "c1-green-light"
    spikes_only(where.journal, ("S5",), failed=("S5",))  # a later failure stands
    assert stage_of(status(where))[0] == "spikes"


@pytest.mark.parametrize("state", ["absent", "started", "failed", "broken"])
def test_the_rehearsal_must_pass_before_the_green_light(tmp_path, state) -> None:
    path = spikes_only(tmp_path / "journal.jsonl", probes.SPIKES)
    rehearsal = tmp_path / "rehearsal" / "journal.jsonl"
    if state != "absent":
        journal.initialize(rehearsal)
        journal.append(rehearsal, "rehearsal_started", {"teams": ["canary-01"]})
    if state == "failed":
        journal.append(
            rehearsal, "rehearsal_completed", {"receipt": "RECEIPT.json", "passed": False}
        )
    if state == "broken":
        rehearsal.write_text(rehearsal.read_text().replace("rehearsal_started", "edited"))
    stage, action, out = stage_of(status(Where(tmp_path, journal=path, rehearsal=rehearsal)))
    assert stage == "rehearsal"
    if state in ("absent", "started"):
        assert action == (
            "next action: complete the dress rehearsal (Task 39) on its own journal "
            f"{rehearsal}: it ends with a passed rehearsal_completed"
        )
    else:
        assert action == (
            "next action: the rehearsal must run again: archive it intact with "
            "uv run python scripts/top40v8_activate.py rotate-rehearsal, then run the dress "
            "rehearsal (Task 39) afresh"
        )
    assert {"absent": "no rehearsal journal", "started": "started, 0 rounds opened",
            "failed": "NOT passed", "broken": "does not verify"}[state] in out  # fmt: skip


def test_ready_without_the_green_light_waits_and_names_nothing_that_launches(tmp_path) -> None:
    where = ready(tmp_path)
    stage, action, out = stage_of(status(where))
    assert stage == "c1-green-light"
    assert action == green_light_wait(rehearsal_head(where))
    assert "STOP here until the user's green light" in out
    for launcher in ("top40v8_round.py", "top40v8_activate.py A1", "top40v8_evaluate.py"):
        assert launcher not in out
    assert "C1 green light: not given" in out


def test_the_green_light_journaled_is_activation_a1(tmp_path) -> None:
    where = ready(tmp_path)
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    stage, action, out = stage_of(status(where))
    assert stage == "activate-a1"
    assert action == (
        "next action: activate A1: uv run python scripts/top40v8_activate.py A1 "
        "--generation data/top40v8/gen/<the final generation id> "
        "--mount data/top40v8/mounts/is-<its IS mount id>"
    )
    assert re.search(r"C1 green light: journaled \(#\d+\)", out)


def test_a_green_light_never_skips_a_failed_spike_or_rehearsal(tmp_path) -> None:
    where = ready(tmp_path, failed=("S2",))
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    assert stage_of(status(where))[0] == "spikes"
    spikes_only(where.journal, ("S2",))
    blind = Where(tmp_path, journal=where.journal, rehearsal=tmp_path / "none.jsonl")
    assert stage_of(status(blind))[0] == "rehearsal"
    assert stage_of(status(where))[0] == "c1-green-light"  # S2 re-ran after it: ask again
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    assert stage_of(status(where))[0] == "activate-a1"
    assert stage_of(status(blind))[0] == "rehearsal"  # a valid green light, still no rehearsal


def test_a_journal_that_does_not_verify_stops_everything(tmp_path) -> None:
    where = ready(tmp_path)
    lines = where.journal.read_bytes().splitlines(keepends=True)
    where.journal.write_bytes(b"".join(lines[:-1]) + lines[-1].replace(b'"S', b'"X'))
    before = where.journal.read_bytes()
    done = status(where)
    assert done.returncode == 1
    assert "DOES NOT VERIFY" in done.stdout
    assert done.stdout.splitlines()[-1] == (
        "next action: stop -- the tournament journal does not verify; never edit, move or "
        "repair it by hand: report it to the user"
    )
    assert where.journal.read_bytes() == before


def test_a_cancel_needs_its_scope_and_then_launches_nothing(tmp_path) -> None:
    where = ready(tmp_path)
    with pytest.raises(decide.DecisionError, match="scope"):
        decide.record_decision(where.journal, quote="Cancel?", decision={"action": "cancel"})
    journal.append(  # one written by hand, without its scope: not the tournament's cancel
        where.journal,
        journal.USER_DECISION,
        {"quote": "Cancel?", "decision": {"action": "cancel"}},
    )
    assert stage_of(status(where))[0] == "c1-green-light"
    decide.record_decision(
        where.journal,
        quote="Yes, cancel the tournament.",
        decision={"action": "cancel", "scope": "tournament"},
    )
    stage, action, _ = stage_of(status(where))
    assert stage == "cancelled"
    assert action == (
        f"next action: none: launch nothing -- stop the round service if it runs ({SERVICE} "
        "stop); everything stays archived and nothing is deleted"
    )


def test_a_hold_withdraws_the_green_light_and_a_resume_does_not_give_it_back(tmp_path) -> None:
    where = ready(tmp_path)
    head = rehearsal_head(where)
    go = {"action": "activate", "rehearsal_completed": head}
    decide.record_decision(where.journal, quote="Go.", decision=go)
    assert stage_of(status(where))[0] == "activate-a1"
    hold = decide.record_decision(
        where.journal, quote="Wait, not yet.", decision={"action": "hold"}
    )
    stage, action, out = stage_of(status(where))
    assert stage == "held"
    assert action == (
        f"next action: held by the user (#{hold.sequence}): launch nothing new; ask the user -- "
        "resume, or cancel? -- and journal their reply verbatim: uv run python "
        f'scripts/top40v8_decide.py record {USER_WORDS} --decision \'{{"action": "resume"}}\''
    )
    assert "when the stop is lifted, the next step is: c1-green-light" in out
    assert f"withdrawn by the later decision 'hold' (#{hold.sequence})" in out
    for launcher in ("top40v8_round.py", "top40v8_activate.py A1", "top40v8_spikes.py"):
        assert launcher not in action
    decide.record_decision(where.journal, quote="OK, carry on.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "c1-green-light"  # a resume is not a green light
    decide.record_decision(where.journal, quote="Go now.", decision=go)
    assert stage_of(status(where))[0] == "activate-a1"


def test_a_hold_stops_the_spikes_too(tmp_path) -> None:
    path = spikes_only(tmp_path / "journal.jsonl", ("S0",))
    decide.record_decision(path, quote="Stop for today.", decision={"action": "hold"})
    stage, action, out = stage_of(status(Where(tmp_path, journal=path)))
    assert stage == "held" and "top40v8_spikes.py" not in action
    assert "when the stop is lifted, the next step is: spikes" in out


def test_a_green_light_given_before_the_evidence_changed_is_asked_again(tmp_path) -> None:
    where = ready(tmp_path / "spike")
    head = rehearsal_head(where)
    decide.record_decision(
        where.journal, quote="Go.", decision={"action": "activate", "rehearsal_completed": head}
    )
    spikes_only(where.journal, ("S4",))  # S4 ran again after the green light
    stage, action, out = stage_of(status(where))
    assert stage == "c1-green-light" and action == green_light_wait(head)
    assert re.search(
        r"C1 green light: #\d+ came before spike receipts S4: the evidence changed", out
    )
    other = ready(tmp_path / "rehearsal")
    decide.record_decision(
        other.journal, quote="Go.", decision={"action": "activate", "rehearsal_completed": "e" * 64}
    )
    stage, _, out = stage_of(status(other))
    assert stage == "c1-green-light" and "names another rehearsal (eeeeeeeeeeee)" in out
    unnamed = ready(tmp_path / "unnamed")
    decide.record_decision(unnamed.journal, quote="Go.", decision={"action": "activate"})
    stage, _, out = stage_of(status(unnamed))
    assert stage == "activate-a1" and "it names no rehearsal: check it followed the current" in out


def test_readiness_is_shown_and_its_absence_named_at_c1(tmp_path) -> None:
    where = ready(tmp_path)
    stage, _, out = stage_of(status(where))
    assert stage == "c1-green-light"
    assert f"READINESS.md: absent at {where.readiness}" in out
    assert "STOP here until the user's green light; READINESS.md is not written yet" in out
    where.readiness.parent.mkdir(parents=True, exist_ok=True)
    where.readiness.write_text("# Readiness\n")
    _, _, out = stage_of(status(where))
    assert f"READINESS.md: present at {where.readiness}" in out
    assert "READINESS.md is not written yet" not in out


def test_every_stage_is_provisioned_before_the_green_light(tmp_path) -> None:
    """Fix round 2 (I2): ``top40v8_workspace.py provision`` runs before A1 only, and the strict
    preflight at C1 checks the kits -- so the stages come before the green light is asked for, and
    a green light never skips them."""

    where = ready(tmp_path)
    bare = Where(
        tmp_path,
        journal=where.journal,
        rehearsal=where.rehearsal,
        stage_map=tmp_path / "none" / "stage-map.json",
    )
    stage, action, out = stage_of(status(bare))
    assert stage == "provision"
    assert action == (
        "next action: provision every team's stage (idempotent) from the final IS mount and the "
        "reference kit materialised from this commit: uv run python scripts/top40v8_workspace.py "
        f"provision --teams {len(POLICY.teams)} --mount data/top40v8/mounts/is-<the final IS "
        "mount id> --kit <the reference kit>; then check them: uv run python "
        "scripts/top40v8_workspace.py list"
    )
    assert f"{len(POLICY.teams)} teams without a stage (stages: no stage map at " in out
    partial = Where(
        tmp_path,
        journal=where.journal,
        rehearsal=where.rehearsal,
        stage_map=provisioned(tmp_path / "partial.json", POLICY.teams[:5]),
    )
    stage, _, out = stage_of(status(partial))
    assert stage == "provision"
    assert f"{len(POLICY.teams) - 5} teams without a stage (stages: 5 provisioned)" in out
    assert stage_of(status(where))[0] == "c1-green-light"
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    assert stage_of(status(where))[0] == "activate-a1"
    assert stage_of(status(bare))[0] == "provision"  # a green light never skips the stages


# every order of green light, hold, resume and other words before A1: (decisions, the status's
# stage, the action A1's gate names as the withdrawal -- None: the green light stands)
GREEN_ORDERS = {
    "green": (("activate",), "activate-a1", None),
    "green-hold": (("activate", "hold"), "held", "hold"),
    "green-hold-green": (("activate", "hold", "activate"), "activate-a1", None),
    "green-hold-resume": (("activate", "hold", "resume"), "c1-green-light", "hold"),
    "green-hold-resume-green": (("activate", "hold", "resume", "activate"), "activate-a1", None),
    "green-hold-green-resume": (("activate", "hold", "activate", "resume"), "activate-a1", None),
    "green-resume": (("activate", "resume"), "activate-a1", None),
    "hold-green": (("hold", "activate"), "activate-a1", None),
    "green-hold-green-hold": (("activate", "hold", "activate", "hold"), "held", "hold"),
    "green-note": (("activate", "note"), "activate-a1", None),
    "green-cancel-r1": (("activate", "cancel"), "c1-green-light", "cancel"),
    "green-note-resume": (("activate", "note", "resume"), "activate-a1", None),
}


@pytest.mark.parametrize("order", sorted(GREEN_ORDERS))
def test_the_green_light_in_every_order_as_a1s_gate_reads_it(tmp_path, order) -> None:
    """Fix round 3 (N2): the latest green light is in force until a hold, a cancel or any other
    action withdraws it -- a resume never does, and before A1 a green light lifts a hold -- by the
    rule A1's gate applies (``activation_check.green_light_problem``), so the resume the held
    status asks for never withdraws a green light, and the status is never looser than the gate."""

    words, stage, withdrawn = GREEN_ORDERS[order]
    where = ready(tmp_path)
    for word in words:
        if word == "note":  # a decision that takes no action
            journal.append(
                where.journal, journal.USER_DECISION, {"quote": "Noted.", "decision": {"x": 1}}
            )
        else:
            decision = {"action": word, **({"scope": "r1"} if word == "cancel" else {})}
            decide.record_decision(where.journal, quote=f"{word}.", decision=decision)
    records = journal.read(where.journal)
    gate = activation_check.green_light_problem(records, len(records))
    done = status(where)
    assert stage_of(done)[0] == stage
    if withdrawn is None:
        assert gate is None
    else:
        assert gate is not None and f"a later decision of the user's, {withdrawn!r}" in gate
        if stage != "held":
            assert f"withdrawn by the later decision {withdrawn!r}" in done.stdout


def test_a_cancelled_tournament_never_takes_a_green_light_again(tmp_path) -> None:
    """Fix round 4 (R2-2, R-CANCEL-FINAL): a cancel of the tournament is final -- the status shows
    it cancelled, and A1's gate refuses whatever green light follows (or a resume)."""

    where = ready(tmp_path)
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    cancel = decide.record_decision(
        where.journal,
        quote="Cancel the tournament. I confirm.",
        decision={"action": "cancel", "scope": "tournament"},
    )
    for words, decision in (
        ("Resume.", {"action": "resume"}),
        ("Go again.", {"action": "activate"}),
    ):
        decide.record_decision(where.journal, quote=words, decision=decision)
        records = journal.read(where.journal)
        gate = activation_check.green_light_problem(records, len(records))
        assert gate is not None and (
            f"the user cancelled the tournament at journal record {cancel.sequence}: a cancel of "
            "the tournament is final (R-CANCEL-FINAL)" in gate
        )
        stage, _, out = stage_of(status(where))
        assert stage == "cancelled"
        assert (
            f"the user cancelled the tournament (#{cancel.sequence}): final (R-CANCEL-FINAL) -- no "
            "resume or green light lifts it; a new tournament needs a new journal" in out
        )
    scoped = ready(tmp_path / "round")  # a round's cancel is not final for C1: a new green light
    decide.record_decision(scoped.journal, quote="Go.", decision={"action": "activate"})
    decide.record_decision(
        scoped.journal, quote="Cancel r1.", decision={"action": "cancel", "scope": "r1"}
    )
    decide.record_decision(scoped.journal, quote="Go again.", decision={"action": "activate"})
    records = journal.read(scoped.journal)
    assert activation_check.green_light_problem(records, len(records)) is None
    # A1's own green light is judged on the words before A1 (check_active's end): a cancel after
    # A1 is the status's and the rounds' (``cancelled``), never a rewrite of A1's past
    late = tmp_path / "late.jsonl"
    journal.initialize(late)
    decide.record_decision(late, quote="Go.", decision={"action": "activate"})
    journal.append(late, "activated_a1", {"kind": "A1"})
    decide.record_decision(
        late, quote="Cancel it all.", decision={"action": "cancel", "scope": "tournament"}
    )
    records = journal.read(late)
    a1 = next(i for i, r in enumerate(records) if r.event_type == "activated_a1")
    assert activation_check.green_light_problem(records, a1) is None
    assert activation_check.green_light_problem(records, len(records)) is not None


def test_a1_refuses_a_cancelled_tournament_on_the_real_cli_path(tmp_path) -> None:
    """R2-2 on the real path: a committed mirror; the user's green light, their cancel of the
    tournament and a new green light, each through ``top40v8_decide.py record --quote-file``; then
    ``top40v8_activate.py A1`` exits 3, writing nothing and generating no key."""

    root = finals.make_mirror(tmp_path / "repo", git=True)
    home = tmp_path / "home"
    home.mkdir()
    private = root / "tournament" / "top40-v8" / "private"
    private.mkdir(mode=0o700, parents=True, exist_ok=True)
    tournament = private / "journal.jsonl"  # the mirror's probes.JOURNAL
    journal.initialize(tournament)

    def run(script: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, str(root / "scripts" / script), *args],
            capture_output=True,
            text=True,
            timeout=600,
            cwd=root,
            env={
                **os.environ,
                **THREADS,
                "PYTHONPATH": str(root / "src"),
                "PYTHONDONTWRITEBYTECODE": "1",
                "HOME": str(home),
            },
            check=False,
        )

    words = tmp_path / "words.txt"
    for text, decision in (
        ("Go.", {"action": "activate"}),
        (
            "Cancel the whole tournament -- yes, I confirm.",
            {"action": "cancel", "scope": "tournament"},
        ),
        ("Actually, go.", {"action": "activate"}),
    ):
        words.write_bytes(text.encode("utf-8"))
        done = run("top40v8_decide.py", "record", "--quote-file", str(words), "--decision",
                   json.dumps(decision))  # fmt: skip
        assert done.returncode == 0, done.stderr
    assert [r.payload["quote"] for r in journal.read(tournament)][-1] == "Actually, go."
    before = tournament.read_bytes()
    done = run(
        "top40v8_activate.py",
        "A1",
        "--generation",
        str(tmp_path / "gen"),
        "--mount",
        str(tmp_path / "mount"),
    )
    assert done.returncode == 3, done.stdout + done.stderr
    assert "a cancel of the tournament is final (R-CANCEL-FINAL)" in done.stderr
    assert tournament.read_bytes() == before and not (private / "signing.key").exists()


def test_a_bad_now_is_refused(tmp_path) -> None:
    done = status(Where(tmp_path), "--now", "yesterday")
    assert done.returncode in (2,) and "--now" in done.stderr


# --------------------------------------------------------------------------------------------------
# the rounds: a real runner on an activated journal


@contextlib.contextmanager
def organizer_home(tmp: Path) -> Iterator[pytest.MonkeyPatch]:
    """``test_v8_round``'s ``fake_home`` for a module world: a fake HOME with its stage root and
    secrets, and every journal, stage map and salt store the runner defaults to inside ``tmp``."""

    with pytest.MonkeyPatch.context() as patch:
        home = tmp / "home" / "someone"
        home.mkdir(parents=True)
        patch.setenv("HOME", str(home))
        patch.delenv(jail.SECRETS_ENV, raising=False)
        patch.setattr(jail, "STAGE_ROOT", home / ".top40v8-stage")
        patch.setattr(jail, "SECRETS", home / ".top40v8-secrets")
        patch.setattr(round_mod, "STAGE_MAP", tmp / "absent" / "stage-map.json")
        patch.setattr(round_mod, "REHEARSAL_STAGE_MAP", tmp / "absent" / "rehearsal.json")
        patch.setattr(round_mod, "REHEARSAL_JOURNAL", tmp / "absent" / "rehearsal.jsonl")
        patch.setattr(probes, "JOURNAL", tmp / "absent" / "journal.jsonl")
        patch.setattr(round_mod, "PRIORITY_SALTS", tmp / "organizer" / "salts")
        yield patch


def researching(stages, *, at: float, cost: float):
    """``test_v8_round.finishing`` with one candidate evaluated and submitted, a rate-limit stall of
    60.5 s (credited), and the session's reported cost: every budget number away from a rounding
    edge."""

    def build(req):
        stage = stages[req.team]
        return rt.scripted(
            [
                (1.0, rt.init(req.session_id)),
                (5.0, rt.assistant("Bash")),
                (60.0, lambda _r: rt.evaluate(stage, 1)),
                (60.0, lambda _r: rt.submit(stage, 1)),
                (100.0, rt.rate_limited()),
                (160.5, rt.assistant("Bash")),
                (at - 2, lambda _r: rt.done(stage)),
                (at - 1, rt.assistant()),
                (at, rt.result(total_cost_usd=cost)),
            ]
        )

    return build


def never_asked(_prompt: str) -> str:
    raise AssertionError("an empty case freezes the registry without asking a reviewer")


@pytest.fixture(scope="module")
def round_world(tmp_path_factory) -> dict:
    """Three real teams on an activated journal (A1 and A2, signed): a thesis round run to its
    end, its collision review (an empty case: the registry freezes) and close; research round r1
    run (one counted submission each) and closed; round r2 whose OS probe fails until every team
    is parked. ``marks`` counts the journal's records after each step."""

    tmp = tmp_path_factory.mktemp("rounds")
    marks: dict[str, int] = {}
    with organizer_home(tmp) as patch:
        path = rt.activated_journal(tmp, patch)

        def mark(name: str) -> None:
            marks[name] = len(journal.read(path))

        mark("a1")
        env = rt.make_env(tmp, TEAMS, path)
        research = round_mod.default_budget_seconds("research")
        thesis, _ = rt.make_runner(
            env,
            rt.Plan(rt.finishing(env.stages, at=300.0)),
            budget=round_mod.default_budget_seconds("thesis"),
            concurrency=POLICY.budget.concurrency,
            kind="thesis",
            round_id=THESIS,
            root=env.root.parent / THESIS,
        )
        thesis.open()
        mark("thesis_opened")
        assert set(thesis.run().values()) == {round_mod.TeamState.CLOSED}
        mark("thesis_run")
        outcome = round_mod.thesis_review(
            path, THESIS, stages=env.stages, review=never_asked, now=env.clock.time()
        )
        assert outcome.frozen
        mark("thesis_frozen")
        round_mod.close_round(
            path, THESIS, now=env.clock.time(), witness=env.witness, witness_out=env.witness_out
        )
        mark("thesis_closed")
        first, _ = rt.make_runner(
            env,
            rt.Plan(researching(env.stages, at=930.75, cost=1.25)),
            budget=research,
            concurrency=POLICY.budget.concurrency,
            round_id=RESEARCH,
            root=env.root,
        )
        first.open()
        mark("r1_opened")
        assert set(first.run().values()) == {round_mod.TeamState.CLOSED}
        mark("r1_run")
        round_mod.close_round(
            path, RESEARCH, now=env.clock.time(), witness=env.witness, witness_out=env.witness_out
        )
        mark("r1_closed")
        second, _ = rt.make_runner(
            env,
            rt.Plan(rt.finishing(env.stages)),
            budget=research,
            concurrency=POLICY.budget.concurrency,
            probe=rt.Probe(fail={"all"}),
            round_id=PARKED,
            root=env.root.parent / PARKED,
        )
        assert set(second.run().values()) == {round_mod.TeamState.FAULT}
        mark("r2_parked")
        stage_root = Path(jail.STAGE_ROOT)
    return {
        "tmp": tmp,
        "bytes": path.read_bytes(),
        "marks": marks,
        "stage_map": env.stage_map,
        "rounds": env.root.parent,
        "stage_root": stage_root,
        "organizer": env.stage_map.parent,
    }


def prefix(world: dict, count: int, path: Path) -> Path:
    """The world's journal cut after ``count`` records, at ``path`` (a cut journal verifies)."""

    lines = world["bytes"].splitlines(keepends=True)
    assert 0 < count <= len(lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(lines[:count]))
    journal.verify(path)
    return path


def in_round(world: dict, tmp: Path, mark: str, **paths: Path) -> Where:
    path = prefix(world, world["marks"][mark], tmp / "journal" / "journal.jsonl")
    defaults = {"stage_map": world["stage_map"], "rounds": world["rounds"]}
    return Where(tmp, journal=path, **{**defaults, **paths})


def test_activated_with_no_round_opens_the_thesis_phase(round_world, tmp_path) -> None:
    stage, action, out = stage_of(status(in_round(round_world, tmp_path, "a1")))
    assert stage == "round-open"
    assert action == (
        "next action: open the round-1 thesis phase: uv run python scripts/top40v8_round.py "
        "open --round r1-thesis --kind thesis"
    )
    assert "stages: 15 provisioned" in out
    assert re.search(r"activations .*: A1 #\d+ [0-9a-f]{12} \| A2 #\d+ [0-9a-f]{12}", out)
    assert "A1 amendments 0" in out
    assert (
        "A1 as amended (0 amendments; journaled, verified only by top40v8_activate.py verify A1): "
        f"generation aaaaaaaaaaaa, IS mount {WORLD_MOUNT}, kit closure A1's own, commit " in out
    )
    unprovisioned = in_round(round_world, tmp_path, "a1", stage_map=tmp_path / "none.json")
    stage, action, out = stage_of(status(unprovisioned))
    assert stage == "round-open"
    assert action == (
        "next action: none that launches: every stage is provisioned before A1, and after it "
        "top40v8_workspace.py provision is refused (only a replace under an amendment runs) -- "
        "stop and tell the user"
    )
    assert f"stages: no stage map at {tmp_path}/none.json" in out
    partial = in_round(
        round_world,
        tmp_path,
        "a1",
        stage_map=provisioned(tmp_path / "partial.json", POLICY.teams[:14]),
    )
    assert stage_of(status(partial))[1] == action  # one team short: still no round


def test_an_opened_round_with_no_runner_is_run(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "thesis_opened", rounds=tmp_path / "no-clocks")
    stage, action, out = stage_of(status(where))
    assert stage == "round-run"
    assert action == (
        "next action: run the round as the systemd user unit (never enabled: after a reboot, "
        f"start it again; the runner recovers): {SERVICE} install --round r1-thesis; then "
        f"{SERVICE} start"
    )
    assert (
        "round r1-thesis (thesis, activated): open; the runner lock is free; 15 teams, 2 at a "
        "time, 30m00s each" in out
    )
    assert out.count(" queued ") == 15


def test_a_round_a_runner_holds_is_watched(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "r1_opened", rounds=tmp_path / "no-clocks")
    lock = round_mod.runner_lock_path(where.journal)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage, action, out = stage_of(status(where))
    finally:
        os.close(fd)
    assert stage == "round-watch"
    assert action == (
        "next action: watch, launching nothing beside it, with this read-only status: "
        f"uv run python scripts/top40v8_status.py --round r1 (the unit's own view: {SERVICE} "
        "status)"
    )
    assert "the runner lock is held (a runner, a close or a thesis review)" in out
    assert stage_of(status(where))[0] == "round-run"  # the lock released: no runner


def test_a_paused_round_launches_nothing_new(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "r1_opened", rounds=tmp_path / "no-clocks")
    round_mod.pause_round(where.journal, RESEARCH, quote="Pause, the quota is at 91%.")
    stage, action, _ = stage_of(status(where))
    assert stage == "round-paused"
    assert action == (
        "next action: the user paused round r1 (launch nothing new); lift it only on the user's "
        f"word: uv run python scripts/top40v8_round.py pause --round r1 --off {USER_WORDS}"
    )
    round_mod.pause_round(where.journal, RESEARCH, quote="Go on.", pause=False)
    assert stage_of(status(where))[0] == "round-run"


def test_a_thesis_round_whose_teams_are_closed_goes_to_its_collision_review(
    round_world, tmp_path
) -> None:
    stage, action, out = stage_of(status(in_round(round_world, tmp_path, "thesis_run")))
    assert stage == "thesis-review"
    assert action == (
        "next action: run the collision review (on a split, rule with --ruling and your words "
        "from a --quote-file, journaled verbatim): uv run python scripts/top40v8_round.py "
        "thesis-review --round r1-thesis"
    )
    assert "registry not frozen" in out
    stage, action, out = stage_of(status(in_round(round_world, tmp_path, "thesis_frozen")))
    assert stage == "round-close"
    assert action == (
        "next action: close the round: uv run python scripts/top40v8_round.py close "
        "--round r1-thesis"
    )
    assert "registry frozen" in out


def test_a_closed_thesis_round_opens_the_first_research_round(round_world, tmp_path) -> None:
    stage, action, _ = stage_of(status(in_round(round_world, tmp_path, "thesis_closed")))
    assert stage == "round-open"
    assert action == (
        "next action: open research round r1: uv run python scripts/top40v8_round.py open "
        "--round r1 --kind research"
    )


def test_a_finished_research_round_shows_every_budget_and_is_closed(round_world, tmp_path) -> None:
    stage, action, out = stage_of(status(in_round(round_world, tmp_path, "r1_run")))
    assert stage == "round-close"
    assert action == (
        "next action: close the round: uv run python scripts/top40v8_round.py close --round r1"
    )
    rows = [line.split() for line in out.splitlines() if line.startswith("  team-")]
    assert [row[0] for row in rows] == list(TEAMS)
    for row in rows:  # state seg charged credited left counted pending settled refuted cost ...
        assert row[1:11] == ["closed", "1", "14m30s", "1m00s", "5h45m", "1", "0", "0", "0", "1.25"]
    assert "budgets: charged 3h37m, credited 15m07s in round r1; notional CLI cost $18.75" in out
    assert "submissions: 15 counted, 0 pending" in out
    assert "open incidents: none" in out
    assert "uniqueness: no pairs journaled; 0 diverge directives in force" in out


def test_a_closed_research_round_is_evaluated_on_a1s_mount(round_world, tmp_path) -> None:
    stage, action, out = stage_of(status(in_round(round_world, tmp_path, "r1_closed")))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate round r1 officially: uv run python scripts/top40v8_evaluate.py "
        f"evaluate --round r1 --store-root {WORLD_MOUNT}"
    )
    assert "evaluation of r1: 0 of 15 counted submissions evaluated" in out


def test_parked_teams_are_repaired_never_eliminated(round_world, tmp_path) -> None:
    stage, action, out = stage_of(status(in_round(round_world, tmp_path, "r2_parked")))
    assert stage == "round-repair"
    assert action == (
        "next action: repair each parked team (never an elimination), then start the round's "
        f"service again ({SERVICE} start): "
        "uv run python scripts/top40v8_round.py repair --round r2 --team <team> --reason-file "
        f"<why, saved byte for byte> (--action unpark keeps its session); parked: "
        f"{', '.join(TEAMS)}"
    )
    parked = ", ".join(f"{team} (probe)" for team in TEAMS)
    assert f"open incidents: parked: {parked}" in out
    (counts,) = [line for line in out.splitlines() if line.startswith("incidents journaled")]
    assert counts.startswith("incidents journaled in round r2: ") and "parked 15" in counts
    shown = status(in_round(round_world, tmp_path, "r2_parked"), "--round", RESEARCH)
    assert stage_of(shown)[0] == "round-repair"  # --round shows a table, never the stage
    assert "round r1 (research, activated): closed" in shown.stdout
    unknown = status(in_round(round_world, tmp_path, "r2_parked"), "--round", "r9")
    assert "round r9 was never opened: showing round r2" in unknown.stdout


def test_receipts_refuted_settled_and_pending_and_witness_findings_are_shown(
    round_world, tmp_path
) -> None:
    where = in_round(round_world, tmp_path, "r1_run")
    base = {"round_id": RESEARCH, "candidate_sha": "c" * 64, "harvested_at": 1.0}
    append(
        where,
        "submission_received",
        {
            **base,
            "team": "team-04",
            "receipt_sha256": "1" * 64,
            "valid": False,
            "confirmed": False,
            "counts": False,
        },
    )
    append(
        where,
        "submission_received",
        {
            **base,
            "team": "team-05",
            "receipt_sha256": "2" * 64,
            "rejudged_of": "2" * 64,
            "settled": True,
            "confirmed": None,
            "counts": False,
        },
    )
    append(
        where,
        "submission_received",
        {
            **base,
            "team": "team-06",
            "receipt_sha256": "3" * 64,
            "valid": True,
            "confirmed": None,
            "counts": None,
        },
    )
    append(
        where,
        journal.INCIDENT,
        {
            "round_id": RESEARCH,
            "kind": "witness_findings",
            "detail": "the ledger witness exited 8",
            "bits": 8,
            "tampered": [],
            "broken": ["team-07"],
            "oversized": [],
        },
    )
    append(
        where,
        "near_duplicate",
        {"round_id": RESEARCH, "pairs": [], "flagged": [["team-01", "team-02"]]},
    )
    append(
        where,
        "directive_issued",
        {
            "round_id": RESEARCH,
            "team": "team-02",
            "kind": "diverge",
            "for_round": "r2",
            "text": "diverge",
        },
    )
    stage, action, out = stage_of(status(where))
    assert stage == "round-close"
    assert "uniqueness: 1 near-duplicate pair; 1 diverge directive in force (for r2)" in out
    assert action == (
        "next action: close the round: uv run python scripts/top40v8_round.py close --round r1 "
        "(1 receipt pending: close judges them first; one still pending is settled with repair "
        "--action settle_receipt)"
    )
    rows = {
        line.split()[0]: line.split() for line in out.splitlines() if line.startswith("  team-")
    }
    assert rows["team-04"][6:10] == ["1", "0", "0", "1"]  # counted pending settled refuted
    assert rows["team-05"][6:10] == ["1", "0", "1", "1"]
    assert rows["team-06"][6:10] == ["1", "1", "0", "0"]
    assert "submissions: 15 counted, 1 pending" in out
    assert (
        "open incidents: pending receipts: team-06; witness team findings (exit bits 4/8/16; "
        "evidence for the critic and the packet, never a verdict -- R-WITNESS-EVIDENCE; read "
        "them before ranking): broken team-07"
    ) in out
    assert "incidents journaled in round r1: witness_findings 1" in out


def test_unreadable_clocks_and_stage_map_are_reported_never_fatal(round_world, tmp_path) -> None:
    rounds = tmp_path / "rounds"
    (rounds / RESEARCH / "clocks").mkdir(parents=True)
    for clock in (round_world["rounds"] / RESEARCH / "clocks").glob("*.json"):
        (rounds / RESEARCH / "clocks" / clock.name).write_bytes(clock.read_bytes())
    (rounds / RESEARCH / "clocks" / "team-03.json").write_text("{not a clock")
    stage_map = tmp_path / "stage-map.json"
    stage_map.write_bytes(round_world["stage_map"].read_bytes())
    stage_map.chmod(0o644)
    where = in_round(round_world, tmp_path, "r1_run", rounds=rounds, stage_map=stage_map)
    stage, _, out = stage_of(status(where))
    assert stage == "round-close"
    assert "; the clocks cannot be read: " in out
    assert "stages: the stage map cannot be read: " in out and "0600" in out
    row = next(line for line in out.splitlines() if line.startswith("  team-01"))
    assert row.split()[3:6] == ["0m00s", "0m00s", "-"]  # no clock read: no budget shown


def test_a_late_registration_never_reopens_a_frozen_registry(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "thesis_frozen")
    append(where, "thesis_registered", {"round_id": THESIS, "team": "team-02", "on_time": False})
    assert stage_of(status(where))[0] == "round-close"
    append(where, "thesis_registered", {"round_id": THESIS, "team": "team-02", "on_time": True})
    assert stage_of(status(where))[0] == "thesis-review"


def test_the_last_planned_research_round_is_evaluated_final(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "r1_closed")
    opened = payloads(where, "round_opened")[-1]
    append(where, "round_opened", {**opened, "round_id": "r2"})
    append(where, "round_closed", {"round_id": "r2"})
    stage, action, out = stage_of(status(where))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate round r2 officially: uv run python scripts/top40v8_evaluate.py "
        f"evaluate --round r2 --store-root {WORLD_MOUNT} --final"
    )
    assert "evaluation of r2 (final): 0 of 15 counted submissions evaluated" in out  # carried


def test_a_hold_after_a1_stops_every_launch_and_asks_to_pause_the_open_round(
    round_world, tmp_path
) -> None:
    where = in_round(round_world, tmp_path, "r1_opened", rounds=tmp_path / "no-clocks")
    hold = decide.record_decision(where.journal, quote="Hold all.", decision={"action": "hold"})
    stage, action, out = stage_of(status(where))
    assert stage == "held"
    assert action == (
        f"next action: held by the user (#{hold.sequence}): launch nothing new; ask the user -- "
        "resume, or cancel? -- and journal their reply verbatim: uv run python "
        f'scripts/top40v8_decide.py record {USER_WORDS} --decision \'{{"action": "resume"}}\'; '
        "a runner never reads a hold, so pause the open round r1 with the same words: uv run "
        f"python scripts/top40v8_round.py pause --round r1 {USER_WORDS}"
    )
    assert "when the stop is lifted, the next step is: round-run" in out
    round_mod.pause_round(where.journal, RESEARCH, quote="Hold all.")
    stage, action, _ = stage_of(status(where))
    assert stage == "held" and "pause the open round" not in action
    decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "round-paused"  # the round's own pause still stands


def test_after_a1_a_green_light_lifts_no_hold(round_world, tmp_path) -> None:
    """Fix round 3 (N2): only before A1 does a green light lift a hold."""

    where = in_round(round_world, tmp_path, "a1")
    decide.record_decision(where.journal, quote="Hold.", decision={"action": "hold"})
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    assert stage_of(status(where))[0] == "held"


def test_a_pause_outside_an_open_round_holds_everything(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "thesis_closed")
    round_mod.pause_round(where.journal, THESIS, quote="Pause before the research.")
    pause = journal.read(where.journal)[-1]
    stage, action, out = stage_of(status(where))
    assert stage == "held"
    assert action == (
        f"next action: held by the user's pause of round r1-thesis (#{pause.sequence}): launch "
        "nothing new; lift it only on the user's word: uv run python scripts/top40v8_round.py "
        f"pause --round r1-thesis --off {USER_WORDS}"
    )
    assert "when the stop is lifted, the next step is: round-open" in out
    round_mod.pause_round(where.journal, THESIS, quote="Go on.", pause=False)
    assert stage_of(status(where))[0] == "round-open"


def test_an_unreadable_proc_locks_is_reported_unknown_never_free(round_world, tmp_path) -> None:
    """M3: with /proc/locks unreadable the lock's state is unknown: said so, and a run is proposed
    only behind that warning (a second run refuses on the lock itself)."""

    where = in_round(round_world, tmp_path, "r1_opened", rounds=tmp_path / "no-clocks")
    round_mod.runner_lock_path(where.journal).touch()  # a runner ran once: its lock file stays
    code = (
        "import importlib.util, sys; from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('status_cli', {str(STATUS)!r})\n"
        "module = importlib.util.module_from_spec(spec); sys.modules['status_cli'] = module\n"
        "spec.loader.exec_module(module)\n"
        "module.PROC_LOCKS = Path('/nonexistent/proc/locks')\n"
        "sys.exit(module.main(sys.argv[1:]))\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code, *where.argv()],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=ROOT,
        env={**os.environ, **THREADS, "PYTHONPATH": str(ROOT / "src")},
        check=False,
    )
    stage, action, out = stage_of(done)
    assert stage == "round-run"
    assert "the runner lock's state is unknown (/proc/locks cannot be read)" in out
    assert action.startswith(
        "next action: the runner lock's state is unknown (/proc/locks cannot be read): find out "
        "whether a runner holds it before starting one (a second run refuses on the lock); then "
        "run the round as the systemd user unit"
    )


def test_a_paused_round_whose_runner_holds_the_lock_is_watched(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "r1_opened", rounds=tmp_path / "no-clocks")
    round_mod.pause_round(where.journal, RESEARCH, quote="Pause.")
    fd = os.open(round_mod.runner_lock_path(where.journal), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert stage_of(status(where))[0] == "round-watch"  # its runner honours the pause
    finally:
        os.close(fd)
    assert stage_of(status(where))[0] == "round-paused"


def test_a_round_cancel_stops_that_round_for_good(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "r1_closed")
    decide.record_decision(
        where.journal,
        quote="Forget the thesis round, I confirm.",
        decision={"action": "cancel", "scope": THESIS},
    )
    assert stage_of(status(where))[0] == "evaluate"  # not the current round: history
    cancel = decide.record_decision(
        where.journal,
        quote="Cancel round one. Yes, I confirm.",
        decision={"action": "cancel", "scope": RESEARCH},
    )
    stage, action, out = stage_of(status(where))
    assert stage == "held"
    assert action == (
        f"next action: the user cancelled round r1 (#{cancel.sequence}): launch nothing for it "
        f"-- a runner of it must stop ({SERVICE} stop) -- and ask the user what comes next "
        "(another round, or cancel the tournament?); journal their reply verbatim"
    )
    assert "when the stop is lifted, the next step is: evaluate" in out
    decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "held"  # a resume never undoes a cancel


def a1_only(world: dict, tmp: Path) -> Where:
    """The round world's journal cut right after ``activated_a1``: A1 without A2 (an amendment is
    taken before A2 only)."""

    path = prefix(world, through(world, "activated_a1"), tmp / "journal" / "journal.jsonl")
    return Where(tmp, journal=path, stage_map=world["stage_map"], rounds=world["rounds"])


def rebind(path: Path, number: int, **bindings: str) -> journal.Record:
    """An ``a1_rebind`` amendment, journaled as ``top40v8_activate.py amend`` journals it (its
    signed record is never read: the status verifies nothing)."""

    return journal.append(
        path,
        journal.AMENDMENT,
        {
            "kind": activation_check.A1_REBIND,
            "record": f"a1-amendment-{number:02d}.json",
            "record_sha256": f"{number:02d}" * 32,
            "number": number,
            "generation_id": None,
            "mount_id": None,
            **bindings,
        },
    )


def replaced(path: Path, phase: str) -> None:
    journal.append(
        path,
        "repair_granted",
        {"action": round_mod.REPLACE_STAGES, "phase": phase, "reason": "the amended kit"},
    )


def test_an_amendment_is_approved_then_amended_then_every_stage_replaced(
    round_world, tmp_path
) -> None:
    """Fix round 2 (I1, R-A1-AMENDMENT, R-AMEND-FORCES-REPLACE): the user's approval as their
    latest word asks for ``amend``; a journaled ``a1_rebind`` asks for the replace until a
    completed one follows it; the status reads A1 through its chain, counting A1's amendments
    only."""

    where = a1_only(round_world, tmp_path)
    assert stage_of(status(where))[0] == "round-open"
    approval = decide.record_decision(
        where.journal,
        quote="Yes, take the engine fix.",
        decision={"action": "amend", "reason": "the engine fix"},
    )
    stage, action, out = stage_of(status(where))
    assert stage == "amend-a1"
    assert action == (
        f"next action: stop the round service if it runs ({SERVICE} stop: amend refuses while a "
        "runner holds the journal's lock), then amend A1, with the fix committed: uv run python "
        f"scripts/top40v8_activate.py amend {WHY}; a policy or data fix first rebuilds the "
        "generation and its IS mount, records its provenance and re-renders the documents, and "
        "adds --generation data/top40v8/gen/<the rebuilt generation id> --mount "
        "data/top40v8/mounts/is-<its IS mount id>"
    )
    assert f"the user approved an amendment of A1 (#{approval.sequence}), their latest word" in out
    assert "when the amendment is done, the next step is: round-open" in out

    branch = tmp_path / "branch" / "journal.jsonl"
    branch.parent.mkdir()
    shutil.copyfile(where.journal, branch)
    other = Where(
        tmp_path / "branch",
        journal=branch,
        stage_map=round_world["stage_map"],
        rounds=round_world["rounds"],
    )
    decide.record_decision(branch, quote="Hold.", decision={"action": "hold"})
    assert stage_of(status(other))[0] == "held"
    decide.record_decision(branch, quote="Resume.", decision={"action": "resume"})
    assert stage_of(status(other))[0] == "round-open"  # the approval was withdrawn: ask again

    journal.append(where.journal, journal.AMENDMENT, {"kind": "collision_ruling", "round_id": "x"})
    link = rebind(
        where.journal,
        1,
        generation_id="d" * 64,
        mount_id="c" * 64,
        kit_closure_sha256="e" * 64,
        commit="f" * 40,
    )
    mount = "data/top40v8/mounts/is-" + "c" * 64
    stage, action, out = stage_of(status(where))
    assert stage == "replace-stages"
    assert action == (
        "next action: bring every stage to the amended A1: stop the round service if it runs "
        f"({SERVICE} stop), materialise the reference kit from the amended commit, then uv run "
        f"python scripts/top40v8_workspace.py replace --kit <that kit> --mount {mount} {WHY}; "
        f"then start the round's service again if a round is open ({SERVICE} start: a runner the "
        "amendment halted -- incident a1_amended, exit 4 -- recovers), and every team is "
        "evaluated again"
    )
    assert "A1 amendments 1" in out  # the collision ruling's amendment is not A1's
    assert (
        f"A1 as amended (1 amendment: #{link.sequence}; journaled, verified only by "
        f"top40v8_activate.py verify A1): generation dddddddddddd, IS mount {mount}, kit closure "
        "eeeeeeeeeeee, commit ffffffffffff" in out
    )
    replaced(where.journal, "started")
    assert stage_of(status(where))[0] == "replace-stages"  # interrupted: nothing replaced
    replaced(where.journal, "completed")
    assert stage_of(status(where))[0] == "round-open"

    decide.record_decision(
        where.journal, quote="And the kit fix.", decision={"action": "amend", "reason": "kit"}
    )
    assert stage_of(status(where))[0] == "amend-a1"  # one approval per amendment
    rebind(where.journal, 2, kit_closure_sha256="9" * 64, commit="8" * 40)  # the data stand
    stage, action, out = stage_of(status(where))
    assert stage == "replace-stages" and f"--mount {mount} " in action
    assert "generation dddddddddddd" in out and "kit closure 999999999999" in out
    assert "A1 amendments 2" in out


def test_an_approval_after_a2_amends_nothing(round_world, tmp_path) -> None:
    where = in_round(round_world, tmp_path, "a1")  # A1 and A2
    approval = decide.record_decision(
        where.journal, quote="Fix it.", decision={"action": "amend", "reason": "a late fix"}
    )
    stage, action, out = stage_of(status(where))
    assert stage == "amend-a1"
    assert action == (
        "next action: none: A2 is journaled, so A1 can no longer be amended (amend before A2, or "
        "not at all) -- stop and tell the user"
    )
    assert f"the user approved an amendment of A1 (#{approval.sequence}) after A2" in out


def test_a_round_cancelled_before_it_opens_is_never_opened(round_world, tmp_path) -> None:
    """Fix round 3 (N3): a round's cancel takes effect at once, even before the round opens; with
    no C2 to answer again (the research round after the thesis phase), the user decides."""

    where = in_round(round_world, tmp_path, "thesis_closed")
    cancel = decide.record_decision(
        where.journal,
        quote="Cancel round one, I confirm.",
        decision={"action": "cancel", "scope": "r1"},
    )
    stage, action, out = stage_of(status(where))
    assert stage == "held"
    assert action == (
        f"next action: never open round r1: the user cancelled it before it opened "
        f"(#{cancel.sequence}) -- launch nothing; stop and tell the user: what comes next is "
        "theirs to decide"
    )
    assert "top40v8_round.py open" not in action
    first = in_round(round_world, tmp_path / "thesis", "a1")
    decide.record_decision(
        first.journal, quote="No thesis phase.", decision={"action": "cancel", "scope": THESIS}
    )
    stage, action, _ = stage_of(status(first))
    assert stage == "held" and action.startswith("next action: never open round r1-thesis")


# --------------------------------------------------------------------------------------------------
# evaluation to launch: Task 32's finals world


def stand_in_stages(tmp: Path, teams, mount_id: str) -> dict[str, workspace.TeamStage]:
    """A lane per team for the publication (``publish.publish`` writes into ``lane/feedback``)."""

    stages = {}
    for team in teams:
        token = secrets.token_hex(16)
        root = tmp / "stages" / token
        (root / workspace.LANE).mkdir(parents=True)
        stages[team] = workspace.TeamStage(team=team, token=token, root=root, mount_id=mount_id)
    return stages


@pytest.fixture(scope="module")
def finals_world(tmp_path_factory) -> dict:
    """A final round ranked (A1 and A2 signed over a scratch checkout), published, decided (C2,
    C3), frozen, its holdout run and released, the user's desks caught up, and the C5 go."""

    tmp = tmp_path_factory.mktemp("finals")
    facts = fixture_facts(weeks=WEEKS, start=START)
    frames = fixture_frames(weeks=WEEKS, start=START)
    canonical = write_canonical(tmp / "canonical", frames)
    sealed_id = build_generation(canonical, tmp / "gen", end=SEALED_END, start=facts.start)
    catchup_id = build_generation(canonical, tmp / "gen", end=facts.end, start=facts.start)
    mount_id = build_is_mount(tmp / "gen" / sealed_id, tmp / "mounts", cut=IS_END)
    marks: dict[str, int] = {}
    with finals.running_checkout(tmp / "checkout"):
        world = finals.ranked_round(
            tmp / "world", SOURCES, mount_id=mount_id, generation_id=sealed_id, approve=False
        )
        path = world["journal"]

        def mark(name: str) -> None:
            marks[name] = len(journal.read(path))

        mark("ranked")
        ranking = rank.latest_ranking(path, finals.ROUND)
        current = world["current"]
        publish.publish(
            finals.ROUND,
            current.official(),
            stand_in_stages(tmp, SOURCES, mount_id),
            journal=path,
            final=True,
            unscored=current.unscored,
            references=ranking["references"],
            scores={item["team"]: Score(**item) for item in ranking["ranked"]},
        )
        mark("published")
        decide.record_decision(
            path, quote="Proceed to the finals.", decision={"action": "proceed", "round_id": "r2"}
        )
        mark("proceed")
        decide.record_decision(path, quote="Freeze the field.", decision={"action": "freeze"})
        mark("approved")
        world["record"] = finals.freeze_round(world)
        mark("frozen")
        salt = freeze.load_salt(path, salt_dir=world["salts"])
        sealed.run_sealed_batch(
            world["record"],
            store_root=tmp / "gen" / sealed_id,
            out_root=tmp / "holdout",
            journal=path,
            key=finals.KEY,
            salt=salt,
            evaluator=finals.InProcessOfficial(),
        )
        mark("batch")
        sealed.release(world["record"], tmp / "holdout", path, key=finals.KEY, salt=salt)
        mark("released")
        decide.record_decision(
            path,
            quote="Desk one is team-02, then team-01 and team-03.",
            decision={"desks": SELECTION},
        )
        mark("desks")
        catchup.run_catchup(
            SELECTION,
            store_root=tmp / "gen" / catchup_id,
            launch_monday=LAUNCH,
            out_root=tmp / "catchup",
            journal=path,
            freeze_record=world["record"],
            key=finals.KEY,
            salt=salt,
            evaluator=finals.InProcessOfficial(),
            stream_pass=finals.in_process_replay,
        )
        mark("caught_up")
        decide.record_decision(
            path,
            quote="Go: deploy and launch on June 8.",
            decision={"action": "launch", "launch": "2026-06-08"},
        )
        mark("go")
    return {
        "tmp": tmp,
        "bytes": path.read_bytes(),
        "marks": marks,
        "mount": f"data/top40v8/mounts/is-{mount_id}",
        "generation": f"data/top40v8/gen/{sealed_id}",
        "salts": world["salts"],
        "key": world["key"],
    }


def events(world: dict) -> list[str]:
    return [json.loads(line)["event_type"] for line in world["bytes"].splitlines()]


def through(world: dict, event: str, nth: int = -1, **match: object) -> int:
    """How many records lead up to and include the ``nth`` record of ``event`` (with ``match``)."""

    found = [
        index + 1
        for index, line in enumerate(world["bytes"].splitlines())
        if json.loads(line)["event_type"] == event
        and all(json.loads(line)["payload"].get(k) == v for k, v in match.items())
    ]
    assert found, event
    return found[nth]


def at(world: dict, tmp: Path, count: int, **paths: Path) -> Where:
    return Where(tmp, journal=prefix(world, count, tmp / "journal" / "journal.jsonl"), **paths)


def append(where: Where, event: str, payload: dict) -> None:
    journal.append(where.journal, event, payload)


def payloads(where: Where, event: str) -> list[dict]:
    return [dict(r.payload) for r in journal.read(where.journal) if r.event_type == event]


def test_a_closed_round_not_yet_evaluated_is_evaluated(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, through(finals_world, "round_closed"))
    stage, action, _ = stage_of(status(where))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate round r2 officially: uv run python scripts/top40v8_evaluate.py "
        f"evaluate --round r2 --store-root {finals_world['mount']}"
    )


def test_a_partly_evaluated_round_reruns_only_the_teams_missing(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, through(finals_world, "integrity_checked", 0))
    (first,) = payloads(where, evaluate.OFFICIAL_EVALUATED)
    rest = ",".join(sorted(set(SOURCES) - {first["team"]}))
    stage, action, out = stage_of(status(where))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate the teams still missing: uv run python scripts/top40v8_evaluate.py "
        f"evaluate --round r2 --store-root {finals_world['mount']} --final --teams {rest} "
        "--rerun-reason '<why>'"
    )
    assert "evaluation of r2 (final): 1 of 3 counted submissions evaluated" in out
    append(
        where,
        journal.INCIDENT,
        {"round_id": "r2", "kind": "organizer_fault", "detail": "the launcher failed",
         "team": first["team"], "stage": "is"},
    )  # fmt: skip
    stage, action, out = stage_of(status(where))
    assert stage == "evaluate"
    assert action.startswith("next action: repair the organizer faults, then evaluate the teams")
    assert action.endswith(f"--teams {','.join(sorted(SOURCES))} --rerun-reason '<why>'")
    assert f"organizer faults open: {first['team']}" in out


def test_an_evaluated_round_is_reviewed_by_the_critic(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, through(finals_world, "integrity_checked"))
    stage, action, _ = stage_of(status(where))
    assert stage == "critic"
    assert action == (
        "next action: run the critic: uv run python scripts/top40v8_evaluate.py critic "
        "--round r2 --final"
    )


def test_a_reviewed_round_is_ranked_and_its_violations_counted(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, through(finals_world, critic.CRITIC_REVIEWED))
    stage, action, out = stage_of(status(where))
    assert stage == "rank"
    assert action == (
        "next action: rank round r2 (uniqueness, R10, the finalist walk): uv run python "
        f"scripts/top40v8_evaluate.py rank --round r2 --store-root {finals_world['mount']} "
        "--final"
    )
    assert "critic: every candidate reviewed; 0 violations not ruled on" in out
    review = payloads(where, critic.CRITIC_REVIEWED)[0]
    violation = {"kind": "counter_threshold", "severity": "violation",
                 "attribution": "strategy", "evidence": "a counter", "lines": [3]}  # fmt: skip
    append(where, critic.CRITIC_REVIEWED, {**review, "findings": [violation]})
    stage, _, out = stage_of(status(where))
    assert stage == "rank"
    assert f"critic: every candidate reviewed; 1 violation not ruled on ({review['team']})" in out


def test_a_round_evaluated_not_final_targets_its_diverge_directives(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, through(finals_world, "round_closed"))
    full = Where(tmp_path / "full", journal=tmp_path / "full.jsonl")
    full.journal.write_bytes(finals_world["bytes"])
    for record in journal.read(full.journal):
        if (
            record.event_type
            in (
                evaluate.OFFICIAL_EVALUATED,
                evaluate.INTEGRITY_CHECKED,
                critic.CRITIC_REVIEWED,
            )
            and record.payload.get("round_id") == "r2"
        ):
            payload = dict(record.payload)
            if record.event_type == evaluate.OFFICIAL_EVALUATED:
                payload["final"] = False
            append(where, record.event_type, payload)
    stage, action, _ = stage_of(status(where))
    assert stage == "rank"
    assert action == (
        "next action: rank round r2 (uniqueness, R10, the finalist walk): uv run python "
        f"scripts/top40v8_evaluate.py rank --round r2 --store-root {finals_world['mount']} "
        "--for-round r3"
    )


def test_a_ranked_round_is_published_with_its_packet(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["ranked"])
    stage, action, out = stage_of(status(where))
    assert stage == "publish"
    assert action == (
        "next action: publish round r2, then build its packet: uv run python "
        "scripts/top40v8_evaluate.py publish --round r2 --final; uv run python "
        "scripts/top40v8_decide.py packet --round r2"
    )
    assert re.search(r"ranking of r2 \(#\d+, final\): finalists team-0\d", out)


def test_a_change_after_the_ranking_is_ranked_again(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["ranked"])
    again = payloads(where, evaluate.OFFICIAL_EVALUATED)[-1]
    append(where, evaluate.OFFICIAL_EVALUATED, {**again, "rerun_reason": "an engine fix"})
    stage, action, _ = stage_of(status(where))
    assert stage == "rank"
    assert action.startswith("next action: rank round r2 again (R-RANK-STATE), then publish")


def test_a_published_round_waits_for_the_users_c2(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["published"])
    stage, action, _ = stage_of(status(where))
    assert stage == "c2-decision"
    assert action == (
        "next action: C2: put round r2's packet to the user and wait for their decision -- more "
        "rounds, or proceed (silence is not approval); journal their reply verbatim: uv run python "
        f'scripts/top40v8_decide.py record {USER_WORDS} --decision \'{{"action": "proceed", '
        '"round_id": "r2"}\' --packet-sha256 <its sha256>'
    )


def test_an_extension_after_a_final_ranking_reruns_it_non_final_and_retargets(
    finals_world, tmp_path
) -> None:
    """I6: the user adds a round after r2 was evaluated and ranked --final. r2 is evaluated again
    without --final, ranked for r3 with --retarget (its directives target the new final round),
    published again, and only then is r3 opened -- with no second C2."""

    where = at(finals_world, tmp_path, finals_world["marks"]["published"])
    extension = decide.record_decision(
        where.journal,
        quote="One more round.",
        decision={"action": "extend_rounds", "rounds": 1, "round_id": "r2"},
    )
    stage, action, out = stage_of(status(where))
    assert stage == "evaluate"
    assert action == (
        "next action: an extension after a final ranking, step 1 of 4: evaluate round r2 again, "
        "without --final; then the critic if it asks, rank --for-round r3 --retarget, publish "
        "and the packet: uv run python scripts/top40v8_evaluate.py evaluate --round r2 "
        f"--store-root {finals_world['mount']} --rerun-reason 'the user extended the IS rounds "
        f"(#{extension.sequence})'"
    )
    assert "(research rounds planned: 3)" in out
    for record in journal.read(where.journal):  # the re-evaluation, non-final
        if record.event_type == evaluate.OFFICIAL_EVALUATED and record.payload.get("final"):
            append(where, record.event_type, {**record.payload, "final": False})
    stage, action, _ = stage_of(status(where))
    assert stage == "rank"
    assert action == (
        "next action: rank round r2 again (R-RANK-STATE), then publish and packet: uv run python "
        f"scripts/top40v8_evaluate.py rank --round r2 --store-root {finals_world['mount']} "
        "--for-round r3 --retarget"
    )
    append(where, "is_ranked", {**payloads(where, "is_ranked")[-1], "final": False})
    stage, action, _ = stage_of(status(where))
    assert stage == "publish"
    assert action == (
        "next action: publish round r2, then build its packet: uv run python "
        "scripts/top40v8_evaluate.py publish --round r2; uv run python "
        "scripts/top40v8_decide.py packet --round r2"
    )
    append(where, "scorecards_published", {**payloads(where, "scorecards_published")[-1],
                                           "final": False})  # fmt: skip
    stage, action, _ = stage_of(status(where))
    assert stage == "round-open"
    assert action == (
        "next action: open research round r3: uv run python scripts/top40v8_round.py open "
        "--round r3 --kind research"
    )


def extended_to_r3(world: dict, tmp: Path) -> Where:
    """The finals world's r2, published, then extended and run again non-final, ranked for r3 and
    published again: the next step opens r3 (the extension test's path, without its checks)."""

    where = at(world, tmp, world["marks"]["published"])
    decide.record_decision(
        where.journal,
        quote="One more round.",
        decision={"action": "extend_rounds", "rounds": 1, "round_id": "r2"},
    )
    for record in journal.read(where.journal):
        if record.event_type == evaluate.OFFICIAL_EVALUATED and record.payload.get("final"):
            append(where, record.event_type, {**record.payload, "final": False})
    append(where, "is_ranked", {**payloads(where, "is_ranked")[-1], "final": False})
    append(
        where,
        "scorecards_published",
        {**payloads(where, "scorecards_published")[-1], "final": False},
    )
    return where


def test_a_cancelled_next_round_is_replaced_only_on_the_users_word(finals_world, tmp_path) -> None:
    """Fix round 3 (N3): the user cancels r3 before it opens -- the status never proposes it, and
    asks; their C2 answer given again after the cancel opens the next free id, r4."""

    where = extended_to_r3(finals_world, tmp_path)
    assert stage_of(status(where))[1].endswith("open --round r3 --kind research")
    cancel = decide.record_decision(
        where.journal,
        quote="Cancel round three. Confirmed.",
        decision={"action": "cancel", "scope": "r3"},
    )
    stage, action, _ = stage_of(status(where))
    assert stage == "held"
    assert action == (
        f"next action: never open round r3: the user cancelled it before it opened "
        f"(#{cancel.sequence}) -- launch nothing; ask the user what comes next -- another "
        "research round in its place, or cancel the tournament? -- and journal their reply "
        "verbatim (another round: their C2 answer for r2 again: uv run python "
        f'scripts/top40v8_decide.py record {USER_WORDS} --decision \'{{"action": "proceed", '
        '"round_id": "r2"}\')'
    )
    decide.record_decision(
        where.journal,
        quote="Another round in its place.",
        decision={"action": "extend_rounds", "rounds": 1, "round_id": "r2"},
    )
    stage, action, _ = stage_of(status(where))
    assert stage == "round-open"
    assert action == (
        "next action: open research round r4: uv run python scripts/top40v8_round.py open "
        "--round r4 --kind research"
    )


def test_the_users_latest_c2_answer_wins(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["published"])
    decide.record_decision(
        where.journal,
        quote="One more round.",
        decision={"action": "extend_rounds", "rounds": 2, "round_id": "r2"},
    )
    _, _, out = stage_of(status(where))
    assert "(research rounds planned: 4)" in out
    decide.record_decision(
        where.journal, quote="No, proceed.", decision={"action": "proceed", "round_id": "r2"}
    )
    stage, _, out = stage_of(status(where))
    assert stage == "c3-freeze" and "(research rounds planned: 2)" in out
    journal.append(  # a count written by hand, not through decide: counted as none, and said
        where.journal,
        journal.USER_DECISION,
        {"quote": "Two more.", "decision": {"action": "extend_rounds", "rounds": "2",
                                            "round_id": "r2"}},
    )  # fmt: skip
    _, _, out = stage_of(status(where))
    assert re.search(r"research rounds planned: 2; extension #\d+ names no valid count", out)


def rechain(records, path: Path, change) -> Path:
    """``records`` journaled again at ``path`` as a new journal (a fresh genesis), each one
    through ``change(record) -> [(event, payload), ...]``."""

    journal.initialize(path)
    for record in records:
        for event, payload in change(record):
            journal.append(path, event, payload)
    return path


def test_a_proceed_on_the_last_planned_round_evaluated_non_final_asks_for_final(
    finals_world, tmp_path
) -> None:
    """M10: r1 and r2 are the two research rounds planned; r2 was evaluated, ranked and published
    without --final, and the user said "proceed". The status never opens an unplanned r3: it
    asks for r2's --final evaluation."""

    full = journal.read(prefix(finals_world, finals_world["marks"]["published"], tmp_path / "f"))

    def change(record):
        payload = dict(record.payload)
        if record.event_type == "round_opened":
            return [
                ("round_opened", {**payload, "round_id": "r1"}),
                ("round_closed", {"round_id": "r1"}),
                ("round_opened", payload),
            ]
        if "final" in payload and record.event_type != journal.USER_DECISION:
            payload["final"] = False
        return [(record.event_type, payload)]

    path = rechain(full, tmp_path / "j" / "journal.jsonl", change)
    decide.record_decision(path, quote="Proceed.", decision={"action": "proceed", "round_id": "r2"})
    stage, action, _ = stage_of(status(Where(tmp_path, journal=path)))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate round r2 again as the final round: uv run python "
        f"scripts/top40v8_evaluate.py evaluate --round r2 --store-root {finals_world['mount']} "
        "--final --rerun-reason '<why>'"
    )


def test_a_c2_answer_counts_only_before_the_next_round_opens(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["published"])
    opened = payloads(where, "round_opened")[0]
    append(where, "round_opened", {**opened, "round_id": "r3"})
    decide.record_decision(
        where.journal,
        quote="One more.",
        decision={"action": "extend_rounds", "rounds": 1, "round_id": "r2"},
    )
    _, _, out = stage_of(status(where))
    assert "(research rounds planned: 2)" in out and "r3 research open" in out


def test_after_the_final_c2_a2_is_journaled_and_the_user_approves_the_freeze(
    finals_world, tmp_path
) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["proceed"])
    stage, action, _ = stage_of(status(where))
    assert stage == "c3-freeze"
    assert action == (
        "next action: C3: ask the user to approve the field freeze; journal their reply verbatim "
        "(it must be the latest action): uv run python scripts/top40v8_decide.py record "
        f'{USER_WORDS} --decision \'{{"action": "freeze"}}\''
    )
    without_a2 = Where(tmp_path / "x", journal=tmp_path / "x" / "journal.jsonl")
    without_a2.journal.parent.mkdir()
    lines = where.journal.read_bytes().splitlines(keepends=True)
    kept = [line for line in lines if b'"event_type":"activated_a2"' not in line]
    assert len(kept) == len(lines) - 1
    for line in kept:  # re-chained without A2: the same records, another journal
        record = json.loads(line)
        if record["sequence"] == 0:
            journal.initialize(without_a2.journal)
        journal.append(without_a2.journal, record["event_type"], record["payload"])
    stage, action, _ = stage_of(status(without_a2))
    assert stage == "activate-a2"
    assert action == (
        "next action: activate A2 (only after every desk-code commit): uv run python "
        "scripts/top40v8_activate.py A2"
    )


def test_an_approved_freeze_freezes_and_a_later_word_revokes_it(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["approved"])
    stage, action, _ = stage_of(status(where))
    assert stage == "freeze"
    assert action == (
        "next action: freeze the field: uv run python scripts/top40v8_freeze.py --round r2"
    )
    decide.record_decision(where.journal, quote="Hold on.", decision={"action": "hold"})
    stage, _, out = stage_of(status(where))  # a hold: no freeze, and the go-ahead is revoked
    assert stage == "held" and "when the stop is lifted, the next step is: c3-freeze" in out
    decide.record_decision(where.journal, quote="Carry on.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "c3-freeze"  # a resume is not a freeze go-ahead


def test_a_frozen_field_runs_its_sealed_batch(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["frozen"])
    stage, action, out = stage_of(status(where))
    assert stage == "holdout"
    assert action == (
        "next action: run the sealed holdout batch (no amendment is accepted after its first "
        "point): uv run python scripts/top40v8_holdout.py run --store-root "
        f"{finals_world['generation']}"
    )
    assert re.search(r"field frozen \(#\d+\): round r2, finalists team-0", out)


def test_a_batch_under_way_shows_counts_only_and_resumes(finals_world, tmp_path) -> None:
    first_point = through(finals_world, journal.SEALED_OBSERVED, 0) + 1
    where = at(finals_world, tmp_path, first_point)
    stage, action, out = stage_of(status(where))
    assert stage == "holdout"
    assert action == (
        "next action: resume the sealed batch (it runs only the points still to do): "
        f"uv run python scripts/top40v8_holdout.py run --store-root {finals_world['generation']}"
    )
    assert re.search(r"sealed batch [0-9a-f]{12}: 1 of 4 points journaled", out)
    (point,) = payloads(where, evaluate.OFFICIAL_EVALUATED)[-1:]
    sealed_line = next(line for line in out.splitlines() if line.startswith("sealed batch"))
    assert point["point"] not in sealed_line  # counts only
    observed = payloads(where, journal.SEALED_OBSERVED)[0]
    append(
        where,
        journal.INCIDENT,
        {"batch": observed["batch"], "stage": "holdout", "kind": "organizer_fault",
         "detail": "bwrap: no", "point": point["point"], "team": point["point"], "attempt": 2},
    )  # fmt: skip
    stage, action, out = stage_of(status(where))
    assert stage == "holdout"
    assert action.startswith("next action: repair the organizer faults, then resume the sealed")
    assert (
        "0 of 4 points journaled (every result stays private until the release); organizer "
        f"faults open: {point['point']}"
    ) in out


def test_the_batch_is_released_only_once_its_last_point_is_journaled(
    finals_world, tmp_path
) -> None:
    third = through(finals_world, evaluate.OFFICIAL_EVALUATED, 2, stage="holdout")
    stage, action, out = stage_of(status(at(finals_world, tmp_path, third)))
    assert stage == "holdout" and "3 of 4 points journaled" in out
    assert action.startswith("next action: resume the sealed batch")


def test_every_point_journaled_is_released(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["batch"])
    stage, action, out = stage_of(status(where))
    assert stage == "release"
    assert action == (
        "next action: release the batch, all or nothing: uv run python "
        "scripts/top40v8_holdout.py release"
    )
    assert "4 of 4 points journaled" in out
    assert "sealed_observed is journaled: no amendment is accepted any more" in out


def test_a_release_waits_for_the_users_desks(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["released"])
    stage, action, out = stage_of(status(where))
    assert stage == "c4-desks"
    assert action == (
        "next action: C4: build the decision table (uv run python scripts/top40v8_holdout.py "
        "table), show the user every finalist and every positive Sharpe, and journal their "
        f"reply verbatim: uv run python scripts/top40v8_decide.py record {USER_WORDS} --decision "
        '\'{"desks": {"desk-1": "team-NN", "desk-2": "team-NN", "desk-3": '
        "\"team-NN\"}}' --packet-sha256 <the table's sha256>"
    )
    (release,) = payloads(where, sealed.RELEASE_PUBLISHED)
    assert f"the pre-registered top, the audit record, {', '.join(release['top'])}" in out


def test_the_users_desks_are_caught_up(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["desks"])
    stage, action, _ = stage_of(status(where))
    assert stage == "catch-up"
    assert action == (
        "next action: catch the user's desks up to the launch Monday, on the frozen generation "
        "if it reaches that Monday (else a later one: the skill's Gaps): uv run python "
        f"scripts/top40v8_catchup.py --store-root {finals_world['generation']} --launch <the "
        "launch Monday> --selection desk-1=team-02,desk-2=team-01,desk-3=team-03"
    )


def test_the_catch_up_waits_for_the_users_c5(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["caught_up"])
    stage, action, out = stage_of(status(where))
    assert stage == "c5-launch"
    assert action == (
        "next action: C5: show the user the catch-up verdicts and ask for the go to deploy and "
        "launch (it must be their latest word, as the launch writer requires); journal their "
        f"reply verbatim: uv run python scripts/top40v8_decide.py record {USER_WORDS} --decision "
        '\'{"action": "launch", "launch": "2026-06-08"}\''
    )
    assert "catch-up verdicts (launch 2026-06-08): desk-1 " in out


def test_the_go_deploys_each_desk_then_one_launch_record(finals_world, tmp_path) -> None:
    paper = tmp_path / "paper-top40v8"
    where = at(finals_world, tmp_path, finals_world["marks"]["go"], paper=paper)
    stage, action, out = stage_of(status(where))
    assert stage == "deploy"
    assert action == (
        "next action: deploy each desk once, by the top40v8-monitor skill's 'Deploy and launch' "
        "runbook: uv run python scripts/top40v8_paper_deploy.py deploy --desk "
        f"paper-top40v8/<desk> --journal {where.journal} (with the runbook's other flags); "
        "still to deploy: desk-1, desk-2, desk-3, ensemble-sleeves"
    )
    for desk in DESKS[:2]:
        (paper / desk).mkdir(parents=True)
        (paper / desk / DESK_FILE).write_text("{}")
    (paper / DESKS[2]).mkdir()  # a directory without desk.json is not a deployed desk
    stage, action, out = stage_of(status(where))
    assert stage == "deploy" and action.endswith("still to deploy: desk-3, ensemble-sleeves")
    assert "2 of 4 deployed (desk.json), 0 of 4 with their desk_deployed record" in out
    for desk in DESKS[2:]:
        (paper / desk).mkdir(exist_ok=True)
        (paper / desk / DESK_FILE).write_text("{}")
    stage, action, out = stage_of(status(where))  # on disk, never journaled: a crashed deploy
    assert stage == "deploy"
    assert action == (
        "next action: complete each deployment's record (it adds the missing desk_deployed once): "
        "uv run python scripts/top40v8_paper_deploy.py verify --desk paper-top40v8/<desk> "
        f"--journal {where.journal}; for: {', '.join(sorted(DESKS))}"
    )
    assert "4 of 4 deployed (desk.json), 0 of 4 with their desk_deployed record" in out
    for desk in DESKS[:3]:
        append(where, DESK_DEPLOYED, {"desk": desk, "launch": "2026-06-08"})
    stage, action, _ = stage_of(status(where))
    assert stage == "deploy" and action.endswith(f"; for: {catchup.ENSEMBLE}")
    append(where, DESK_DEPLOYED, {"desk": catchup.ENSEMBLE, "launch": "2026-06-08"})
    stage, action, out = stage_of(status(where))
    assert stage == "launch-record"
    assert action == (
        "next action: journal the ONE launch record for all desks (once-only; it refuses unless "
        "A1 and A2 hold, the catch-up is complete, the user's C5 go is their latest word and "
        "every desk's desk_deployed matches its desk.json): uv run python "
        f"scripts/top40v8_paper_deploy.py launch --journal {where.journal}; then arm by the "
        "top40v8-monitor runbook"
    )
    assert "4 of 4 deployed (desk.json), 4 of 4 with their desk_deployed record" in out
    append(where, "launch", {"desks": list(DESKS), "launch": "2026-06-08"})
    stage, action, _ = stage_of(status(where))
    assert stage == "launched"
    decide.record_decision(
        where.journal, quote="Cancel round two.", decision={"action": "cancel", "scope": "r2"}
    )
    assert stage_of(status(where))[0] == "launched"  # launched: the desks are the monitor's
    assert action == (
        "next action: none in this skill's scope: the desks belong to the top40v8-monitor skill"
    )


def test_a_desk_deployed_before_the_users_desks_is_not_deployed(finals_world, tmp_path) -> None:
    """The launch writer counts a ``desk_deployed`` only after the C4 selection: so does the
    status."""

    paper = tmp_path / "paper-top40v8"
    early = at(finals_world, tmp_path, finals_world["marks"]["released"], paper=paper)
    for desk in DESKS:
        append(early, DESK_DEPLOYED, {"desk": desk, "launch": "2026-06-08"})
        (paper / desk).mkdir(parents=True)
        (paper / desk / DESK_FILE).write_text("{}")
    decide.record_decision(early.journal, quote="Desks.", decision={"desks": SELECTION})
    for verdict in world_payloads(finals_world, catchup.CATCHUP_VERDICT):
        append(early, catchup.CATCHUP_VERDICT, verdict)
    decide.record_decision(
        early.journal, quote="Go.", decision={"action": "launch", "launch": "2026-06-08"}
    )
    stage, action, _ = stage_of(status(early))
    assert stage == "deploy" and action.endswith(f"; for: {', '.join(sorted(DESKS))}")


def test_every_checkpoint_is_shown_by_its_latest_record(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["go"])
    _, _, out = stage_of(status(where))
    line = next(line for line in out.splitlines() if line.startswith("checkpoints"))
    assert re.fullmatch(
        r"checkpoints \(latest record\): C1 #\d+ \| C2 #\d+ \| C3 #\d+ \| C4 #\d+ \| C5 #\d+", line
    )


def world_payloads(world: dict, event: str) -> list[dict]:
    return [
        json.loads(line)["payload"]
        for line in world["bytes"].splitlines()
        if json.loads(line)["event_type"] == event
    ]


def test_evaluations_by_different_evaluators_run_every_team_again(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, through(finals_world, critic.CRITIC_REVIEWED))
    last = payloads(where, evaluate.OFFICIAL_EVALUATED)[-1]
    other = {**last["evaluator"], "fingerprint": "f" * 64}
    append(where, evaluate.OFFICIAL_EVALUATED, {**last, "evaluator": other})
    stage, action, _ = stage_of(status(where))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate every team again: uv run python scripts/top40v8_evaluate.py "
        f"evaluate --round r2 --store-root {finals_world['mount']} --final "
        "--rerun-reason '<why>'"
    )


def test_evaluations_older_than_a1s_latest_amendment_are_run_again(finals_world, tmp_path) -> None:
    """Fix round 2 (I1): after an amendment and its replace, every team evaluated before it is
    evaluated again, on the chain's IS mount; a team run since is not named again."""

    where = at(finals_world, tmp_path, through(finals_world, critic.CRITIC_REVIEWED))
    assert stage_of(status(where))[0] == "rank"
    link = rebind(where.journal, 1, mount_id="c" * 64, generation_id="d" * 64)
    assert stage_of(status(where))[0] == "replace-stages"
    replaced(where.journal, "completed")
    latest = {p["team"]: p for p in payloads(where, evaluate.OFFICIAL_EVALUATED)}
    stage, action, out = stage_of(status(where))
    assert stage == "evaluate"
    mount = "data/top40v8/mounts/is-" + "c" * 64
    assert action == (
        "next action: evaluate again on the amended A1 every team evaluated before it, on the "
        "chain's IS mount: uv run python scripts/top40v8_evaluate.py evaluate --round r2 "
        f"--store-root {mount} --final --rerun-reason 'A1 was amended (#{link.sequence})'"
    )
    assert (
        f"A1 was amended (#{link.sequence}) after {len(latest)} evaluations of round r2: they are "
        "stale (R-A1-AMENDMENT); the amendments rebound A1's IS mount, so evaluate and rank "
        "refuse every result on the old one -- data amended: re-evaluate every team "
        "(R-DATA-AMEND)" in out
    )
    first, *rest = sorted(latest)
    append(where, evaluate.OFFICIAL_EVALUATED, latest[first])  # run again since
    stage, action, _ = stage_of(status(where))
    assert stage == "evaluate"
    assert f"--final --teams {','.join(rest)} --rerun-reason" in action
    for team in rest:
        append(where, evaluate.OFFICIAL_EVALUATED, latest[team])
    assert stage_of(status(where))[0] == "rank"


def test_a_code_amendment_reruns_every_team_on_the_same_mount(finals_world, tmp_path) -> None:
    """Fix round 3: an amendment that rebinds no data re-evaluates every team on A1's own mount,
    with no word of a data amendment (R-DATA-AMEND is about a rebound mount)."""

    where = at(finals_world, tmp_path, through(finals_world, critic.CRITIC_REVIEWED))
    link = rebind(where.journal, 1, kit_closure_sha256="e" * 64)
    replaced(where.journal, "completed")
    stage, action, out = stage_of(status(where))
    assert stage == "evaluate"
    assert action == (
        "next action: evaluate again on the amended A1 every team evaluated before it: uv run "
        "python scripts/top40v8_evaluate.py evaluate --round r2 --store-root "
        f"{finals_world['mount']} --final --rerun-reason 'A1 was amended (#{link.sequence})'"
    )
    assert "data amended" not in out


def test_a_round_ranked_again_after_its_publication_is_published_again(
    finals_world, tmp_path
) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["published"])
    append(where, "is_ranked", payloads(where, "is_ranked")[-1])
    assert stage_of(status(where))[0] == "publish"


def test_an_answer_given_before_the_round_was_published_again_is_asked_again(
    finals_world, tmp_path
) -> None:
    """The user answered C2 on one packet; the round was then ranked and published again (a
    change after the ranking): the answer was given on another packet, so the status asks again.
    An extension stands (its re-run is the republication)."""

    where = at(finals_world, tmp_path, finals_world["marks"]["published"])
    answer = decide.record_decision(
        where.journal, quote="Proceed.", decision={"action": "proceed", "round_id": "r2"}
    )
    append(where, "is_ranked", payloads(where, "is_ranked")[-1])
    append(where, "scorecards_published", payloads(where, "scorecards_published")[-1])
    stage, _, out = stage_of(status(where))
    assert stage == "c2-decision"
    assert f"round r2 was published again after the user's answer (#{answer.sequence})" in out


def test_a_c2_answer_counts_only_after_the_publication(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["ranked"])
    decide.record_decision(
        where.journal, quote="Proceed.", decision={"action": "proceed", "round_id": "r2"}
    )
    for event in ("scorecards_published", "leaderboard_published"):
        append(where, event, world_payloads(finals_world, event)[-1])
    assert stage_of(status(where))[0] == "c2-decision"
    early = at(finals_world, tmp_path / "early", finals_world["marks"]["ranked"])
    decide.record_decision(
        early.journal,
        quote="One more round.",
        decision={"action": "extend_rounds", "rounds": 1, "round_id": "r2"},
    )
    for event in ("scorecards_published", "leaderboard_published"):
        append(early, event, world_payloads(finals_world, event)[-1])
    stage, _, out = stage_of(status(early))  # an extension before the packet is no answer
    assert stage == "c2-decision" and "(research rounds planned: 2)" in out


def test_only_a_selection_after_the_release_and_a_go_after_the_verdicts_count(
    finals_world, tmp_path
) -> None:
    early = at(finals_world, tmp_path / "early", finals_world["marks"]["batch"])
    decide.record_decision(early.journal, quote="Desks.", decision={"desks": SELECTION})
    append(
        early, sealed.RELEASE_PUBLISHED, world_payloads(finals_world, sealed.RELEASE_PUBLISHED)[0]
    )
    assert stage_of(status(early))[0] == "c4-desks"
    go_first = at(finals_world, tmp_path / "go", finals_world["marks"]["desks"])
    decide.record_decision(
        go_first.journal, quote="Go.", decision={"action": "launch", "launch": "2026-06-08"}
    )
    for verdict in world_payloads(finals_world, catchup.CATCHUP_VERDICT):
        append(go_first, catchup.CATCHUP_VERDICT, verdict)
    assert stage_of(status(go_first))[0] == "c5-launch"
    again = at(finals_world, tmp_path / "again", finals_world["marks"]["caught_up"])
    swapped = {"desk-1": "team-01", "desk-2": "team-02", "desk-3": "team-03"}
    decide.record_decision(again.journal, quote="Swap one and two.", decision={"desks": swapped})
    stage, action, _ = stage_of(status(again))
    assert stage == "catch-up"
    assert action.endswith("--selection desk-1=team-01,desk-2=team-02,desk-3=team-03")


NO_RETURN = "(R-POINT-OF-NO-RETURN)"


def test_an_amendment_approved_after_the_freeze_never_runs_the_sealed_batch(
    finals_world, tmp_path
) -> None:
    """Fix round 3 (N1, R-POINT-OF-NO-RETURN): the field is frozen, the user approves an amendment
    A1 can no longer take (A2 is journaled): stop and tell the user, never the sealed batch."""

    where = at(finals_world, tmp_path, finals_world["marks"]["frozen"])
    approval = decide.record_decision(
        where.journal, quote="Fix that bug first.", decision={"action": "amend", "reason": "bug"}
    )
    stage, action, out = stage_of(status(where))
    assert stage == "halted"
    assert action == (
        f"next action: none: stop and tell the user -- the user's word #{approval.sequence} "
        "approves an amendment of A1, which can no longer be honoured: A2 is journaled (amend "
        f"before A2, or not at all); never run the sealed holdout batch on it {NO_RETURN}. The "
        "way on is their new C3 answer, never a resume; journal it verbatim: uv run python "
        f'scripts/top40v8_decide.py record {USER_WORDS} --decision \'{{"action": "freeze"}}\''
    )
    assert "top40v8_holdout.py" not in action and "held back from: holdout" in out


@pytest.mark.parametrize(
    ("mark", "decision", "step", "words"),
    [
        ("frozen", {"action": "extend_rounds", "rounds": 1, "round_id": "r2"}, "holdout",
         "is 'extend_rounds': it withdraws the go-ahead this step stood on"),
        ("frozen", {"action": "cancel", "scope": "r2"}, "holdout", "is a cancel (scope 'r2')"),
        ("batch", {"action": "proceed", "round_id": "r2"}, "release",
         "is 'proceed': it withdraws the go-ahead this step stood on"),
        ("released", {"action": "amend", "reason": "late"}, "c4-desks", "approves an amendment"),
        ("go", {"action": "cancel", "scope": "r2"}, "c5-launch", "is a cancel (scope 'r2')"),
    ],
)  # fmt: skip
def test_no_finals_step_runs_on_a_word_that_withdraws_it(
    finals_world, tmp_path, mark, decision, step, words
) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"][mark])
    decide.record_decision(where.journal, quote="Words.", decision=decision)
    stage, action, out = stage_of(status(where))
    assert (
        stage == "halted"
        and words in action
        and f"{NO_RETURN}. The way on is their new C" in action
    )
    assert f"held back from: {step}" in out
    for script in ("top40v8_holdout.py", "top40v8_paper_deploy.py", "top40v8_catchup.py"):
        assert script not in action


@pytest.mark.parametrize(
    "decision",
    [
        {"action": "cancel", "scope": "r2"},
        {"action": "extend_rounds", "rounds": 1, "round_id": "r2"},
        {"action": "amend", "reason": "late"},
    ],
)
def test_a_resume_never_lifts_a_withdrawal_only_a_new_checkpoint_answer_does(
    finals_world, tmp_path, decision
) -> None:
    """Fix round 4 (R2-1, R-CANCEL-FINAL): after a cancel, an extension or an approval in the
    finals, a resume (even after a hold) leaves the step halted; the user's new C3 answer -- the
    freeze, given again -- is the way on."""

    where = at(finals_world, tmp_path, finals_world["marks"]["frozen"])
    decide.record_decision(where.journal, quote="Words.", decision=decision)
    assert stage_of(status(where))[0] == "halted"
    decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    stage, action, _ = stage_of(status(where))
    assert stage == "halted" and "The way on is their new C3 answer, never a resume" in action
    decide.record_decision(where.journal, quote="Hold.", decision={"action": "hold"})
    decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "halted"
    decide.record_decision(where.journal, quote="Freeze stands: go.", decision={"action": "freeze"})
    assert stage_of(status(where))[0] == "holdout"


def test_after_the_release_a_withdrawal_is_answered_by_the_desks_again(
    finals_world, tmp_path
) -> None:
    """R2-1 at C4: a cancel after the release halts; the user's new desks (C4) are the way on."""

    where = at(finals_world, tmp_path, finals_world["marks"]["released"])
    decide.record_decision(
        where.journal, quote="Cancel r2.", decision={"action": "cancel", "scope": "r2"}
    )
    stage, action, _ = stage_of(status(where))
    desks = '{"desks": {"desk-1": "team-NN", "desk-2": "team-NN", "desk-3": "team-NN"}}'
    assert stage == "halted" and action.endswith(f"record {USER_WORDS} --decision '{desks}'")
    decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "halted"
    decide.record_decision(where.journal, quote="Desks.", decision={"desks": SELECTION})
    assert stage_of(status(where))[0] == "catch-up"


def test_a_resume_after_a_hold_lets_the_sealed_batch_run(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["frozen"])
    decide.record_decision(where.journal, quote="Hold.", decision={"action": "hold"})
    assert stage_of(status(where))[0] == "held"
    decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    assert stage_of(status(where))[0] == "holdout"


def test_the_c5_go_must_be_the_users_latest_word_as_the_launch_writer_reads_it(
    finals_world, tmp_path
) -> None:
    """Fix round 3 (N4): go -> hold -> resume asks C5 again (the writer would refuse the launch);
    so does a go for another Monday."""

    paper = tmp_path / "paper-top40v8"
    where = at(finals_world, tmp_path, finals_world["marks"]["go"], paper=paper)
    assert stage_of(status(where))[0] == "deploy"
    decide.record_decision(where.journal, quote="Hold.", decision={"action": "hold"})
    assert stage_of(status(where))[0] == "held"
    resume = decide.record_decision(where.journal, quote="Resume.", decision={"action": "resume"})
    stage, action, out = stage_of(status(where))
    assert stage == "c5-launch"
    assert action == (
        "next action: C5: show the user the catch-up verdicts and ask for the go to deploy and "
        "launch (it must be their latest word, as the launch writer requires); journal their "
        f"reply verbatim: uv run python scripts/top40v8_decide.py record {USER_WORDS} --decision "
        '\'{"action": "launch", "launch": "2026-06-08"}\''
    )
    assert f"(their latest action: #{resume.sequence} 'resume')" in out
    decide.record_decision(
        where.journal,
        quote="Go on the 15th.",
        decision={"action": "launch", "launch": "2026-06-15"},
    )
    assert stage_of(status(where))[0] == "c5-launch"  # another Monday than the verdicts'
    decide.record_decision(
        where.journal, quote="Go on the 8th.", decision={"action": "launch", "launch": "2026-06-08"}
    )
    assert stage_of(status(where))[0] == "deploy"


def test_a_hold_in_the_finals_names_no_sealed_run(finals_world, tmp_path) -> None:
    where = at(finals_world, tmp_path, finals_world["marks"]["frozen"])
    decide.record_decision(where.journal, quote="Hold the holdout.", decision={"action": "hold"})
    stage, action, out = stage_of(status(where))
    assert stage == "held" and "top40v8_holdout.py" not in action
    assert "when the stop is lifted, the next step is: holdout" in out


# --------------------------------------------------------------------------------------------------
# read-only


def tree_state(*roots: Path) -> dict[str, tuple]:
    """Every entry under ``roots``: its kind, mode, size, mtime and (for a file) its sha256."""

    state: dict[str, tuple] = {}
    for root in roots:
        for path in sorted([root, *root.rglob("*")]):
            info = path.lstat()
            digest = (
                hashlib.sha256(path.read_bytes()).hexdigest() if stat.S_ISREG(info.st_mode) else ""
            )
            state[str(path)] = (
                stat.S_IFMT(info.st_mode),
                stat.S_IMODE(info.st_mode),
                info.st_size if stat.S_ISREG(info.st_mode) else 0,
                info.st_mtime_ns,
                digest,
            )
    return state


AUDIT_HOOK = """\
import os, sys
_log = os.environ.get("T8_AUDIT_LOG")
if _log:
    _fd = os.open(_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def _hook(event, args):
        if event == "open":
            path, mode, flags = args
            try:
                os.write(_fd, ("%r\\t%r\\t%r\\n" % (path, mode, flags)).encode("utf-8", "replace"))
            except Exception:
                pass

    sys.addaudithook(_hook)
"""
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def audited(where: Where, tmp: Path, *extra: str) -> tuple[subprocess.CompletedProcess, list]:
    """The status run with an audit hook (``sitecustomize``) logging every file it opens, its
    temporary files in a directory of their own."""

    hook = tmp / "audit-hook"
    hook.mkdir(parents=True, exist_ok=True)
    (hook / "sitecustomize.py").write_text(AUDIT_HOOK)
    log = tmp / "audit.log"
    scratch = tmp / "status-tmp"
    scratch.mkdir(exist_ok=True)
    done = status(
        where,
        *extra,
        env={
            "PYTHONPATH": f"{hook}{os.pathsep}{ROOT / 'src'}",
            "T8_AUDIT_LOG": str(log),
            "TMPDIR": str(scratch),
        },
    )
    opened = []
    for line in log.read_text(encoding="utf-8").splitlines():
        path, mode, flags = (ast.literal_eval(part) for part in line.split("\t"))
        opened.append((path, mode, flags))
    assert opened, "the audit hook saw nothing"
    assert list(scratch.iterdir()) == []  # its private copies are gone
    return done, opened


def forbidden_paths(*extra: Path) -> list[Path]:
    """Every salt store, key and token the status must never open: the tournament's own and the
    fixture worlds' (``extra``)."""

    return [
        Path(round_mod.PRIORITY_SALTS),
        Path(freeze.SALT_DIR),
        Path(activation_check.tournament_key_path()),
        Path(activation_check.rehearsal_key_path()),
        Path(jail.SECRETS),
        Path.home() / ".top40v8-secrets",
        *extra,
    ]


def check_read_only(opened: list, watched: list[Path], forbidden: list[Path]) -> int:
    count = 0
    for path, _mode, flags in opened:
        if isinstance(path, int):
            continue
        name = os.fsdecode(path)
        resolved = Path(os.path.abspath(name))
        for root in forbidden:
            assert not resolved.is_relative_to(Path(os.path.abspath(root))), f"opened {name}"
        assert not re.search(r"salt|signing\.key|top40v8-secrets", name), f"opened {name}"
        if any(resolved.is_relative_to(Path(os.path.abspath(root))) for root in watched):
            assert isinstance(flags, int) and flags & WRITE_FLAGS == 0, f"{name} opened {flags:o}"
            count += 1
    return count


def test_the_status_is_read_only_before_a1(tmp_path) -> None:
    where = ready(tmp_path)
    decide.record_decision(where.journal, quote="Go.", decision={"action": "activate"})
    watched = [tmp_path / "private"]
    before = tree_state(*watched)
    done, opened = audited(where, tmp_path / "audit")
    assert stage_of(done)[0] == "activate-a1"
    assert tree_state(*watched) == before
    assert check_read_only(opened, watched, forbidden_paths()) >= 2  # both journals


def test_the_status_is_read_only_mid_round_with_a_runner_holding_the_lock(
    round_world, tmp_path
) -> None:
    where = in_round(round_world, tmp_path, "r1_run")
    lock = round_mod.runner_lock_path(where.journal)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    watched = [where.journal.parent, round_world["organizer"], round_world["stage_root"]]
    forbidden = forbidden_paths(round_world["organizer"] / "salts")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = tree_state(*watched)
        done, opened = audited(where, tmp_path / "audit")
        after = tree_state(*watched)
    finally:
        os.close(fd)
    assert stage_of(done)[0] == "round-watch"
    assert after == before
    names = {os.fsdecode(path) for path, _, _ in opened if not isinstance(path, int)}
    assert str(lock) not in names  # the runner lock is read from /proc/locks, never opened
    assert any(name.endswith("/clocks/team-01.json") for name in names)  # read, and copied
    clock_lock = round_world["rounds"] / RESEARCH / "clocks" / "team-01.json.lock"
    assert clock_lock.exists() and str(clock_lock) not in names  # the runner's, never touched
    assert check_read_only(opened, watched, forbidden) >= 4


def test_the_status_is_read_only_in_the_finals(finals_world, tmp_path) -> None:
    paper = tmp_path / "paper-top40v8"
    for desk in DESKS[:2]:
        (paper / desk).mkdir(parents=True)
        (paper / desk / DESK_FILE).write_text("{}")
    where = at(finals_world, tmp_path, finals_world["marks"]["go"], paper=paper)
    watched = [where.journal.parent, paper, finals_world["tmp"]]
    forbidden = forbidden_paths(finals_world["salts"], finals_world["key"])
    before = tree_state(where.journal.parent, paper)
    done, opened = audited(where, tmp_path / "audit")
    assert stage_of(done)[0] == "deploy"
    assert tree_state(where.journal.parent, paper) == before
    assert check_read_only(opened, watched, forbidden) >= 1


def test_the_read_only_checks_catch_a_write_and_a_salt() -> None:
    watched = [Path("/srv/t")]
    with pytest.raises(AssertionError, match="opened"):
        check_read_only([("/srv/t/journal.jsonl", "a", os.O_WRONLY | os.O_APPEND)], watched, [])
    with pytest.raises(AssertionError, match="opened"):
        check_read_only([("/srv/x/priority-salts/r1.json", "rb", 0)], watched, [])
    with pytest.raises(AssertionError, match="opened"):
        check_read_only([("/srv/k/key", "rb", 0)], watched, [Path("/srv/k")])
    assert check_read_only([("/srv/t/journal.jsonl", "rb", os.O_RDONLY)], watched, []) == 1


# --------------------------------------------------------------------------------------------------
# the neutral organizer runbook (no host skill is distributed to participants)


def runbook_text() -> str:
    return RUNBOOK.read_text(encoding="utf-8")


def status_stages() -> dict[str, tuple[int, str]]:
    tree = ast.parse(STATUS.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "STAGES":
            return ast.literal_eval(node.value)
    raise AssertionError("no STAGES in the status script")


def test_organizer_runbook_keeps_current_authorization_and_participant_boundary() -> None:
    text = runbook_text()
    assert text.startswith("# V8 organizer runbook")
    for words in (
        "autonomous V8 implementation",
        "without repeated permission questions",
        "no A1/A2, real teams",
        "Git-free allowlisted kit",
        "Never fork",
        "gpt-6.1-sol",
        "explicit max",
        "CPUs 18 and 19",
        "temporary roots",
        "no-tool organizer review",
        "Native agents",
        "credentials",
    ):
        assert words in text
    assert ".codex/skills" not in text and "Opus" not in text and "Claude" not in text


def test_every_runbook_command_names_existing_scripts_and_supported_flags() -> None:
    text = runbook_text()
    assert check_commands(text) >= 20
    named = {script for script, _, _ in commands_in(text)}
    for script in (
        "status",
        "preflight",
        "build",
        "workspace",
        "spikes",
        "rehearsal",
        "activate",
        "decide",
        "round",
        "evaluate",
        "freeze",
        "holdout",
        "catchup",
        "paper_deploy",
        "ledger_witness",
    ):
        assert f"top40v8_{script}.py" in named
    assert "top40v8_service.sh" in named


def test_every_reported_status_stage_has_a_runbook_row() -> None:
    text = runbook_text()
    for key, (step, label) in status_stages().items():
        assert f"| {step} | `{key}` | {label} |" in text


def test_runbook_documents_the_enforced_decision_vocabulary() -> None:
    text = runbook_text()
    for action in decide.ACTIONS:
        assert f'"action": "{action}"' in text
    assert '{"desks": {' in text and '"scope": "tournament"' in text
    for word in ("C1", "C2", "C3", "C4", "C5"):
        assert word in text
    for words in (
        "actual words",
        "never fabricate a quote",
        "latest applicable decision",
        "resume lifts a hold only",
        "tournament cancel is final",
        "new journal",
        "cancelled round id is never reused",
    ):
        assert words in text


def test_runbook_keeps_pipeline_amendment_order_and_complete_host_evidence() -> None:
    text = runbook_text()
    section = text[
        text.index("## Source or data amendments") : text.index("## Future tournament decisions")
    ]
    order = [
        "Stop the round unit first",
        "complete pipeline",
        "fresh calibration",
        "manuals and kit",
        "actual user's amendment decision",
        "activate.py amend",
        "activate.py verify A1",
        "workspace.py replace",
        "re-evaluate every team",
        "Only then A2",
    ]
    positions = [section.index(word) for word in order]
    assert positions == sorted(positions)
    for words in (
        "--plan PLAN --receipt CHAIN",
        "actual argv",
        "executing source commit",
        "Do not restamp",
        "S0-S8",
        "successful compaction",
        "official-trials.jsonl",
        "never reads lane/ledger.jsonl",
        "even\n   without pending receipts",
        "copied head/counts",
        "All begins including orphans",
        "prospective observations",
    ):
        assert words in text
    assert "[MONITOR.md](MONITOR.md)" in text
    assert (RUNBOOK.parent / "MONITOR.md").is_file()


# --------------------------------------------------------------------------------------------------
# the user's words, byte for byte (R-QUOTE-VERBATIM), and decide's vocabulary

TRICKY = (
    'He said "go" -- it\'s $HOME and `uname` and $(rm -rf /) and !! and \\n, not a newline;\n'
    "\ta second line, café, with a trailing space and a CRLF \r\n"
)


def cli(script: str, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - fixed argv, never a shell
        [sys.executable, str(ROOT / "scripts" / script), *args],
        input=stdin,
        capture_output=True,
        timeout=300,
        cwd=ROOT,
        env={**os.environ, **THREADS, "PYTHONPATH": str(ROOT / "src")},
        check=False,
    )


def words_file(tmp: Path, text: str = TRICKY) -> Path:
    path = tmp / "words.txt"
    path.write_bytes(text.encode("utf-8"))
    return path


def test_decide_records_the_users_words_byte_for_byte_from_a_file_or_stdin(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    decision = json.dumps({"action": "hold"})
    done = cli("top40v8_decide.py", "record", "--journal", str(path),
               "--quote-file", str(words_file(tmp_path)), "--decision", decision)  # fmt: skip
    assert done.returncode == 0, done.stderr
    done = cli("top40v8_decide.py", "record", "--journal", str(path), "--quote-stdin",
               "--decision", json.dumps({"action": "resume"}), stdin=TRICKY.encode())  # fmt: skip
    assert done.returncode == 0, done.stderr
    quotes = [r.payload["quote"] for r in journal.read(path)]
    assert quotes == [TRICKY, TRICKY]
    _, _, out = stage_of(status(Where(tmp_path, journal=path)))
    digest = hashlib.sha256(TRICKY.encode("utf-8")).hexdigest()
    size = len(TRICKY.encode("utf-8"))
    assert f"its quote is {size} bytes, sha256 {digest}" in out
    (tmp_path / "latin.txt").write_bytes("café".encode("latin-1"))
    refused = cli("top40v8_decide.py", "record", "--journal", str(path), "--quote-file",
                  str(tmp_path / "latin.txt"), "--decision", decision)  # fmt: skip
    assert refused.returncode == 3 and b"not UTF-8" in refused.stderr
    missing = cli("top40v8_decide.py", "record", "--journal", str(path), "--quote-file",
                  str(tmp_path / "nowhere.txt"), "--decision", decision)  # fmt: skip
    assert missing.returncode == 3 and b"cannot be read" in missing.stderr
    assert len(journal.read(path)) == 2


def opened_round(tmp: Path) -> Path:
    path = tmp / "round" / "journal.jsonl"
    journal.initialize(path)
    journal.append(path, "round_opened", {"round_id": "r1", "kind": "research",
                                          "teams": ["team-01"]})  # fmt: skip
    return path


def test_round_pause_and_repair_take_their_words_byte_for_byte(tmp_path) -> None:
    path = opened_round(tmp_path)
    common = ["--round", "r1", "--journal", str(path), "--root", str(tmp_path / "root"),
              "--stage-map", str(tmp_path / "absent.json"),
              "--witness-out", str(tmp_path / "witness")]  # fmt: skip
    done = cli("top40v8_round.py", "pause", *common, "--quote-file", str(words_file(tmp_path)))
    assert done.returncode == 0, done.stderr
    done = cli(
        "top40v8_round.py", "pause", *common, "--off", "--quote-stdin", stdin=TRICKY.encode()
    )
    assert done.returncode == 0, done.stderr
    done = cli("top40v8_round.py", "repair", *common, "--team", "team-01", "--reason-file",
               str(words_file(tmp_path)))  # fmt: skip
    assert done.returncode == 0, done.stderr
    done = cli("top40v8_round.py", "repair", *common, "--team", "team-01", "--reason-stdin",
               "--action", "unpark", stdin=TRICKY.encode())  # fmt: skip
    assert done.returncode == 0, done.stderr
    pauses, unpauses, repairs = (
        [r.payload for r in journal.read(path) if r.event_type == kind and pick(r.payload)]
        for kind, pick in (
            (journal.USER_DECISION, lambda p: p["decision"]["action"] == "pause_round"),
            (journal.USER_DECISION, lambda p: p["decision"]["action"] == "unpause_round"),
            ("repair_granted", lambda p: True),
        )
    )
    assert [p["quote"] for p in pauses + unpauses] == [TRICKY, TRICKY]
    assert [p["reason"] for p in repairs] == [TRICKY, TRICKY]
    both = cli("top40v8_round.py", "pause", *common, "--quote", "x", "--quote-file", "f")
    assert both.returncode == 2  # one source of the words, never two


def test_a_thesis_ruling_takes_the_orchestrators_words_byte_for_byte(tmp_path, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location(
        "t33_round_cli", ROOT / "scripts" / "top40v8_round.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seen = {}

    def review(*_args, **kwargs):
        seen.update(kwargs)
        raise round_mod.RoundRefused("captured")

    monkeypatch.setattr(module.rounds, "thesis_review", review)
    monkeypatch.setattr(module.workspace, "load_stages", lambda _path: {})
    argv = ["thesis-review", "--round", "r1-thesis", "--journal", str(tmp_path / "j.jsonl"),
            "--stage-map", str(tmp_path / "m.json"), "--ruling", "T01/T02=keep"]  # fmt: skip
    assert module.main([*argv, "--quote-file", str(words_file(tmp_path))]) == 3
    assert seen["quote"] == TRICKY and seen["rulings"] == {"T01/T02": "keep"}
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(TRICKY.encode())))
    seen.clear()
    assert module.main([*argv, "--quote-stdin"]) == 3
    assert seen["quote"] == TRICKY


def test_a_critic_ruling_and_its_rescind_take_their_reasons_byte_for_byte(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    finding = {"kind": "counter_threshold", "severity": "violation", "attribution": "strategy",
               "evidence": "line 3", "lines": [3]}  # fmt: skip
    review = {"round_id": "r1", "team": "team-01", "candidate_sha": "c" * 64,
              "findings": [finding], "data_findings": []}  # fmt: skip
    journal.append(path, critic.CRITIC_REVIEWED, review)
    done = cli("top40v8_evaluate.py", "confirm", "--round", "r1", "--journal", str(path),
               "--team", "team-01", "--finding", "1", "--attribution", "strategy",
               "--reason-file", str(words_file(tmp_path)))  # fmt: skip
    assert done.returncode == 0, done.stderr
    confirmation = journal.read(path)[-1]
    done = cli("top40v8_evaluate.py", "rescind", "--round", "r1", "--journal", str(path),
               "--confirmation", confirmation.record_sha256, "--reason-stdin",
               stdin=TRICKY.encode())  # fmt: skip
    assert done.returncode == 0, done.stderr
    first, second = journal.read(path)[-2:]
    assert first.payload["reason"] == TRICKY and second.payload["reason"] == TRICKY


def test_decides_vocabulary_is_checked_before_anything_is_journaled(tmp_path) -> None:
    good = [
        {"action": "activate"},
        {"action": "activate", "rehearsal_completed": "a" * 64},
        {"action": "hold"},
        {"action": "resume"},
        {"action": "cancel", "scope": "tournament"},
        {"action": "cancel", "scope": "r2"},
        {"action": "proceed", "round_id": "r1"},
        {"action": "extend_rounds", "round_id": "r2", "rounds": 2},
        {"action": "freeze"},
        {"desks": {"desk-1": "team-01", "desk-2": "team-02", "desk-3": "team-03"}},
        {"action": "launch", "launch": "2026-11-02"},
        {"action": "amend", "reason": "the engine fix"},
        {"action": "select_desks", "teams": ["team-03"]},  # not in the vocabulary: as given
    ]
    bad = {
        "names no round": {"action": "hold", "round_id": "r1"},
        "names its scope": {"action": "cancel"},
        "names its scope ": {"action": "cancel", "scope": "Round One"},
        "names the round it answers": {"action": "proceed"},
        "positive integer": {"action": "extend_rounds", "round_id": "r2", "rounds": "2"},
        "positive integer ": {"action": "extend_rounds", "round_id": "r2", "rounds": 0},
        "positive integer  ": {"action": "extend_rounds", "round_id": "r2", "rounds": True},
        "its Monday": {"action": "launch", "launch": "2026-11-03"},
        "its Monday ": {"action": "launch", "launch": "2 Nov 2026"},
        "its Monday  ": {"action": "launch"},
        "each desk to its team": {"desks": {"desk-1": ""}},
        "each desk to its team ": {"desks": ["team-01"]},
        "names the fix it approves": {"action": "amend"},
        "names the fix it approves ": {"action": "amend", "reason": "  "},
    }
    for decision in good:
        assert decide.decision_problems(decision) == [], decision
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    for words, decision in bad.items():
        with pytest.raises(decide.DecisionError, match=words.strip()):
            decide.record_decision(path, quote="words", decision=decision)
    assert journal.read(path) == []
    assert decide.ACTIVATE == activation_check.ACTIVATE_ACTION
    assert decide.AMEND == activation_check.AMEND_ACTION and decide.AMEND in decide.ACTIONS
    assert decide.FREEZE == freeze.FREEZE_ACTION
    assert (decide.PROCEED, decide.EXTEND, decide.LAUNCH) == ("proceed", "extend_rounds", "launch")


@pytest.mark.parametrize(
    ("script", "sub", "flag"),
    [
        ("top40v8_decide.py", "record", "quote"),
        ("top40v8_round.py", "pause", "quote"),
        ("top40v8_round.py", "thesis-review", "quote"),
        ("top40v8_round.py", "repair", "reason"),
        ("top40v8_evaluate.py", "confirm", "reason"),
        ("top40v8_evaluate.py", "rescind", "reason"),
        ("top40v8_activate.py", "amend", "reason"),
        ("top40v8_workspace.py", "replace", "reason"),
    ],
)
def test_every_plain_words_flag_warns_about_shell_double_quotes(script, sub, flag) -> None:
    """Fix round 3 (N6): the plain ``--quote``/``--reason`` help points to the file form."""

    text = " ".join(help_text(script, sub).split())
    warning = f"shell double quotes can alter the text; prefer --{flag}-file"
    assert re.search(rf"--{flag} {flag.upper()} [^-]*-- {re.escape(warning)}", text), text


def test_the_runbook_records_words_through_files_and_uses_read_only_status() -> None:
    text = runbook_text()
    assert not re.search(r"--(quote|reason) [\"']", text)  # never words through a shell's quotes
    stages_table = text[text.index("## Status vocabulary") :]
    assert "top40v8_round.py status" not in stages_table  # the watch command is the status
    watch = [sub for script, sub, flags in commands_in(text) if script == "top40v8_status.py"]
    assert watch and "--quote-file WORDS" in text and "--reason-file WORDS" in text
    for script, sub, flags in commands_in(text):
        if not flags or "--help" in flags:
            continue
        if (script, sub) in {("top40v8_decide.py", "record"), ("top40v8_round.py", "pause")}:
            assert {"--quote-file", "--quote-stdin"} & set(flags), (script, sub, flags)
        if (script, sub) in {
            ("top40v8_evaluate.py", "confirm"),
            ("top40v8_evaluate.py", "rescind"),
        }:
            assert {"--reason-file", "--reason-stdin"} & set(flags), (script, sub, flags)
