"""Gap G1: the launch writer (closes C5).

``top40v8_paper_deploy.py deploy`` journals one ``desk_deployed`` per desk (idempotent: once per
``desk.json``); ``launch`` writes the ONE ``launch`` record, only when A1 and A2 are active, the
user's latest action is the C5 go (journaled verbatim through ``top40v8_decide.py record
--quote-file``), and every desk of the C4 selection and its catch-up has a ``desk_deployed`` whose
``desk.json`` still holds. Task 36's watchdog reads the record (NEVER-STARTED until it exists):
here through its own helper, ``top40v8_paper_healthcheck.py field``, run on the real tree the real
writer produced.

The world is a field root laid out as the checkout is: real desks deployed by the real CLI on the
fixture forward store (``forward_hours.desk_world``) under ``paper-top40v8/``, and the organizer
journal at ``tournament/top40-v8/private/journal.jsonl`` holding real, signed A1 and A2 records
over a scratch checkout (``finals.activate_scratch``). The journal is not the tournament's
(``probes.JOURNAL``), so the CLI takes the test key with ``--key-file``; a launch run as a
subprocess is told the scratch checkout is the one running (the activation's context) through
``activation_check.REPO_ROOT`` -- the one seam patched.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
from tests.fixtures.top40v8 import finals
from tests.fixtures.top40v8 import forward_hours as fh
from tests.tournament.test_v8_watchdog import (  # noqa: F401 -- fixtures used by name
    REARM,
    Bench,
    bench,
    crontab_untouched,
    proxy,
)

from crypto_trade.tournament.v8 import activation, activation_check, journal, paper_monitor
from crypto_trade.tournament.v8.desk import launch as launches
from crypto_trade.tournament.v8.desk import manifest, records

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "scripts" / "top40v8_paper_deploy.py"
DECIDE = ROOT / "scripts" / "top40v8_decide.py"
HEALTHCHECK = ROOT / "scripts" / "top40v8_paper_healthcheck.py"
HOUR = pd.Timedelta(hours=1)
LAUNCH = fh.LAUNCH
DAY = LAUNCH.date().isoformat()
SELECTION = {"desk-1": "m1", "desk-2": "m2"}
PLAN = {"desk-1": ("single", ["m1"]), "desk-2": ("single", ["m2"]), "ensemble-sleeves": (
    "sleeves", ["m1", "m2"])}  # fmt: skip
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
C5_WORDS = 'Go -- launch the three desks on Monday "13 Sep" as planned. $HOME stays\n'


@pytest.fixture(scope="module")
def world(tmp_path_factory) -> fh.DeskWorld:
    return fh.desk_world(
        tmp_path_factory.mktemp("launch-world"),
        members={"m1": "stateless.py", "m2": "honest_rank.py"},
    )


def run(script: Path, *args: str, checkout: Path | None = None) -> subprocess.CompletedProcess:
    """A CLI as a subprocess (``PYTHONPATH``: the tree under test). With ``checkout``, the
    scratch checkout the activations were made in is the one running."""

    env = {**os.environ, **THREADS, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(ROOT / "src")}
    argv = [sys.executable, str(script), *args]
    if checkout is not None:
        code = (
            "import importlib.util, sys; from pathlib import Path\n"
            "from crypto_trade.tournament.v8 import activation_check\n"
            f"activation_check.REPO_ROOT = Path({str(checkout)!r})\n"
            f"spec = importlib.util.spec_from_file_location('cli', {str(script)!r})\n"
            "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
            "sys.exit(module.main(sys.argv[1:]))\n"
        )
        argv = [sys.executable, "-c", code, *args]
    return subprocess.run(  # noqa: S603 - fixed argv
        argv, capture_output=True, text=True, timeout=600, env=env, cwd=ROOT, check=False
    )


def verdict(
    desk: str,
    members: list[str],
    attempt: str = "attempt-01",
    streams: Path | None = None,
    *,
    batch: str = "b" * 64,
) -> dict:
    """A ``catchup_verdict`` as ``catchup.run_catchup`` journals it (one per desk of the plan).
    ``streams``: the directory of the members' frozen stream files, whose records (path and
    sha256) the verdict then carries, as every real one does -- the deploy binds them. ``batch``:
    the frozen field's (``fh.frozen_field``), whose candidates the deploy and the launch bind."""

    body = {
        "batch": batch,
        "attempt": 1,
        "attempt_dir": attempt,
        "desks": list(PLAN),
        "desk": desk,
        "construction": PLAN[desk][0],
        "launch": LAUNCH.isoformat(),
        "verdict": "ok",
        "members": [
            {"team": team, "share": 0.0, "verdict": "ok", "codes": [], "notes": []}
            for team in members
        ],
        **(
            {}
            if streams is None
            else {
                "streams": {
                    team: {
                        "path": str(streams / f"{team}.books.parquet"),
                        "sha256": hashlib.sha256(
                            (streams / f"{team}.books.parquet").read_bytes()
                        ).hexdigest(),
                    }
                    for team in members
                }
            }
        ),
    }
    return body


