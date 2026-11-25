"""Task 32: catch-up, its vetoes and its bridge ledgers.

The world: a fixture canonical directory frozen twice -- the sealed generation through 2026-05-11
and the catch-up generation through 2026-06-08, a pure append of it -- and a third generation that
rewrites one bar of the sealed history. A final round is ranked, frozen and its holdout run and
released on the sealed generation (``finals.InProcessOfficial``); the user's desks are journaled.
In process, the catch-up runs with the in-process stand-in and an in-process replay; each veto is
provoked by the one fault it names, and everything that is not one of ``VETO_CODES`` -- a poor
Sharpe above all -- is shown never to veto. The real path runs ``top40v8_catchup.py``: with the
official evaluator and the bwrap replay on the catch-up generation, and on the rewritten one.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.fixtures.top40v8 import finals
from tests.tournament.v8_fixtures import fixture_facts, fixture_frames, write_canonical

from crypto_trade.tournament.v8 import catchup, decide, freeze, journal, probes, sealed
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.catchup import CatchupRefused, MemberVerdict, run_catchup
from crypto_trade.tournament.v8.engine import EngineConfig, WeekBook
from crypto_trade.tournament.v8.freeze_record import verify_freeze_record
from crypto_trade.tournament.v8.official import secret_start
from crypto_trade.tournament.v8.snapshot import build_generation, build_is_mount
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, utc

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "top40v8_catchup.py"
IS_END = stage_bounds(Stage.IS)[1]
KEY = finals.KEY
WEEKS, START = 335, "2020-01-06"
SEALED_END = utc("2026-05-11")
LAUNCH = utc("2026-06-08")
TEAMS = {"team-01": finals.CHEAP, "team-02": finals.ANTI, "team-03": finals.NULL_BOOK}
SELECTION = {"desk-1": "team-02", "desk-2": "team-01", "desk-3": "team-03"}
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")
CHECKOUT: dict[str, Path] = {}


@pytest.fixture(scope="module", autouse=True)
def checkout(tmp_path_factory) -> Iterator[Path]:
    """The checkout every activation of this module is made in and checked against
    (R-ACTIVATION-BINDS-CONTEXT): a mirror of the sources, so the CLIs run that very checkout."""

    mirror = finals.make_mirror(tmp_path_factory.mktemp("checkout") / "repo")
    with finals.running_checkout(mirror, mirror=True) as root:
        CHECKOUT["root"] = root
        yield root


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("catchup-gens")
    facts = fixture_facts(weeks=WEEKS, start=START)
    frames = fixture_frames(weeks=WEEKS, start=START)
    canonical = write_canonical(tmp / "canonical", frames)
    sealed_id = build_generation(canonical, tmp / "gen", end=SEALED_END, start=facts.start)
    catchup_id = build_generation(canonical, tmp / "gen", end=facts.end, start=facts.start)
    mount_id = build_is_mount(tmp / "gen" / sealed_id, tmp / "mounts", cut=IS_END)
    bars = frames["bars_1h"]
    row = bars.index[(bars["open_time"] == utc("2025-01-07 13:00")) & (bars["symbol"] == "BTCUSDT")]
    bars.loc[row, ["close", "high"]] = bars.loc[row, ["close", "high"]] * 1.001  # a revised bar
    rewritten = write_canonical(tmp / "canonical-rewritten", frames)
    rewritten_id = build_generation(rewritten, tmp / "rewritten", end=facts.end, start=facts.start)
    return {
        "sealed": tmp / "gen" / sealed_id,
        "catchup": tmp / "gen" / catchup_id,
        "rewritten": tmp / "rewritten" / rewritten_id,
        "gen_id": sealed_id,
        "mount_id": mount_id,
        "mount": tmp / "mounts" / f"is-{mount_id}",
    }


@pytest.fixture(scope="module")
def released(tmp_path_factory, data) -> dict:
    """Three finalists ranked, frozen, run on the sealed holdout and released; the user's desks."""

    tmp = tmp_path_factory.mktemp("catchup-world")
    world = finals.ranked_round(
        tmp,
        TEAMS,
        mount_id=data["mount_id"],
        generation_id=data["gen_id"],
        store_root=data["mount"],
    )
    world["record"] = finals.freeze_round(world)
    world["holdout"] = tmp / "holdout"
    world["salt"] = freeze.load_salt(world["journal"], salt_dir=world["salts"])
    sealed.run_sealed_batch(
        world["record"],
        store_root=data["sealed"],
        out_root=world["holdout"],
        journal=world["journal"],
        key=KEY,
        salt=world["salt"],
        evaluator=finals.InProcessOfficial(),
    )
    world["release"] = sealed.release(
        world["record"], world["holdout"], world["journal"], key=KEY, salt=world["salt"]
    )
    journal.append(
        world["journal"],
        journal.USER_DECISION,
        {
            "quote": "Desk one is team-02, then team-01 and team-03.",
            "decision": {"desks": SELECTION},
        },
    )
    return finals.keep(world, tmp)


def fresh(released: dict, tmp: Path) -> dict:
    """The released world's journal back on its slot for this test (``finals.check_out``: an
    activation binds its journal's path, so a copy elsewhere would be another journal); its
    artifacts are shared, read-only."""

    return finals.check_out(released, out=tmp / "catchup")