class Field:
    """The field root, its journal (A1 and A2 active, C4 chosen, the catch-up complete) and the
    deploys still to do."""

    def __init__(self, tmp_path: Path, world: fh.DeskWorld, monkeypatch):
        self.root = tmp_path / "field"
        self.world = world
        self.journal = self.root / paper_monitor.JOURNAL
        self.journal.parent.mkdir(parents=True)
        self.paper = self.root / paper_monitor.PAPER
        self.key_file = finals.write_key(tmp_path / "keys" / "signing.key")
        self.checkout = finals.use_checkout(tmp_path / "checkout", monkeypatch)
        journal.initialize(self.journal)
        self.activation = finals.activate_scratch(
            tmp_path / "activation", self.journal, generation_id="a" * 64, mount_id="b" * 64
        )
        self.streams = tmp_path / "streams"
        self.streams.mkdir()
        for lane, stream in world.streams.items():
            stream.to_frame().to_parquet(self.streams / f"{lane}.books.parquet", index=False)
        self.words = tmp_path / "c5-words.txt"
        self.words.write_bytes(C5_WORDS.encode())
        self.batch: str | None = None

    def choose(self) -> None:
        journal.append(
            self.journal,
            journal.USER_DECISION,
            {"quote": "desk-1 m1, desk-2 m2", "decision": {"desks": dict(SELECTION)}},
        )

    def catch_up(self, attempt: str = "attempt-01") -> None:
        if self.batch is None:  # the frozen field the verdicts rest on (R-DESK-IS-FROZEN)
            lanes = {lane for _, members in PLAN.values() for lane in members}
            candidates = {lane: self.world.submissions[lane] for lane in sorted(lanes)}
            self.batch = fh.frozen_field(self.journal, candidates)
        for desk, (_, members) in PLAN.items():
            journal.append(
                self.journal,
                "catchup_verdict",
                verdict(desk, members, attempt, self.streams, batch=self.batch),
            )

    def deploy_args(self, desk: str) -> list[str]:
        construction, members = PLAN[desk]
        args = ["--now", (LAUNCH - HOUR).isoformat(), "deploy", "--desk", str(self.paper / desk)]
        args += ["--name", desk, "--construction", construction]
        for lane in members:
            args += ["--member", f"{lane}={self.world.submissions[lane]}"]
            args += ["--stream", f"{lane}={self.streams / f'{lane}.books.parquet'}"]
        args += ["--secret-start", str(fh.SECRET_START), "--launch", DAY]
        args += [
            "--store",
            str(self.world.store),
            "--bridge-start",
            fh.BRIDGE_START.date().isoformat(),
        ]
        return [*args, "--journal", str(self.journal)]

    def deploy(self, desk: str) -> subprocess.CompletedProcess:
        return run(DEPLOY, *self.deploy_args(desk))

    def go(self, decision: dict | None = None) -> subprocess.CompletedProcess:
        decision = {"action": "launch", "launch": DAY} if decision is None else decision
        return run(
            DECIDE, "record", "--journal", str(self.journal), "--quote-file", str(self.words),
            "--decision", json.dumps(decision),
        )  # fmt: skip

    def launch_cli(self, *extra: str) -> subprocess.CompletedProcess:
        return run(
            DEPLOY, "launch", "--journal", str(self.journal), "--key-file", str(self.key_file),
            *extra, checkout=self.checkout,
        )  # fmt: skip

    def events(self, event: str) -> list[journal.Record]:
        return [r for r in journal.read(self.journal) if r.event_type == event]

    def field_state(self) -> str:
        done = run(HEALTHCHECK, "--root", str(self.root), "field")
        assert done.returncode == 0, done.stdout + done.stderr
        lines = dict(line.split("\t", 1) for line in done.stdout.splitlines() if "\t" in line)
        return lines["state"]