def catch_up(world: dict, data: dict, **overrides):
    kwargs = {
        "store_root": data["catchup"],
        "launch_monday": LAUNCH,
        "out_root": world["out"],
        "journal": world["journal"],
        "freeze_record": world["record"],
        "key": KEY,
        "salt": world["salt"],
        "evaluator": finals.InProcessOfficial(),
        "stream_pass": finals.in_process_replay,
    }
    kwargs.update(overrides)
    selection = kwargs.pop("selection", SELECTION)
    return run_catchup(selection, **kwargs)


def verdicts(path: Path) -> list[dict]:
    return [dict(r.payload) for r in journal.read(path) if r.event_type == catchup.CATCHUP_VERDICT]


def codes_of(report: dict) -> dict[str, dict[str, list[str]]]:
    return {
        desk: {team: member["codes"] for team, member in entry["members"].items()}
        for desk, entry in report["desks"].items()
    }


@pytest.fixture(scope="module")
def clean(released, data, tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("clean")
    world = fresh(released, tmp)
    report = catch_up(world, data)
    return {**finals.keep(world, tmp), "report": report}


# --------------------------------------------------------------------------------------------------
# a clean catch-up


def test_the_catchup_runs_the_users_desks_and_journals_their_verdicts(clean, data) -> None:
    report = clean["report"]
    assert list(report["desks"]) == ["desk-1", "desk-2", "desk-3", catchup.ENSEMBLE]
    assert {d: e["verdict"] for d, e in report["desks"].items()} == dict.fromkeys(
        report["desks"], "ok"
    )
    assert list(report["desks"]["desk-1"]["members"]) == ["team-02"]
    assert list(report["desks"][catchup.ENSEMBLE]["members"]) == ["team-02", "team-01", "team-03"]
    found = verdicts(clean["journal"])
    assert [v["desk"] for v in found] == list(report["desks"])
    assert all(v["veto_codes"] == list(catchup.VETO_CODES) for v in found)
    assert report["secret_start"] == secret_start(clean["salt"])


def test_a_later_generation_is_opened_by_a_door_record_after_the_append_check(clean, data):
    door = Path(clean["report"]["door_record"])
    record = verify_freeze_record(door, KEY)
    frozen = verify_freeze_record(clean["record"], KEY)
    assert record.generation_id == data["catchup"].name != frozen.generation_id
    assert record.finalists == frozen.finalists and record.salt_sha256 == frozen.salt_sha256
    assert (record.a1_sha256, record.a2_sha256) == (frozen.a1_sha256, frozen.a2_sha256)
    assert all(
        v["door_record_sha256"] == hashlib.sha256(door.read_bytes()).hexdigest()
        for v in verdicts(clean["journal"])
    )
    assert catchup.append_invariance_problems(data["sealed"], data["catchup"], data["gen_id"]) == []


def test_the_frozen_streams_run_from_the_secret_start_and_continue_the_holdout(clean) -> None:
    body = json.loads(clean["release"].read_text())
    holdout = {item["team"]: item["holdout"]["stream_sha"] for item in body["finalists"]}
    start, _ = stage_bounds(Stage.CATCHUP, catchup_end=LAUNCH)
    first = stage_bounds(Stage.IS)[0] - pd.Timedelta(weeks=secret_start(clean["salt"]))
    for team, entry in clean["report"]["streams"].items():
        stream = BookStream.from_frame(pd.read_parquet(entry["path"]))
        assert stream.sha256() == entry["stream_sha"]
        assert stream.weeks[0].decision_time == first
        assert stream.weeks[-1].decision_time == LAUNCH - pd.Timedelta(weeks=1)
        prefix = BookStream(tuple(w for w in stream.weeks if w.decision_time < start))
        assert prefix.sha256() == holdout[team]


def test_the_bridge_rows_are_the_frozen_reference_and_never_official(clean, data) -> None:
    attempt = Path(clean["report"]["streams"]["team-01"]["path"]).parents[1]
    start, end = stage_bounds(Stage.CATCHUP, catchup_end=LAUNCH)
    store = CausalStore.open(data["catchup"])
    initial = EngineConfig.from_policy().initial_equity
    shares = catchup.member_shares(3, initial)
    assert math.fsum(shares) == initial and shares[0] == shares[1] == initial * (1 / 3)
    for desk, entry in clean["report"]["desks"].items():
        rows = catchup.bridge_rows(attempt / catchup.BRIDGE, desk)
        assert list(rows) == sorted(entry["members"])
        for team, member in entry["members"].items():
            hourly, daily = rows[team]
            stream = BookStream.from_frame(
                pd.read_parquet(clean["report"]["streams"][team]["path"])
            )
            weeks = [w for w in stream.weeks if start <= w.decision_time < end]
            expected = catchup.simulate_bridge(
                weeks, store, start=start, end=end, share=member["share"]
            )
            assert np.array_equal(hourly.to_numpy(), expected.hourly_equity.to_numpy())
            assert np.array_equal(daily.to_numpy(), expected.daily_returns.to_numpy())
            assert hourly.index.equals(expected.hourly_equity.index)
            frame = pd.read_parquet(member["bridge"]["hourly"]["path"])
            assert not frame["official"].any()


def test_the_member_shares_are_the_desks_rule() -> None:
    from crypto_trade.tournament.v8.desk import paper

    initial = EngineConfig.from_policy().initial_equity
    for count in (1, 3):
        members = tuple(f"team-{i:02d}" for i in range(1, count + 1))
        spec = paper.DeskSpec(
            "d", "sleeves" if count > 1 else "single", members, (1 / count,) * count, "0" * 64
        )
        given = {
            "root": Path("."),
            "spec": spec,
            "launch": LAUNCH,
            "secret_start": 3,
            "pass_start": LAUNCH,
            "bridge_start": LAUNCH,
            "base": "b",
            "vetoes": {},
            "journal": None,
            "record": {},
        }
        names = {field.name for field in dataclasses.fields(paper.Desk)}
        desk = paper.Desk(**{name: value for name, value in given.items() if name in names})
        assert [desk.config(m).initial_equity for m in members] == catchup.member_shares(
            count, initial
        )


# --------------------------------------------------------------------------------------------------
# vetoes: only the listed codes


def test_only_the_listed_codes_can_veto() -> None:
    assert catchup.VETO_CODES == (
        "NONFINITE",
        "DATA_INTEGRITY",
        "PARITY",
        "RECONCILIATION",
        "APPEND_INVARIANCE",
        "DELIVERY_RESIDUAL_POSITION",
    )
    for code in catchup.VETO_CODES:
        assert MemberVerdict("desk-1", "team-01", 1.0, (code,), ()).vetoed
    for code in ("POOR_SHARPE", "DRAWDOWN", "ruin", "SETTLEMENT_WITHOUT_NOTICE", "TWIN"):
        with pytest.raises(ValueError, match="cannot veto"):
            MemberVerdict("desk-1", "team-01", 1.0, (code,), ())
    assert not MemberVerdict("desk-1", "team-01", 1.0, (), ("sharpe 1x -9",)).vetoed


def test_a_poor_sharpe_desk_is_not_vetoed_a_nonfinite_one_is(clean, released, data, tmp_path):
    sharpes = {}
    attempt = Path(clean["report"]["streams"]["team-01"]["path"]).parents[1]
    for team in ("team-01", "team-02"):
        card = json.loads((attempt / "official" / team / "scorecard.json").read_text())
        sharpes[team] = card["summary_1x"]["sharpe"]
    poor = min(sharpes, key=sharpes.get)
    other = max(sharpes, key=sharpes.get)
    assert sharpes[poor] < 0.0  # the precondition: one desk loses over the catch-up
    world = fresh(released, tmp_path)
    report = catch_up(world, data, evaluator=finals.InProcessOfficial(nonfinite={other}))
    codes = codes_of(report)
    desk_of = {team: desk for desk, team in SELECTION.items()}
    assert codes[desk_of[poor]] == {poor: []}  # a poor Sharpe is never a veto
    assert report["desks"][desk_of[poor]]["verdict"] == "ok"
    assert codes[desk_of[other]] == {other: ["NONFINITE"]}
    assert report["desks"][desk_of[other]]["verdict"] == "vetoed"
    ensemble = report["desks"][catchup.ENSEMBLE]
    assert ensemble["verdict"] == "partial" and ensemble["members"][other]["codes"] == ["NONFINITE"]
    assert any("never a veto" in note for note in ensemble["members"][poor]["notes"])
    rows = catchup.bridge_rows(
        Path(report["door_record"]).parent / catchup.BRIDGE, catchup.ENSEMBLE
    )
    hourly, daily = rows[other]  # a vetoed sleeve becomes cash
    assert (hourly == ensemble["members"][other]["share"]).all() and (daily == 0.0).all()


def test_a_residual_position_vetoes_and_other_engine_incidents_do_not(released, data, tmp_path):
    world = fresh(released, tmp_path)
    events = {"team-03": "DELIVERY_RESIDUAL_POSITION", "team-01": "SETTLEMENT_WITHOUT_NOTICE"}
    report = catch_up(world, data, evaluator=finals.InProcessOfficial(events=events))
    codes = codes_of(report)
    assert codes["desk-3"] == {"team-03": ["DELIVERY_RESIDUAL_POSITION"]}
    assert codes["desk-2"] == {"team-01": []}
    assert codes[catchup.ENSEMBLE] == {
        "team-02": [],
        "team-01": [],
        "team-03": ["DELIVERY_RESIDUAL_POSITION"],
    }


def test_a_pass_that_is_not_continuous_or_does_not_reconcile_is_vetoed(released, data, tmp_path):
    start, _ = stage_bounds(Stage.CATCHUP, catchup_end=LAUNCH)

    def replay(candidate, store, decisions):
        stream = finals.in_process_replay(candidate, store, decisions)
        if finals.sha((Path(candidate) / "strategy.py").read_bytes()) != finals.sha(finals.CHEAP):
            return stream
        weeks = list(stream.weeks)
        index = next(i for i, w in enumerate(weeks) if w.decision_time >= start)
        weeks[index] = WeekBook(weeks[index].decision_time, "error", None, "replayed otherwise")
        return BookStream(tuple(weeks))

    class Revised(finals.InProcessOfficial):
        """The official daily returns of ANTI, one day off by a basis point."""

        def __call__(self, candidate_dir, **kwargs):
            result = super().__call__(candidate_dir, **kwargs)
            if finals.sha((Path(candidate_dir) / "strategy.py").read_bytes()) == finals.sha(
                finals.ANTI
            ):
                out = Path(kwargs["out_dir"])
                frame = pd.read_csv(out / "daily_1x.csv")
                frame.loc[2, "return"] += 1e-4
                frame.to_csv(out / "daily_1x.csv", index=False)
                card = json.loads((out / "scorecard.json").read_text())
                card["artifacts"]["daily_1x.csv"]["sha256"] = finals.sha(
                    (out / "daily_1x.csv").read_bytes()
                )
                (out / "scorecard.json").write_text(json.dumps(card))
            return result

    world = fresh(released, tmp_path)
    report = catch_up(world, data, evaluator=Revised(), stream_pass=replay)
    codes = codes_of(report)
    # replayed otherwise, its bridge (the replayed books) no longer reconciles either
    assert codes["desk-2"] == {"team-01": ["PARITY", "RECONCILIATION"]}
    assert codes["desk-1"] == {"team-02": ["RECONCILIATION"]}
    assert codes["desk-3"] == {"team-03": []}


def test_each_parity_condition_vetoes_on_its_own(released, data, tmp_path) -> None:
    """team-01's official pass and replay both depart from the sealed holdout pass before the
    catch-up start (the pass is not continuous); team-02's published books are not its pass;
    team-03's official run reports another stream than the one it ran. Each is PARITY alone."""

    start, _ = stage_bounds(Stage.CATCHUP, catchup_end=LAUNCH)
    owners = {finals.sha(source): team for team, source in TEAMS.items()}

    def owner(candidate: Path) -> str:
        return owners[finals.sha((Path(candidate) / "strategy.py").read_bytes())]

    def departed(stream: BookStream) -> BookStream:
        weeks = list(stream.weeks)
        index = max(
            i for i, w in enumerate(weeks) if w.decision_time < start and w.status == "valid"
        )
        weeks[index] = WeekBook(weeks[index].decision_time, "error", None, "departed")
        return BookStream(tuple(weeks))

    class Defective(finals.InProcessOfficial):
        def __call__(self, candidate_dir, **kwargs):
            team = owner(candidate_dir)
            if team == "team-01":
                original = finals.run_in_process
                finals.run_in_process = lambda *a, **k: departed(original(*a, **k))
                try:
                    return super().__call__(candidate_dir, **kwargs)
                finally:
                    finals.run_in_process = original
            result = super().__call__(candidate_dir, **kwargs)
            if team == "team-03":
                return dataclasses.replace(result, stream_sha="0" * 64)
            out = Path(kwargs["out_dir"])
            books = BookStream.from_frame(pd.read_parquet(out / "books.parquet"))
            weeks = list(books.weeks)
            index = next(i for i, w in enumerate(weeks) if w.status == "valid")
            weeks[index] = WeekBook(
                weeks[index].decision_time, "error", None, "published otherwise"
            )
            BookStream(tuple(weeks)).to_frame().to_parquet(out / "books.parquet", index=False)
            card = json.loads((out / "scorecard.json").read_text())
            card["artifacts"]["books.parquet"]["sha256"] = finals.sha(
                (out / "books.parquet").read_bytes()
            )
            (out / "scorecard.json").write_text(json.dumps(card))
            return result

    def replay(candidate, store, decisions):
        stream = finals.in_process_replay(candidate, store, decisions)
        return departed(stream) if owner(candidate) == "team-01" else stream

    world = fresh(released, tmp_path)
    report = catch_up(world, data, evaluator=Defective(), stream_pass=replay)
    members = report["desks"][catchup.ENSEMBLE]["members"]
    assert {team: m["codes"] for team, m in members.items()} == dict.fromkeys(TEAMS, ["PARITY"])
    expected = {
        "team-01": "not the sealed holdout pass",
        "team-02": "not the official books",
        "team-03": "not the official catch-up stream",
    }
    for team, phrase in expected.items():
        assert any(phrase in note for note in members[team]["notes"]), (
            team,
            members[team]["notes"],
        )


def test_a_rewritten_history_vetoes_every_sleeve_before_anything_runs(released, data, tmp_path):
    world = fresh(released, tmp_path)
    fake = finals.InProcessOfficial()
    report = catch_up(
        world, data, store_root=data["rewritten"], sealed_root=data["sealed"], evaluator=fake
    )
    assert fake.calls == []
    assert all(
        member["codes"] == ["APPEND_INVARIANCE"]
        for entry in report["desks"].values()
        for member in entry["members"].values()
    )
    assert report["door_record"] is None
    assert [v["verdict"] for v in verdicts(world["journal"])] == ["vetoed"] * 4
    problems = catchup.append_invariance_problems(data["sealed"], data["rewritten"], data["gen_id"])
    assert problems and "bars/close.npy" in problems[0]


def test_a_store_that_does_not_verify_is_a_data_integrity_veto(released, data, tmp_path):
    copy = tmp_path / "gen" / data["catchup"].name
    shutil.copytree(data["catchup"], copy)
    target = copy / "bars" / "close.npy"
    target.chmod(0o644)
    target.write_bytes(target.read_bytes()[:-8] + b"\0" * 8)
    world = fresh(released, tmp_path)
    fake = finals.InProcessOfficial()
    report = catch_up(world, data, store_root=copy, evaluator=fake)
    assert fake.calls == []
    found = [codes for entry in codes_of(report).values() for codes in entry.values()]
    assert len(found) == 6 and all(codes == ["DATA_INTEGRITY"] for codes in found)
    assert report["door_record"] is None


def test_the_sealed_generation_itself_opens_with_the_freeze_record(released, data, tmp_path):
    world = fresh(released, tmp_path)
    report = catch_up(world, data, store_root=data["sealed"], launch_monday=SEALED_END)
    assert Path(report["door_record"]) == released["record"]
    assert all(entry["verdict"] == "ok" for entry in report["desks"].values())


# --------------------------------------------------------------------------------------------------
# refusals and faults


def cut_before(path: Path, tmp: Path, case: str) -> Path:
    """The journal up to (not including) its release, or the user's choice of desks -- written
    back on its own path (its slot: a copy elsewhere would be another journal)."""

    records = journal.read(path)

    def wanted(record: journal.Record) -> bool:
        if case == "no_release":
            return record.event_type == sealed.RELEASE_PUBLISHED
        return record.event_type == journal.USER_DECISION and "desks" in record.payload["decision"]

    cut = next(index for index, record in enumerate(records) if wanted(record))
    lines = [json.dumps(r.as_dict(), sort_keys=True, separators=(",", ":")) for r in records[:cut]]
    path.write_text("".join(line + "\n" for line in lines))
    journal.verify(path)
    return path


@pytest.mark.parametrize(
    "case, match",
    [
        ("not_the_users", "not the user's latest decision"),
        ("two_desks_one_team", "chosen for two desks"),
        ("a_stranger", "not finalists"),
        ("not_a_monday", "launch Monday is refused"),
        ("before_catchup", "launch Monday is refused"),
        ("short_store", "does not hold the warm-up through the launch Monday"),
        ("no_release", "not released"),
        ("no_decision", "has not chosen the desks"),
        ("another_salt", "salt"),
    ],
)
def test_the_catchup_refuses_before_anything_runs(released, data, tmp_path, case, match):
    world = fresh(released, tmp_path)
    overrides: dict = {}
    if case == "not_the_users":
        overrides["selection"] = {"desk-1": "team-01", "desk-2": "team-02", "desk-3": "team-03"}
    elif case == "two_desks_one_team":
        overrides["selection"] = {"desk-1": "team-01", "desk-2": "team-01", "desk-3": "team-03"}
        journal.append(
            world["journal"],
            journal.USER_DECISION,
            {"quote": "x", "decision": {"desks": overrides["selection"]}},
        )
    elif case == "a_stranger":
        overrides["selection"] = {"desk-1": "team-01", "desk-2": "team-02", "desk-3": "team-09"}
        journal.append(
            world["journal"],
            journal.USER_DECISION,
            {"quote": "y", "decision": {"desks": overrides["selection"]}},
        )
    elif case == "not_a_monday":
        overrides["launch_monday"] = utc("2026-06-09")
    elif case == "before_catchup":
        overrides["launch_monday"] = utc("2026-04-27")
    elif case == "short_store":
        overrides["store_root"] = data["sealed"]
    elif case in ("no_release", "no_decision"):
        world["journal"] = cut_before(world["journal"], tmp_path, case)
    elif case == "another_salt":
        overrides["salt"] = b"s" * 32
    fake = finals.InProcessOfficial()
    before = world["journal"].read_bytes()
    with pytest.raises(CatchupRefused, match=match):
        catch_up(world, data, evaluator=fake, **overrides)
    assert fake.calls == [] and world["journal"].read_bytes() == before


def test_the_catchup_runs_under_the_evaluator_the_field_was_frozen_under(
    released, data, tmp_path, monkeypatch
) -> None:
    from crypto_trade.tournament.v8 import evaluate

    world = fresh(released, tmp_path)
    real = evaluate.environment
    monkeypatch.setattr(evaluate, "environment", lambda *a: {**real(*a), "code_sha256": "e" * 64})
    fake = finals.InProcessOfficial()
    before = world["journal"].read_bytes()
    # A1 binds the evaluator: R-ACTIVE-CHECK refuses first
    with pytest.raises(CatchupRefused, match="evaluator fingerprint moved since A1"):
        catch_up(world, data, evaluator=fake)
    # the catch-up's own check against the freeze's evaluator stands behind it
    monkeypatch.setattr(sealed.activation, "check_active", lambda *a, **k: {})
    with pytest.raises(CatchupRefused, match="mixed evaluators"):
        catch_up(world, data, evaluator=fake)
    assert fake.calls == [] and world["journal"].read_bytes() == before


def test_the_catchup_refuses_when_a2_no_longer_holds(released, data, tmp_path) -> None:
    world = fresh(released, tmp_path)
    bound = released["activation"]["a2_file"]
    original = bound.read_text()
    bound.write_text(original + "# the finals code moved after A2\n")
    fake = finals.InProcessOfficial()
    try:
        with pytest.raises(
            CatchupRefused, match="changed since A2: src/crypto_trade/tournament/v8/sealed.py"
        ):
            catch_up(world, data, evaluator=fake)
    finally:
        bound.write_text(original)
    assert fake.calls == [] and not verdicts(world["journal"])[len(verdicts(released["journal"])) :]


@pytest.mark.parametrize(
    "case, match",
    [
        ("wrong_sealed_root", "is not at .* or does not verify"),
        ("not_a_generation", "is a mount, not a generation"),
        ("another_policy", "built under another policy"),
        ("later_start", "does not extend the sealed one"),
    ],
)
def test_the_wrong_store_is_a_refusal_never_a_veto(
    released, data, tmp_path, monkeypatch, case, match
) -> None:
    from crypto_trade.tournament.v8 import snapshot as snapshot_module

    world = fresh(released, tmp_path)
    overrides: dict = {}
    facts = fixture_facts(weeks=WEEKS, start=START)
    if case == "wrong_sealed_root":
        overrides = {"sealed_root": tmp_path / "nowhere"}
    elif case == "not_a_generation":
        mounts = tmp_path / "mounts"
        overrides = {
            "store_root": mounts / f"is-{build_is_mount(data['catchup'], mounts, cut=IS_END)}"
        }
    elif case == "another_policy":
        canonical = write_canonical(
            tmp_path / "canonical", fixture_frames(weeks=WEEKS, start=START)
        )
        monkeypatch.setattr(snapshot_module, "policy_sha256", lambda *a: "1" * 64)
        built = build_generation(canonical, tmp_path / "gen", end=facts.end, start=facts.start)
        monkeypatch.undo()
        overrides = {"store_root": tmp_path / "gen" / built}
    else:
        canonical = write_canonical(
            tmp_path / "canonical", fixture_frames(weeks=WEEKS, start=START)
        )
        later = facts.start + pd.Timedelta(weeks=1)
        built = build_generation(canonical, tmp_path / "gen", end=facts.end, start=later)
        overrides = {"store_root": tmp_path / "gen" / built, "sealed_root": data["sealed"]}
    fake = finals.InProcessOfficial()
    before = world["journal"].read_bytes()
    with pytest.raises(CatchupRefused, match=match):
        catch_up(world, data, evaluator=fake, **overrides)
    assert fake.calls == [] and world["journal"].read_bytes() == before


def test_an_official_run_of_another_store_is_a_data_integrity_veto(released, data, tmp_path):
    class Elsewhere(finals.InProcessOfficial):
        def __call__(self, candidate_dir, **kwargs):
            result = super().__call__(candidate_dir, **kwargs)
            card_path = Path(result.artifacts["scorecard.json"])
            card = json.loads(card_path.read_text())
            if card["team"] == "team-01":
                card["store"]["id"] = "0" * 64
                card_path.write_text(json.dumps(card))
            return result

    world = fresh(released, tmp_path)
    report = catch_up(world, data, evaluator=Elsewhere())
    codes = codes_of(report)
    assert codes["desk-2"] == {"team-01": ["DATA_INTEGRITY"]}
    assert codes["desk-1"] == {"team-02": []} and codes["desk-3"] == {"team-03": []}


def test_a_reader_never_mixes_two_attempts_verdicts(clean, tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    shutil.copyfile(clean["journal"], path)
    complete = catchup.complete_verdicts(journal.read(path))
    assert sorted(complete) == sorted(clean["report"]["desks"])
    first = {v["attempt_dir"] for v in complete.values()}
    assert len(first) == 1
    # a later attempt killed after two of its four verdicts
    for desk in ("desk-1", "desk-2"):
        journal.append(
            path,
            catchup.CATCHUP_VERDICT,
            {
                **complete[desk],
                "attempt": 2,
                "attempt_dir": "elsewhere/attempt-02",
                "verdict": "vetoed",
            },
        )
    still = catchup.complete_verdicts(journal.read(path))
    assert {v["attempt_dir"] for v in still.values()} == first
    assert all(v["verdict"] == "ok" for v in still.values())
    assert catchup.complete_verdicts(journal.read(path), batch="0" * 64) == {}


def test_an_organizer_fault_journals_no_verdict(released, data, tmp_path) -> None:
    world = fresh(released, tmp_path)
    with pytest.raises(catchup.CatchupFaulted, match="team-03"):
        catch_up(world, data, evaluator=finals.InProcessOfficial(faults={"team-03"}))
    assert not verdicts(world["journal"])
    incidents = [
        r.payload
        for r in journal.read(world["journal"])
        if r.event_type == journal.INCIDENT and r.payload.get("stage") == "catchup"
    ]
    assert [i["team"] for i in incidents] == ["team-03"]


def test_one_finals_writer_at_a_time(released, data, tmp_path) -> None:
    from crypto_trade.tournament.v8 import activation

    world = fresh(released, tmp_path)
    fake = finals.InProcessOfficial()
    with activation.finals_lock(world["journal"]):
        with pytest.raises(CatchupRefused, match="another finals step"):
            catch_up(world, data, evaluator=fake)
    assert fake.calls == [] and not verdicts(world["journal"])


def test_substitutes_are_refused_on_the_tournament_journal(released, data, tmp_path, monkeypatch):
    world = fresh(released, tmp_path)
    monkeypatch.setattr(probes, "JOURNAL", world["journal"])
    with pytest.raises(CatchupRefused, match="never the tournament journal"):
        catch_up(world, data)


# --------------------------------------------------------------------------------------------------
# the catch-up generation: pre-launch funding (R-SNAPSHOT-PRELAUNCH-FUNDING)


def test_a_catchup_generation_with_prelaunch_funding_builds_and_only_appends(tmp_path) -> None:
    """A contract listing after the sealed generation's end, with Binance's pre-launch funding
    placeholders before it: the catch-up generation builds (no stray refusal) and stays an append
    of the sealed one."""

    small = {"n_symbols": 10, "weeks": 8}
    facts = fixture_facts(**small)
    frames = fixture_frames(**small)
    late = max(facts.listings, key=facts.listings.get)
    first = facts.listings[late]
    stamps = pd.DatetimeIndex([first - k * pd.Timedelta(hours=8) for k in range(9, 0, -1)]).as_unit(
        "us"
    )
    placeholders = pd.DataFrame(
        {
            "funding_time": stamps,
            "hour": stamps.floor("h"),
            "symbol": pd.array([late] * len(stamps), dtype="str"),
            "rate": np.full(len(stamps), 1e-4),
            "mark_price": np.full(len(stamps), np.nan),
            "interval_hours": np.full(len(stamps), 8.0),
            "source": pd.array(["archive"] * len(stamps), dtype="str"),
        }
    )
    funding = pd.concat([frames["funding"], placeholders], ignore_index=True)
    frames["funding"] = funding.sort_values(["symbol", "funding_time"]).reset_index(drop=True)
    canonical = write_canonical(tmp_path / "canonical", frames)
    end = facts.start + pd.Timedelta(weeks=4)
    assert stamps[0] < end < first  # the sealed end falls between the placeholders and the bar
    old = build_generation(canonical, tmp_path / "gen", end=end, start=facts.start)
    new = build_generation(canonical, tmp_path / "gen", end=facts.end, start=facts.start)
    assert (
        catchup.append_invariance_problems(tmp_path / "gen" / old, tmp_path / "gen" / new, old)
        == []
    )


# --------------------------------------------------------------------------------------------------
# the real path


def run_cli(*args: str, root: Path | None = None, env: dict | None = None):
    root = CHECKOUT["root"] if root is None else root
    environment = {
        **os.environ,
        **finals.THREADS,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(root / "src"),
        **(env or {}),
    }
    return subprocess.run(
        [sys.executable, str(root / "scripts" / "top40v8_catchup.py"), *args],
        capture_output=True,
        text=True,
        env=environment,
        cwd=root,
        check=False,
        timeout=1800,
    )


def cli_args(world: dict, store_root: Path, *extra: str) -> list[str]:
    selection = ",".join(f"{desk}={team}" for desk, team in SELECTION.items())
    return [
        "--store-root", str(store_root),
        "--launch", "2026-06-08",
        "--selection", selection,
        "--freeze-record", str(world["record"]),
        "--journal", str(world["journal"]),
        "--out-root", str(world["out"]),
        "--key-file", str(world["key"]),
        "--salt-dir", str(world["salts"]),
        *extra,
    ]  # fmt: skip


@needs_bwrap
def test_the_cli_catches_up_with_the_official_evaluator_and_vetoes_nothing(released, data):
    # The released world's own journal: its freeze salt is stored under it.
    world = finals.check_out(released, out=released["holdout"].parent / "catchup-real")
    done = run_cli(*cli_args(world, data["catchup"]))
    assert done.returncode == 0, done.stdout + done.stderr
    found = [v for v in verdicts(world["journal"]) if v["attempt"] == 1 and v["store_id"]]
    assert [v["verdict"] for v in found[-4:]] == ["ok"] * 4
    assert "desk-1 (single): ok" in done.stdout


def test_the_cli_journals_store_vetoes_for_review_and_refuses_a_wrong_selection(
    released, data, tmp_path
):
    world = fresh(released, tmp_path)  # on its slot: its freeze salt is stored under it
    done = run_cli(*cli_args(world, data["rewritten"], "--sealed-root", str(data["sealed"])))
    assert done.returncode == 4, done.stderr
    assert "APPEND_INVARIANCE" in done.stdout
    found = verdicts(world["journal"])[-4:]  # this attempt's: the newest per desk stands
    assert [v["verdict"] for v in found] == ["vetoed"] * 4
    assert all(m["codes"] == ["APPEND_INVARIANCE"] for v in found for m in v["members"])
    args = cli_args(world, data["catchup"])
    args[args.index("--selection") + 1] = "desk-1=team-01,desk-2=team-02,desk-3=team-03"
    before = world["journal"].read_bytes()
    done = run_cli(*args)
    assert done.returncode == 3 and "not the user's latest decision" in done.stderr
    assert world["journal"].read_bytes() == before
    assert run_cli("--store-root", str(data["catchup"])).returncode == 2


def test_the_cli_refuses_a_test_salt_store_on_the_tournament_journal(released, data, tmp_path):
    """On a mirror's tournament journal (its fixed key in place): a salt store given on the
    command line is refused before anything is read -- a usage error, not a state."""

    mirror = finals.make_mirror(tmp_path / "mirror")
    tournament = mirror / "tournament" / "top40-v8" / "private" / "journal.jsonl"
    tournament.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(released["journal"], tournament)
    finals.write_key(tournament.with_name("signing.key"))  # the fixed key: no --key-file there
    world = {**released, "journal": tournament, "out": tmp_path / "out"}
    before = tournament.read_bytes()
    args = cli_args(world, data["catchup"])
    del args[args.index("--key-file") : args.index("--key-file") + 2]
    done = run_cli(*args, root=mirror)
    assert done.returncode == 3 and "fixed private store" in done.stderr
    assert tournament.read_bytes() == before


def test_the_cli_journals_a_data_integrity_veto_for_a_store_that_does_not_verify(
    released, data, tmp_path
):
    world = fresh(released, tmp_path)  # on its slot: its freeze salt is stored under it
    copy = tmp_path / "gen" / data["catchup"].name
    shutil.copytree(data["catchup"], copy)
    close = copy / "bars" / "close.npy"
    close.chmod(0o644)
    close.write_bytes(close.read_bytes()[:-8] + b"\0" * 8)
    done = run_cli(*cli_args(world, copy))
    assert done.returncode == 4, done.stderr
    assert "DATA_INTEGRITY" in done.stdout
    found = verdicts(world["journal"])[-4:]
    assert all(m["codes"] == ["DATA_INTEGRITY"] for v in found for m in v["members"])


# --------------------------------------------------------------------------------------------------
# the hand-off: Task 34's deploy takes the bridge and the frozen streams as the catch-up wrote them


def test_the_desks_deploy_from_the_catchup_bridge_and_streams(clean, data, tmp_path) -> None:
    from crypto_trade.tournament.v8.desk import engine, forward_store

    forward = tmp_path / "forward"
    forward_store.seed(data["catchup"], forward, now=LAUNCH)
    attempt = Path(clean["report"]["streams"]["team-01"]["path"]).parents[1]
    streams = {
        team: BookStream.from_frame(pd.read_parquet(entry["path"]))
        for team, entry in clean["report"]["streams"].items()
    }
    common = {
        "secret_start": clean["report"]["secret_start"],
        "launch": LAUNCH,
        "store_root": forward,
        "now": LAUNCH,
        "salt": clean["salt"],
        "journal_path": clean["journal"],  # Task 34 fix round 2: the deploy reads the verdicts
        "stream_files": {
            team: Path(entry["path"]) for team, entry in clean["report"]["streams"].items()
        },
    }
    # a bridge that is not the frozen reference is refused, and nothing deployed
    team = SELECTION["desk-1"]
    hourly, daily = catchup.bridge_rows(attempt / catchup.BRIDGE, "desk-1")[team]
    with pytest.raises(Exception, match="frozen reference"):
        engine.deploy(
            tmp_path / "refused",
            name="desk-1",
            construction="single",
            members={team: clean["candidates"][team] / "strategy.py"},
            streams={team: streams[team]},
            bridge={team: (hourly + 1.0, daily)},
            **common,
        )
    assert not (tmp_path / "refused").exists() or not any((tmp_path / "refused").iterdir())
    for desk, entry in clean["report"]["desks"].items():
        members = list(entry["members"])
        spec = engine.deploy(
            tmp_path / "desks" / desk,
            name=desk,
            construction=entry["construction"],
            members={team: clean["candidates"][team] / "strategy.py" for team in members},
            streams={team: streams[team] for team in members},
            secret_start=clean["report"]["secret_start"],
            launch=LAUNCH,
            store_root=forward,
            now=LAUNCH,
            bridge=catchup.bridge_rows(attempt / catchup.BRIDGE, desk),
            stream_shas={team: clean["report"]["streams"][team]["stream_sha"] for team in members},
            salt=clean["salt"],
            journal_path=clean["journal"],
            # the files the catch-up wrote, checked against the sha256 its verdict journaled
            stream_files={team: Path(clean["report"]["streams"][team]["path"]) for team in members},
        )
        # deploy refuses (HistoricalParityError) bridge rows that are not its frozen reference
        assert list(spec.members) == members


@pytest.mark.parametrize(
    ("stop", "words"),
    [
        ({"action": "hold"}, "hold (#"),
        ({"action": "cancel", "scope": "tournament"}, "cancelled the tournament"),
        ({"action": "extend_rounds", "round_id": "r2", "rounds": 1}, "'extend_rounds'"),
    ],
    ids=["hold", "cancel-tournament", "a-withdrawing-word"],
)
def test_the_cli_refuses_the_catch_up_on_the_users_stop(released, data, tmp_path, stop, words):
    """Task 38 (R-POINT-OF-NO-RETURN-ENFORCED, beside the batch, the release and the launch): after
    the user's desks, a hold, a cancel or a word that withdraws them stops the catch-up CLI --
    exit 3, the journal unchanged, nothing run; a hold lifted by a resume lets it run."""

    world = fresh(released, tmp_path)
    decide.record_decision(world["journal"], quote="The user's words.", decision=stop)
    before = world["journal"].read_bytes()
    done = run_cli(*cli_args(world, data["catchup"]))
    assert done.returncode == 3, done.stdout + done.stderr
    assert "the user's word stops the catch-up" in done.stderr and words in done.stderr
    assert world["journal"].read_bytes() == before
    if stop["action"] == "hold":
        decide.record_decision(world["journal"], quote="Resume.", decision={"action": "resume"})
        report = catch_up(world, data)
        assert report["desks"]