@pytest.fixture
def field(tmp_path, world, monkeypatch) -> Field:
    return Field(tmp_path, world, monkeypatch)


@pytest.fixture(scope="module")
def deployed_field(tmp_path_factory, world) -> tuple[Field, bytes, dict]:
    """One field taken through C4, the catch-up and every deploy by the real CLI, built once (a
    desk is deployed once): its journal's bytes are kept, and each test puts them back on the
    journal's own path before it acts -- an activation binds its journal's path, so a copy
    elsewhere would be another journal (``finals.keep``)."""

    tmp = tmp_path_factory.mktemp("launch-deployed")
    with pytest.MonkeyPatch.context() as patch:
        made = Field(tmp, world, patch)
        made.choose()
        made.catch_up()
        outputs = {desk: made.deploy(desk) for desk in PLAN}
    return made, made.journal.read_bytes(), outputs


@pytest.fixture
def deployed(deployed_field) -> Field:
    made, data, _ = deployed_field
    made.journal.write_bytes(data)
    return made


def test_rehearsal_records_the_action_and_day_the_real_launch_gate_accepts(deployed, monkeypatch):
    from tests.tournament.test_v8_rehearsal import driver

    module = driver()
    monkeypatch.setattr(module.rounds, "REHEARSAL_JOURNAL", deployed.journal)
    module.authorize_launch(LAUNCH)
    result = deployed.launch_cli()
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(deployed.events(launches.LAUNCH)) == 1


# --------------------------------------------------------------------------------------------------
# desk_deployed


def test_deploy_journals_one_desk_deployed_per_desk(deployed_field, deployed) -> None:
    made = deployed
    for desk, done in deployed_field[2].items():
        assert done.returncode == 0, done.stderr
        printed = json.loads(done.stdout)
        assert printed["desk"] == desk and printed["journaled"] is not None
    found = {r.payload["desk"]: r.payload for r in made.events(launches.DESK_DEPLOYED)}
    assert sorted(found) == sorted(PLAN)
    for desk, (construction, members) in PLAN.items():
        payload = found[desk]
        body = (made.paper / desk / records.DESK_FILE).read_bytes()
        assert payload["desk_json_sha256"] == finals.sha(body)
        # the very identity the monitor keys its cursor by (Task 36)
        assert payload["desk_json_sha256"] == paper_monitor.desk_identity(
            made.root, Path(paper_monitor.PAPER) / desk
        )
        assert payload["construction"] == construction and payload["members"] == members
        assert payload["bundle_digest"] == json.loads(body)["bundle"]["sha256"]
        assert payload["launch"] == DAY and payload["path"] == str(made.paper / desk)


def test_deploying_the_same_desk_again_journals_nothing_new(deployed) -> None:
    made = deployed
    before = made.journal.read_bytes()
    again = made.deploy("desk-1")
    assert again.returncode == 3 and "FileExistsError" in again.stderr
    assert made.journal.read_bytes() == before
    # verify --journal completes a deploy whose record is missing -- once
    verified = run(
        DEPLOY, "verify", "--desk", str(made.paper / "desk-1"), "--journal", str(made.journal)
    )
    assert verified.returncode == 0 and json.loads(verified.stdout)["journaled"] is None
    assert made.journal.read_bytes() == before


def test_verify_journals_a_deployment_the_journal_lacks_once(field, world) -> None:
    field.choose()
    field.catch_up()
    lean = field.root / "lean.jsonl"  # a journal the deploy wrote to, then lost
    shutil.copyfile(field.journal, lean)
    args = field.deploy_args("desk-1")
    args[-1] = str(lean)
    assert run(DEPLOY, *args).returncode == 0
    assert not field.events(launches.DESK_DEPLOYED)
    desk = str(field.paper / "desk-1")
    first = run(DEPLOY, "verify", "--desk", desk, "--journal", str(field.journal))
    assert first.returncode == 0 and json.loads(first.stdout)["journaled"] is not None
    second = run(DEPLOY, "verify", "--desk", desk, "--journal", str(field.journal))
    assert second.returncode == 0 and json.loads(second.stdout)["journaled"] is None
    assert len(field.events(launches.DESK_DEPLOYED)) == 1


# --------------------------------------------------------------------------------------------------
# the launch


def test_the_launch_is_written_once_and_starts_the_field(deployed) -> None:
    made = deployed
    assert made.field_state() == paper_monitor.NOT_LAUNCHED  # the watchdog: NEVER-STARTED
    refused = made.launch_cli()
    assert refused.returncode == 3 and "go to launch (C5)" in refused.stderr
    go = made.go()
    assert go.returncode == 0, go.stderr
    (c5,) = [
        r
        for r in made.events(journal.USER_DECISION)
        if r.payload["decision"].get("action") == "launch"
    ]
    assert c5.payload["quote"] == C5_WORDS  # byte for byte, from the file
    done = made.launch_cli()
    assert done.returncode == 0, done.stderr
    (record,) = made.events(launches.LAUNCH)
    payload = record.payload
    assert payload["launch"] == DAY
    deployed_records = {r.payload["desk"]: r for r in made.events(launches.DESK_DEPLOYED)}
    assert [item["desk"] for item in payload["desks"]] == sorted(PLAN)
    for item in payload["desks"]:
        source = deployed_records[item["desk"]]
        assert item["desk_deployed_sha256"] == source.record_sha256
        assert item["bundle_digest"] == source.payload["bundle_digest"]
        assert item["desk_json_sha256"] == source.payload["desk_json_sha256"]
    assert payload["decision"]["record_sha256"] == c5.record_sha256
    a1, a2 = (activation.journaled(journal.read(made.journal), k)[0] for k in ("A1", "A2"))
    assert (
        payload["a1_sha256"] == a1["record_sha256"] and payload["a2_sha256"] == a2["record_sha256"]
    )
    assert made.field_state() == paper_monitor.LAUNCHED  # the watchdog starts the field
    assert paper_monitor.launch_records(made.root) == 1
    again = made.launch_cli()
    assert again.returncode == 3 and "happens once" in again.stderr
    assert len(made.events(launches.LAUNCH)) == 1


def test_the_launch_needs_every_deployed_desk_still_as_deployed(deployed) -> None:
    made = deployed
    assert made.go().returncode == 0
    ensemble = made.paper / "ensemble-sleeves"
    moved = made.root / "ensemble-aside"
    body = ensemble / records.DESK_FILE
    original = body.read_bytes()
    ensemble.rename(moved)
    try:
        done = made.launch_cli()
        assert done.returncode == 3 and "ensemble-sleeves" in done.stderr
    finally:
        moved.rename(ensemble)
    body.chmod(0o644)
    body.write_bytes(original + b" ")
    try:
        done = made.launch_cli()
        assert done.returncode == 3 and "not the deployment its desk_deployed" in done.stderr
    finally:
        body.write_bytes(original)
    assert not made.events(launches.LAUNCH)
    assert made.launch_cli().returncode == 0


def test_the_launch_refuses_a_member_swapped_after_the_deploy(deployed) -> None:
    """Finding 3 of the adversarial review (R-DESK-IS-FROZEN), on the real path: a member's
    ``strategy.py`` replaced after its deploy -- the desk's ``desk.json`` untouched, so its
    ``desk_deployed`` identity still holds -- refuses the once-only launch record (exit 3, nothing
    journaled); with the frozen file back, the desk launches."""

    made = deployed
    assert made.go().returncode == 0
    source = manifest.strategy_path(made.paper / "desk-1", "m1")
    original = source.read_bytes()
    source.parent.chmod(0o755)
    source.chmod(0o644)
    source.write_bytes(made.world.submissions["m2"].read_bytes())  # another finalist's file
    before = made.journal.read_bytes()
    try:
        done = made.launch_cli()
        assert done.returncode == 3, done.stdout + done.stderr
        assert "is not m1's frozen candidate" in done.stderr
        assert made.journal.read_bytes() == before and not made.events(launches.LAUNCH)
    finally:
        source.write_bytes(original)
        source.chmod(0o444)
        source.parent.chmod(0o555)
    done = made.launch_cli()
    assert done.returncode == 0, done.stderr


def test_a_synthetic_desk_runs_its_frozen_candidates(tmp_path) -> None:
    """``launch_payload`` itself: a member file that is not its team's frozen candidate, and a
    verdict of another frozen field, are refused."""

    made = Synthetic(tmp_path)
    made.choose()
    made.catch_up()
    for desk in PLAN:
        made.deploy(desk)
    made.go()
    swapped = manifest.strategy_path(made.tmp / "paper" / "ensemble-sleeves", "m2")
    original = swapped.read_bytes()
    swapped.write_bytes(original + b"# an older candidate\n")
    with pytest.raises(launches.LaunchRefused, match="is not m2's frozen candidate"):
        made.payload()
    swapped.write_bytes(original)
    assert made.payload()["launch"] == DAY
    other = Synthetic(tmp_path / "other")
    other.choose()
    for desk, (_, members) in PLAN.items():
        journal.append(other.path, "catchup_verdict", verdict(desk, members, batch="c" * 64))
    for desk in PLAN:
        other.deploy(desk)
    other.go()
    with pytest.raises(launches.LaunchRefused, match="not the frozen field's"):
        other.payload()


def test_the_launch_refuses_a_desk_of_the_selection_never_deployed(field) -> None:
    field.choose()
    field.catch_up()
    assert field.deploy("desk-1").returncode == 0
    assert field.go().returncode == 0
    done = field.launch_cli()
    assert done.returncode == 3 and "desk desk-2 has no desk_deployed record" in done.stderr
    assert not field.events(launches.LAUNCH)


@pytest.mark.parametrize(
    ("after", "message"),
    [
        ({"action": "hold"}, "latest action is not the go to launch"),
        ({"action": "launch", "launch": "2021-09-20"}, "names '2021-09-20'"),
    ],
    ids=["a-hold-after-the-go", "another-monday"],
)
def test_the_launch_needs_the_users_latest_action_to_be_the_go(deployed, after, message) -> None:
    made = deployed
    assert made.go().returncode == 0
    assert made.go(after).returncode == 0
    done = made.launch_cli()
    assert done.returncode == 3 and message in done.stderr
    assert not made.events(launches.LAUNCH)


@pytest.mark.parametrize(
    ("stop", "message"),
    [
        ({"action": "hold"}, "hold (#"),
        ({"action": "cancel", "scope": "tournament"}, "cancelled the tournament"),
    ],
    ids=["a-hold-never-lifted", "a-cancel-of-the-tournament"],
)
def test_the_launch_refuses_a_stop_the_go_never_lifted(deployed, stop, message) -> None:
    """Task 38 (R-POINT-OF-NO-RETURN-ENFORCED): the go being the user's latest action is not
    enough. A hold given before it and never lifted by a resume, or a cancel of the tournament
    (final), stops the launch -- exit 3, nothing journaled -- as the status reads the same words
    (``user_word.finals_problem``). After a hold, the resume and a new go launch."""

    made = deployed
    assert made.go(stop).returncode == 0
    assert made.go().returncode == 0  # the go is the latest action; the stop still stands
    before = made.journal.read_bytes()
    done = made.launch_cli()
    assert done.returncode == 3, done.stdout + done.stderr
    assert "the user's word stops the launch" in done.stderr and message in done.stderr
    assert made.journal.read_bytes() == before and not made.events(launches.LAUNCH)
    if stop["action"] == "hold":
        assert made.go({"action": "resume"}).returncode == 0
        assert made.go().returncode == 0
        done = made.launch_cli()
        assert done.returncode == 0, done.stderr
        assert len(made.events(launches.LAUNCH)) == 1


def test_a_go_given_before_the_catch_up_is_stale(field) -> None:
    field.choose()
    assert field.go().returncode == 0  # the go, then the catch-up it never saw
    field.catch_up()
    done = field.launch_cli()  # refused before any desk is looked at
    assert done.returncode == 3 and "before the desk selection or the catch-up" in done.stderr


def test_the_launch_needs_a2(tmp_path, monkeypatch) -> None:
    """In process: an A1 alone (no A2) is refused, and so is a journal whose A2 no longer holds."""

    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    finals.use_checkout(tmp_path / "checkout", monkeypatch)
    made = finals.activate_scratch(
        tmp_path / "act", path, generation_id="a" * 64, mount_id="b" * 64
    )
    data = path.read_bytes()
    path.write_bytes(b"".join(data.splitlines(keepends=True)[:-1]))  # A1 alone: no A2 yet
    with pytest.raises(launches.LaunchRefused, match="activated_a2: the journal holds 0"):
        launches.launch(path, key=finals.KEY)
    path.write_bytes(data)
    made["a2_file"].write_text("BOUND_BY = 'edited after A2'\n")
    with pytest.raises(launches.LaunchRefused, match="A1 and A2 must be active"):
        launches.launch(path, key=finals.KEY)
    assert not [r for r in journal.read(path) if r.event_type == launches.LAUNCH]


def test_the_launch_needs_the_c4_selection_and_a_complete_catch_up(tmp_path, monkeypatch) -> None:
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    finals.use_checkout(tmp_path / "checkout", monkeypatch)
    finals.activate_scratch(tmp_path / "act", path, generation_id="a" * 64, mount_id="b" * 64)
    with pytest.raises(launches.LaunchRefused, match=r"not chosen the desks \(C4\)"):
        launches.launch(path, key=finals.KEY)
    journal.append(
        path, journal.USER_DECISION, {"quote": "these", "decision": {"desks": dict(SELECTION)}}
    )
    journal.append(path, "catchup_verdict", verdict("desk-1", ["m1"]))  # one desk of three
    with pytest.raises(launches.LaunchRefused, match="catch-up after the user's desk selection"):
        launches.launch(path, key=finals.KEY)


def test_the_launch_subcommand_refuses_a_key_file_on_the_tournament_journal(tmp_path) -> None:
    done = run(
        DEPLOY, "launch", "--journal", str(ROOT / paper_monitor.JOURNAL),
        "--key-file", str(tmp_path / "k"),
    )  # fmt: skip
    assert done.returncode == 3 and "key is fixed" in done.stderr
    assert (
        activation_check.journal_kind(ROOT / paper_monitor.JOURNAL) == activation_check.TOURNAMENT
    )


# --------------------------------------------------------------------------------------------------
# launch_payload on synthetic journals: the order of the records and what each desk must be


class Synthetic:
    """A journal of C4, catch-up verdicts, deployments and a C5, written by hand: desks are a
    ``desk.json`` each and their members' frozen ``strategy.py`` (all ``launch_payload`` hashes),
    on a frozen field (``fh.frozen_field``) whose candidates they are."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.path = tmp_path / "synthetic.jsonl"
        journal.initialize(self.path)
        self.candidates = {}
        for lane in ("m1", "m2", "m3"):
            source = tmp_path / "candidates" / lane / "strategy.py"
            source.parent.mkdir(parents=True)
            source.write_text(f"# the frozen candidate of {lane}\n")
            self.candidates[lane] = source
        self.batch = fh.frozen_field(self.path, self.candidates)

    def choose(self, selection: dict | None = None) -> None:
        decision = {"desks": dict(SELECTION if selection is None else selection)}
        journal.append(self.path, journal.USER_DECISION, {"quote": "these", "decision": decision})

    def catch_up(self) -> None:
        for desk, (_, members) in PLAN.items():
            journal.append(self.path, "catchup_verdict", verdict(desk, members, batch=self.batch))

    def deploy(self, desk: str, members: list[str] | None = None, *, day: str = DAY) -> None:
        root = self.tmp / "paper" / desk
        root.mkdir(parents=True, exist_ok=True)
        (root / records.DESK_FILE).write_text(json.dumps({"name": desk, "day": day}))
        lanes = list(PLAN.get(desk, ("", []))[1] if members is None else members)
        for lane in lanes:
            source = manifest.strategy_path(root, lane)
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(self.candidates[lane].read_bytes())
        payload = {
            "desk": desk,
            "path": str(root),
            "construction": PLAN.get(desk, ("single", []))[0],
            "members": lanes,
            "weights": [1.0],
            "bundle_digest": "d" * 64,
            "desk_json_sha256": launches.desk_json_sha256(root),
            "launch": day,
            "base": "g" * 64,
        }
        journal.append(self.path, launches.DESK_DEPLOYED, payload)

    def go(self) -> None:
        journal.append(
            self.path,
            journal.USER_DECISION,
            {"quote": "go", "decision": {"action": "launch", "launch": DAY}},
        )

    def payload(self) -> dict:
        return launches.launch_payload(
            journal.read(self.path), a1_sha256="1" * 64, a2_sha256="2" * 64
        )


def test_a_synthetic_journal_launches_when_everything_holds(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.choose()
    made.catch_up()
    for desk in PLAN:
        made.deploy(desk)
    made.go()
    payload = made.payload()
    assert [item["desk"] for item in payload["desks"]] == sorted(PLAN)
    assert payload["launch"] == DAY and payload["a1_sha256"] == "1" * 64


def test_the_catch_up_must_follow_the_selection(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.catch_up()  # verdicts of an earlier selection
    made.choose()
    for desk in PLAN:
        made.deploy(desk)
    made.go()
    with pytest.raises(launches.LaunchRefused, match="catch-up after the user's desk selection"):
        made.payload()


def test_a_desk_deployed_before_the_selection_does_not_count(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.deploy("desk-2")  # deployed for an earlier selection
    made.choose()
    made.catch_up()
    made.deploy("desk-1")
    made.deploy("ensemble-sleeves")
    made.go()
    with pytest.raises(launches.LaunchRefused, match="desk desk-2 has no desk_deployed"):
        made.payload()


def test_every_desk_is_deployed_for_the_launch_monday(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.choose()
    made.catch_up()
    made.deploy("desk-1")
    made.deploy("desk-2", day="2021-09-20")
    made.deploy("ensemble-sleeves")
    made.go()
    with pytest.raises(launches.LaunchRefused, match="desk desk-2 was deployed for 2021-09-20"):
        made.payload()


def test_every_desk_deploys_the_members_its_verdict_names(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.choose()
    made.catch_up()
    made.deploy("desk-1")
    made.deploy("desk-2")
    made.deploy("ensemble-sleeves", ["m1"])  # a sleeve short
    made.go()
    with pytest.raises(launches.LaunchRefused, match="its catch-up verdict names"):
        made.payload()


def test_a_selected_desk_without_a_catch_up_verdict_is_refused(tmp_path) -> None:
    """M4 (fix round 1): every chosen desk is caught up before it launches -- even one that
    deploys exactly the team the user chose."""

    made = Synthetic(tmp_path)
    made.choose({**SELECTION, "desk-3": "m3"})
    made.catch_up()  # the catch-up named desk-1, desk-2 and the ensemble only
    for desk in PLAN:
        made.deploy(desk)
    made.deploy("desk-3", ["m3"])
    made.go()
    with pytest.raises(
        launches.LaunchRefused, match=r"selected desks \['desk-3'\] have no verdict"
    ):
        made.payload()


def test_a_verdict_for_another_team_than_the_chosen_one_is_refused(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.choose({"desk-1": "m2", "desk-2": "m1"})  # the user's words, the catch-up's swapped
    made.catch_up()
    for desk in PLAN:
        made.deploy(desk)
    made.go()
    with pytest.raises(launches.LaunchRefused, match="but the user chose m2 for it"):
        made.payload()


def test_the_launch_waits_for_no_other_finals_step(tmp_path) -> None:
    """Under the finals lock, as every finals writer: one held elsewhere refuses the launch."""

    made = Synthetic(tmp_path)
    with activation.finals_lock(made.path):
        with pytest.raises(activation.ActivationError, match="another finals step holds"):
            launches.launch(made.path, key=finals.KEY)


def test_the_catch_up_verdicts_name_one_launch_monday(tmp_path) -> None:
    made = Synthetic(tmp_path)
    made.choose()
    for desk, (_, members) in PLAN.items():
        body = verdict(desk, members, batch=made.batch)
        if desk == "desk-2":
            body["launch"] = "2021-09-20T00:00:00+00:00"
        journal.append(made.path, "catchup_verdict", body)
    for desk in PLAN:
        made.deploy(desk)
    made.go()
    with pytest.raises(launches.LaunchRefused, match="name no single launch Monday"):
        made.payload()


# --------------------------------------------------------------------------------------------------
# the re-arm path on a real launch record (Task 36 polish)


def test_the_rearm_install_arms_on_the_launch_record_the_cli_writes(
    bench: Bench,  # noqa: F811 -- the watchdog's bench fixture, imported by name
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The cron re-arm check reads the launch record that ``top40v8_paper_deploy.py launch``
    itself writes -- A1 and A2 active, the C4 selection, the catch-up after it, every desk's
    ``desk_deployed`` against its ``desk.json``, the C5 go -- never only a hand-written one: before
    it ``--install`` is refused and nothing is written; after it, ``--install`` arms the block
    and the check reads ARMED."""

    path = bench.root / paper_monitor.JOURNAL
    path.parent.mkdir(parents=True, exist_ok=True)
    journal.initialize(path)
    key_file = finals.write_key(tmp_path / "keys" / "signing.key")
    checkout = finals.use_checkout(tmp_path / "checkout", monkeypatch)
    finals.activate_scratch(
        tmp_path / "activation", path, generation_id="a" * 64, mount_id="b" * 64
    )
    journal.append(
        path, journal.USER_DECISION, {"quote": "these", "decision": {"desks": dict(SELECTION)}}
    )
    candidates = {}  # the frozen field the verdicts rest on (R-DESK-IS-FROZEN)
    for lane in ("m1", "m2"):
        candidates[lane] = tmp_path / "candidates" / lane / "strategy.py"
        candidates[lane].parent.mkdir(parents=True)
        candidates[lane].write_text(f"# the frozen candidate of {lane}\n")
    batch = fh.frozen_field(path, candidates)
    for desk, (_, members) in PLAN.items():
        journal.append(path, "catchup_verdict", verdict(desk, members, batch=batch))
    for desk, (construction, members) in PLAN.items():
        root = bench.paper / desk
        root.mkdir(parents=True)
        body = {"name": desk, "day": DAY, "binding": {"base": "g" * 64}}  # what the field reads
        (root / records.DESK_FILE).write_text(json.dumps(body))
        for lane in members:  # each member's frozen strategy file, as the deploy writes it
            source = manifest.strategy_path(root, lane)
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(candidates[lane].read_bytes())
        payload = {
            "desk": desk,
            "path": str(root),
            "construction": construction,
            "members": list(members),
            "weights": [1.0 / len(members)] * len(members),
            "bundle_digest": "d" * 64,
            "desk_json_sha256": launches.desk_json_sha256(root),
            "launch": DAY,
            "base": "g" * 64,
        }
        journal.append(path, launches.DESK_DEPLOYED, payload)
    journal.append(
        path,
        journal.USER_DECISION,
        {"quote": "go", "decision": {"action": "launch", "launch": DAY}},
    )

    refused = bench.run(REARM, "--install")
    assert refused.returncode == 7, refused.stdout + refused.stderr
    assert "no launch record" in bench.rearm_state["detail"]
    assert not Path(bench.env["FAKE_CRONTAB_FILE"]).exists()

    done = run(
        DEPLOY, "launch", "--journal", str(path), "--key-file", str(key_file), checkout=checkout
    )
    assert done.returncode == 0, done.stdout + done.stderr
    (record,) = [r for r in journal.read(path) if r.event_type == launches.LAUNCH]
    assert [item["desk"] for item in record.payload["desks"]] == sorted(PLAN)

    with proxy() as url:
        armed = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)
    assert armed.returncode == 0, armed.stdout + armed.stderr
    assert "REARM ARMED mode=install" in armed.stdout
    assert Path(bench.env["FAKE_CRONTAB_FILE"]).read_text() == bench.template
    with proxy() as url:
        checked = bench.run(REARM, TOP40V8_PROXY_URL=url)
    assert checked.returncode == 0 and "REARM ARMED mode=check" in checked.stdout
