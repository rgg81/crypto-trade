"""Catch-up: the chosen desks from the catch-up start to the launch Monday, and their bridge
ledgers (spec §10; plan Task 32). Organizer-only: never in a team's kit (``kit_build.EXCLUDED``).

After the release the user picks ``POLICY.scoring.desks`` finalists, journaled verbatim
(``top40v8_decide.py record --quote``) with the decision ``{"desks": {"desk-1": <team>, ...}}``;
the ensemble (``ENSEMBLE``) holds the same teams as equal sleeves. :func:`run_catchup` runs them
from ``POLICY.windows.catchup_start`` to the launch Monday and refuses -- before anything runs,
with every precondition read under the finals lock -- unless A1 and A2 still hold
(``activation.check_active``, R-ACTIVE-CHECK) and the evaluator is the one the field was frozen
under, without a verified freeze record that ``field_frozen`` journaled, without the batch's
release, with a selection that is not the user's latest decision after it, or while the user's
word stops it (``user_word.finals_problem``: a hold in force, a cancel, a later word that withdrew
the desks; R-POINT-OF-NO-RETURN-ENFORCED). A wrong store --
not a generation, of another policy, not reaching the launch, a sealed generation that cannot be
found (``--sealed-root``), a catch-up generation that does not continue it -- is the operator's
error: a refusal, never a veto.

**Vetoes are integrity only** (``VETO_CODES``): a sleeve is vetoed -- becomes cash -- only for one
of them, and a :class:`MemberVerdict` refuses any other code. Short-run performance is never a
veto: a poor Sharpe, a drawdown, ruin, a failed twin or integrity check, invalid weeks -- all are
``notes``, shown and never acted on.

- ``DATA_INTEGRITY``: the catch-up generation does not verify byte for byte, or the official run
  read another store than the one verified. Every sleeve.
- ``APPEND_INVARIANCE``: a catch-up generation other than the sealed one rewrites what the sealed
  one held. The two are compared through their IS-style mounts cut at the sealed generation's end
  (``snapshot.build_is_mount``: what any decision before that instant could see), file by file.
  Every sleeve.
- ``PARITY``: the catch-up pass is not one continuous pass from the secret start: replayed, its
  stream is not the official catch-up stream (``stream_sha``), its weeks before the catch-up start
  are not the sealed holdout pass (the release's ``stream_sha``), or its catch-up weeks are not
  the official books.
- ``RECONCILIATION``: the bridge -- the frozen catch-up books re-simulated on the store, at 1x,
  flat at the stage's equity, as the desk's frozen reference simulates them (Task 34,
  ``paper.bridge_reference``) -- does not reproduce the official run's daily returns to
  ``POLICY.paper.parity_tolerance``, or its hourly equity is not its daily returns compounded.
- ``NONFINITE``: a non-finite number in the official daily returns or the bridge.
- ``DELIVERY_RESIDUAL_POSITION``: the engine recorded a residual position at a settlement.

An organizer fault (``official.OrganizerFault``; a worker that never started in the replay) is
never a veto: it is journaled as an ``incident`` and the catch-up refuses to journal any verdict
(:class:`CatchupFaulted`) until it is repaired and run again.

**One pass from the secret start** (R-OFFICIAL-SECRET-START, the Task 34 carry): the official
catch-up evaluation and the replay both start ``S`` Mondays before the IS start, ``S`` from the
freeze salt. The replayed stream -- every Monday from ``S`` to the week before launch -- is written
as the desks' frozen stream (``streams/<team>.books.parquet``, Task 34's ``deploy(streams=...)``).

**The catch-up generation.** The official gate opens a sealed stage only on the generation a
signed freeze record binds. The catch-up generation reaches the launch Monday, so it is a later
generation than the sealed one: once it passes the append-invariance check, the catch-up writes
a **door record** -- the field freeze record re-signed for that generation, every other field
unchanged and the journal head current -- once per attempt, beside its runs. It opens only that
generation's catch-up runs: the sealed batch opens only the record ``field_frozen`` journaled,
and the holdout is released by then. On the sealed generation itself the freeze record is used.

**The bridge ledger.** Each desk's member rows -- the hourly equity and the daily returns over
``[catchup_start, launch)`` at the member's share of the stage's equity (Task 34's rule: ``1/n``
each, the last member taking what the others leave) -- go through a :class:`BridgeSink`, flagged
non-official. The default, :class:`FileBridge`, writes them under ``bridge/<desk>/`` beside the
run; :func:`bridge_rows` reads them back as Task 34's ``deploy(bridge=...)`` takes them. A vetoed
sleeve's rows are cash: its share, flat, every day zero. Each desk's verdict is journaled as
``catchup_verdict``, naming its attempt (``attempt_dir``) and every desk of it (``desks``);
:func:`complete_verdicts` reads the latest attempt whose verdicts are all journaled, so a crash
between two desks' verdicts never mixes two attempts.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8 import (
    activation,
    evaluate,
    journal,
    sealed,
    snapshot,
    store,
    user_word,
)
from crypto_trade.tournament.v8.books import BookStream
from crypto_trade.tournament.v8.broker import LauncherError
from crypto_trade.tournament.v8.context import LeakError
from crypto_trade.tournament.v8.desk.manifest import SINGLE, SLEEVES
from crypto_trade.tournament.v8.engine import EngineConfig, SimResult, WeekBook, simulate
from crypto_trade.tournament.v8.freeze import FIELD_FROZEN
from crypto_trade.tournament.v8.freeze_record import write_freeze_record
from crypto_trade.tournament.v8.integrity import stage_source, strategy_pass
from crypto_trade.tournament.v8.official import (
    LANDLOCK_MIN_ABI,
    SCORECARD,
    OfficialResult,
    OrganizerFault,
    official_evaluate,
    official_worker,
    pass_start,
    secret_start,
)
from crypto_trade.tournament.v8.policy import POLICY, Policy
from crypto_trade.tournament.v8.simulation import load_market, strict_json
from crypto_trade.tournament.v8.windows import Stage, mondays, stage_bounds, utc

VETO_CODES = (
    "NONFINITE",
    "DATA_INTEGRITY",
    "PARITY",
    "RECONCILIATION",
    "APPEND_INVARIANCE",
    "DELIVERY_RESIDUAL_POSITION",
)
STAGE = Stage.CATCHUP
INTEGRITY_MODE = "quick"
DESKS = tuple(f"desk-{index}" for index in range(1, POLICY.scoring.desks + 1))
ENSEMBLE = "ensemble-sleeves"
CATCHUP_VERDICT = "catchup_verdict"
DOOR = "catchup-record.json"
STREAMS = "streams"
BRIDGE = "bridge"
STREAM_SUFFIX = ".books.parquet"
LOCK = ".catchup.lock"
ATTEMPT = re.compile(r"attempt-([0-9]{2,})")
RESIDUAL = "DELIVERY_RESIDUAL_POSITION"
SOURCE = "catch-up"
_DAY = pd.Timedelta(days=1)
_HOUR = pd.Timedelta(hours=1)

journal_module = journal  # the module, under a name ``run_catchup``'s ``journal=`` cannot shadow


class CatchupError(RuntimeError):
    """The catch-up cannot proceed as asked."""


class CatchupRefused(CatchupError):  # noqa: N818 - named for what it reports
    """A precondition does not hold: no verified freeze record, no release, a selection the user
    did not make, a launch that is not a Monday after the catch-up start, a store that does not
    reach it. Nothing was run or journaled."""


class CatchupFaulted(CatchupError):  # noqa: N818 - named for what it reports
    """An organizer fault in a chosen team's catch-up: journaled as an ``incident``; no verdict
    is journaled until it is repaired and the catch-up runs again."""

    def __init__(self, faults: Mapping[str, str]) -> None:
        self.faults = dict(faults)
        super().__init__(
            f"organizer faults in the catch-up of {', '.join(sorted(self.faults))}: journaled as "
            "incidents, no verdict journaled; repair and run the catch-up again"
        )


class _FaultError(Exception):
    """An organizer fault inside one team's catch-up."""


@dataclasses.dataclass(frozen=True)
class MemberVerdict:
    """One sleeve's verdict: ``codes`` (each one of ``VETO_CODES``; any code vetoes) and
    ``notes`` (everything else: shown, never acted on). ``share`` is its equity."""

    desk: str
    team: str
    share: float
    codes: tuple[str, ...]
    notes: tuple[str, ...]

    def __post_init__(self) -> None:
        strangers = sorted(set(self.codes) - set(VETO_CODES))
        if strangers:
            raise ValueError(f"{strangers} cannot veto: only {VETO_CODES} do")

    @property
    def vetoed(self) -> bool:
        return bool(self.codes)

    def as_dict(self) -> dict[str, object]:
        return {
            "team": self.team,
            "share": self.share,
            "verdict": "vetoed" if self.vetoed else "ok",
            "codes": list(self.codes),
            "notes": list(self.notes),
        }


class BridgeSink(Protocol):
    """Where a member's bridge rows go (Task 34's ``engine.load_bridge`` takes the same rows):
    ``hourly`` the equity at every hour end, ``daily`` the daily returns, both over the catch-up
    window, flagged non-official. Returns what it wrote, for the journal."""

    def __call__(
        self,
        desk: str,
        member: str,
        hourly: pd.Series,
        daily: pd.Series,
        *,
        source: str,
        vetoed: Sequence[str],
    ) -> Mapping[str, object]: ...


class FileBridge:
    """The default sink: ``<root>/<desk>/<member>.hourly.parquet`` and ``.daily.parquet`` (each
    with an ``official`` column, always false) and ``<root>/<desk>/<member>.json`` with their
    sha256. Written once per attempt."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def __call__(
        self,
        desk: str,
        member: str,
        hourly: pd.Series,
        daily: pd.Series,
        *,
        source: str,
        vetoed: Sequence[str],
    ) -> Mapping[str, object]:
        directory = self.root / desk
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        frames = {
            "hourly": pd.DataFrame(
                {"time": hourly.index, "equity": hourly.to_numpy(float), "official": False}
            ),
            "daily": pd.DataFrame(
                {"day": daily.index, "return": daily.to_numpy(float), "official": False}
            ),
        }
        written: dict[str, object] = {"source": source, "vetoed": list(vetoed), "official": False}
        for name, frame in frames.items():
            path = directory / f"{member}.{name}.parquet"
            if path.exists():
                raise CatchupError(f"{path} exists: a bridge is written once per attempt")
            frame.to_parquet(path, index=False)
            written[name] = {"path": str(path), "sha256": _sha256_file(path), "rows": len(frame)}
        _write_json(directory / f"{member}.json", written)
        return written


def bridge_rows(root: Path, desk: str) -> dict[str, tuple[pd.Series, pd.Series]]:
    """The bridge rows :class:`FileBridge` wrote for ``desk``, by member, as Task 34's
    ``deploy(bridge=...)`` takes them: ``(hourly equity, daily returns)``, each file checked
    against its recorded sha256."""

    directory = Path(root) / desk
    found: dict[str, tuple[pd.Series, pd.Series]] = {}
    for record in sorted(directory.glob("*.json")):
        written = json.loads(record.read_text(encoding="utf-8"))
        series = []
        for name, (index, value) in (("hourly", ("time", "equity")), ("daily", ("day", "return"))):
            entry = written[name]
            path = Path(entry["path"])
            if _sha256_file(path) != entry["sha256"]:
                raise CatchupError(f"{path} is not the bridge file the catch-up wrote")
            frame = pd.read_parquet(path)
            if frame["official"].any():
                raise CatchupError(f"{path} holds official rows: a bridge is never official")
            series.append(
                pd.Series(frame[value].to_numpy(float), index=pd.DatetimeIndex(frame[index]))
            )
        found[record.stem] = (series[0], series[1])
    return found


# --------------------------------------------------------------------------------------------------
# the plan


def desk_plan(
    selection: Mapping[str, str], finalists: Sequence[str], *, policy: Policy = POLICY
) -> list[tuple[str, str, tuple[str, ...]]]:
    """``[(desk, construction, members)]``: each of ``DESKS`` a single member as selected, then
    the ensemble of all of them as equal sleeves. The selection names exactly ``DESKS``, each a
    different finalist."""

    names = tuple(f"desk-{index}" for index in range(1, policy.scoring.desks + 1))
    if not isinstance(selection, Mapping) or sorted(selection) != sorted(names):
        raise CatchupRefused(f"the selection names exactly the desks {list(names)}")
    teams = [selection[name] for name in names]
    if len(set(teams)) != len(teams):
        raise CatchupRefused(f"a team is chosen for two desks: {teams}")
    strangers = sorted(set(teams) - set(finalists))
    if strangers:
        raise CatchupRefused(f"{strangers} are not finalists of the frozen field")
    plan = [(name, SINGLE, (team,)) for name, team in zip(names, teams, strict=True)]
    plan.append((ENSEMBLE, SLEEVES, tuple(teams)))
    return plan


def member_shares(members: int, initial_equity: float) -> list[float]:
    """Each member's equity: ``initial_equity / n``, the last member taking what the others
    leave so the shares sum to the stage's equity exactly (Task 34's ``Desk.config``)."""

    weights = [1.0 / members] * members
    shares = [initial_equity * weight for weight in weights[:-1]]
    shares.append(initial_equity - math.fsum(shares))
    return shares


def selection_problems(
    records: Sequence[journal.Record], released_at: int, selection: Mapping[str, str]
) -> list[str]:
    """Why ``selection`` is not the user's: the latest ``user_decision`` after the release
    (index ``released_at``) must carry ``decision.desks`` equal to it."""

    decided = [
        record.payload
        for record in records[released_at + 1 :]
        if record.event_type == journal_module.USER_DECISION
        and isinstance((record.payload.get("decision") or {}).get("desks"), Mapping)
    ]
    if not decided:
        return ["the user has not chosen the desks: no user_decision with desks after the release"]
    chosen = dict(decided[-1]["decision"]["desks"])
    if chosen != dict(selection):
        return [f"the selection {dict(selection)} is not the user's latest decision {chosen}"]
    return []


def frozen_candidates(
    records: Sequence[journal.Record], verdict: Mapping[str, Any]
) -> dict[str, str]:
    """Ruling R-DESK-IS-FROZEN (Task 38): each member team of a catch-up ``verdict`` (a
    ``catchup_verdict`` payload) -> the sha256 of its frozen candidate, the ``strategy.py`` a desk
    may deploy and launch. It is read twice, and the two must agree:

    - the freeze record the journal's ``field_frozen`` names -- its file's bytes must hash to the
      journaled ``record_sha256``, which must be the verdict's ``batch`` -- whose finalist entry
      for the team binds ``candidate_sha``;
    - the catch-up's own ``official_evaluated`` record of the team in the verdict's batch and
      attempt (the run that made the bridge and the frozen stream).

    ``CatchupRefused`` when the field is not frozen, the record is not the journaled one, the
    verdict is of another freeze, a team is no finalist, the catch-up evaluated no candidate of
    the team in that attempt, or the two disagree."""

    frozen = [record.payload for record in records if record.event_type == FIELD_FROZEN]
    if len(frozen) != 1:
        raise CatchupRefused(
            f"the journal holds {len(frozen)} field_frozen records: a desk deploys only the "
            "candidates of the one frozen field"
        )
    path = Path(str(frozen[0].get("record")))
    try:
        data = path.read_bytes()
    except OSError as error:
        raise CatchupRefused(f"the freeze record {path} cannot be read: {error}") from None
    digest = hashlib.sha256(data).hexdigest()
    if digest != frozen[0].get("record_sha256"):
        raise CatchupRefused(f"{path} is not the freeze record field_frozen journaled")
    if verdict.get("batch") != digest:
        raise CatchupRefused(
            f"the catch-up verdict of {verdict.get('desk')} names the batch "
            f"{str(verdict.get('batch'))[:12]}, not the frozen field's {digest[:12]}"
        )
    try:
        finalists = {
            str(entry["team"]): str(entry["candidate_sha"])
            for entry in json.loads(data)["record"]["finalists"]
        }
    except (ValueError, KeyError, TypeError) as error:
        raise CatchupRefused(f"{path} holds no finalists' candidates: {error}") from None
    evaluated = {
        str(record.payload.get("team")): str(record.payload.get("candidate_sha"))
        for record in records
        if record.event_type == evaluate.OFFICIAL_EVALUATED
        and record.payload.get("stage") == STAGE.value
        and record.payload.get("batch") == digest
        and record.payload.get("attempt") == verdict.get("attempt")
    }
    found: dict[str, str] = {}
    for member in verdict.get("members") or ():
        team = str(member.get("team")) if isinstance(member, Mapping) else str(member)
        frozen_sha, caught_up = finalists.get(team), evaluated.get(team)
        if frozen_sha is None:
            raise CatchupRefused(f"{team} is not a finalist of the frozen field")
        if caught_up is None:
            raise CatchupRefused(
                f"the catch-up attempt {verdict.get('attempt')} evaluated no candidate of {team}"
            )
        if caught_up != frozen_sha:
            raise CatchupRefused(
                f"the catch-up evaluated {team}'s candidate {caught_up[:12]}, not the frozen "
                f"{frozen_sha[:12]}"
            )
        found[team] = frozen_sha
    return found


def complete_verdicts(
    records: Sequence[journal.Record], *, batch: str | None = None
) -> dict[str, Mapping[str, Any]]:
    """The ``catchup_verdict`` of every desk from the latest **complete** attempt -- one verdict
    for every desk its records name (``desks``) -- by desk; empty when no attempt is complete.
    The verdicts are journaled desk by desk, so a crash between two leaves its attempt incomplete:
    a reader that takes this never mixes one attempt's verdicts with another's (Task 34's desk
    deploy reads the vetoes it binds from here)."""

    attempts: dict[str, dict[str, Mapping[str, Any]]] = {}
    for record in records:
        payload = record.payload
        if record.event_type != CATCHUP_VERDICT or (
            batch is not None and payload.get("batch") != batch
        ):
            continue
        key = str(payload.get("attempt_dir"))
        verdicts = attempts.pop(key, {})
        verdicts[str(payload.get("desk"))] = payload
        attempts[key] = verdicts  # the attempt written last goes last
    for verdicts in reversed(list(attempts.values())):
        named = {str(name) for item in verdicts.values() for name in item.get("desks") or ()}
        if named and set(verdicts) == named:
            return dict(verdicts)
    return {}


# --------------------------------------------------------------------------------------------------
# the run


def run_catchup(
    selection: Mapping[str, str],
    *,
    store_root: Path,
    launch_monday: pd.Timestamp | str,
    out_root: Path,
    journal: Path,
    freeze_record: Path,
    key: bytes | None = None,
    salt: bytes | None = None,
    salt_dir: Path | None = None,
    sealed_root: Path | None = None,
    evaluator: Callable[..., OfficialResult] = official_evaluate,
    stream_pass: Callable[[Path, store.CausalStore, Sequence[pd.Timestamp]], BookStream]
    | None = None,
    bridge: BridgeSink | None = None,
    cpus: tuple[int, ...] | None = None,
    integrity_mode: str = INTEGRITY_MODE,
    policy: Policy = POLICY,
) -> dict[str, Any]:
    """Run the catch-up of ``selection`` (see the module docstring); return, per desk, its
    members' verdicts and bridge rows.

    ``store_root`` is the catch-up generation (the sealed one, or a later one checked against it:
    ``sealed_root``, by default its sibling named by the freeze record's ``generation_id``);
    ``out_root/attempt-NN`` receives this attempt; ``stream_pass`` replays a candidate over the
    Mondays from the secret start (default: the official bwrap worker); ``bridge`` defaults to a
    :class:`FileBridge` under the attempt. A substitute evaluator, replay or sink is refused on the
    tournament journal."""

    journal_path, out_root = Path(journal), Path(os.path.abspath(out_root))  # journaled paths
    tournament = evaluate.is_tournament_journal(journal_path)
    if tournament and (
        evaluator is not official_evaluate or stream_pass is not None or bridge is not None
    ):
        raise CatchupRefused(
            "a substitute evaluator, replay or bridge sink serves tests and the rehearsal only, "
            "never the tournament journal"
        )
    if tournament and salt_dir is not None:  # a usage error: refused before anything is read
        raise CatchupRefused("the tournament's freeze salt lives in the fixed private store")
    try:
        launch = utc(launch_monday)
        start, end = stage_bounds(STAGE, catchup_end=launch)
    except (TypeError, ValueError) as error:
        raise CatchupRefused(f"the launch Monday is refused: {error}") from None
    with _finals(journal_path), _locked(out_root):
        # every precondition is read under the finals lock: nothing moves between check and run
        cpus = sealed.organizer_cpus(cpus, tournament=tournament, policy=policy)
        key = sealed.organizer_key(key, journal_path)
        records = journal_module.read(journal_path)
        # R-POINT-OF-NO-RETURN-ENFORCED (Task 38): the user's latest word -- a hold, a cancel, a
        # word that withdrew the desks it stands on -- stops the catch-up before anything runs
        word = user_word.finals_problem(records, "catch-up")
        if word is not None:
            raise CatchupRefused(f"the user's word stops the catch-up: {word}")
        activation.check_active(journal_path, key, ("A1", "A2"), records=records, policy=policy)
        batch = sealed.open_batch(freeze_record, journal_path, key=key, records=records)
        released = _release(records, batch)
        problems = selection_problems(records, released[0], selection)
        if problems:
            raise CatchupRefused("; ".join(problems))
        plan = desk_plan(selection, batch.teams, policy=policy)
        salt = sealed.batch_salt(batch, journal_path, salt, salt_dir)
        # the evaluator that ran the IS and the holdout runs the catch-up (R-EVALUATOR-FINGERPRINT)
        sealed.check_evaluator(
            sealed.live_evaluator(),
            batch.frozen.get("evaluator") or {},
            "the field was frozen under",
        )
        teams = sorted({team for _, _, members in plan for team in members})
        holdout = {item["team"]: item["holdout"] for item in released[1]["finalists"]}
        codes, notes, door_for, opened = _store_checks(
            Path(store_root), batch, launch, salt=salt, sealed_root=sealed_root
        )
        attempt_dir = _next_attempt(out_root)
        attempt = int(ATTEMPT.fullmatch(attempt_dir.name).group(1))  # type: ignore[union-attr]
        door = None
        if not codes:
            door = (
                batch.path
                if door_for is None
                else _door(batch, door_for, attempt_dir, journal_path, key)
            )
        runs: dict[str, _TeamRun] = {}
        faults: dict[str, str] = {}
        if not codes:
            assert door is not None and opened is not None
            replay = stream_pass or _official_replay(cpus)
            for team in teams:
                try:
                    runs[team] = _run_team(
                        batch,
                        team,
                        store_root=Path(store_root),
                        opened=opened,
                        door=door,
                        launch=launch,
                        attempt_dir=attempt_dir,
                        journal_path=journal_path,
                        key=key,
                        salt=salt,
                        evaluator=evaluator,
                        replay=replay,
                        cpus=cpus,
                        policy=policy,
                        integrity_mode=integrity_mode,
                        holdout_stream=str(holdout[team]["stream_sha"]),
                        attempt=attempt,
                    )
                except _FaultError as fault:
                    faults[team] = str(fault)
                    _incident(journal_path, batch, team, "organizer_fault", str(fault), attempt)
            if faults:
                raise CatchupFaulted(faults)
        sink = FileBridge(attempt_dir / BRIDGE) if bridge is None else bridge
        report: dict[str, Any] = {
            "attempt": attempt,
            "launch": launch.isoformat(),
            "secret_start": secret_start(salt),
            "door_record": None if door is None else str(door),
            "store_notes": list(notes),
            "streams": {team: run.stream_record for team, run in runs.items()},
            "desks": {},
        }
        for desk, construction, members in plan:
            shares = member_shares(len(members), EngineConfig.from_policy(policy).initial_equity)
            verdicts, written = [], {}
            for team, share in zip(members, shares, strict=True):
                run = runs.get(team)
                member_codes = set(codes) | set(run.codes if run else ())
                rows = None
                if not member_codes:  # a clean member: its books re-simulated at its share
                    assert run is not None and opened is not None
                    rows, extra = _bridge(run, share, start, end, opened, policy)
                    member_codes |= set(extra)
                verdict = MemberVerdict(
                    desk,
                    team,
                    share,
                    tuple(sorted(member_codes)),
                    tuple([*notes, *(run.notes if run else ())]),
                )
                if verdict.vetoed:  # a vetoed sleeve becomes cash
                    rows = cash_rows(share, start, end)
                hourly, daily = rows  # type: ignore[misc]
                written[team] = dict(
                    sink(desk, team, hourly, daily, source=SOURCE, vetoed=verdict.codes)
                )
                verdicts.append(verdict)
            vetoed = [v.team for v in verdicts if v.vetoed]
            state = (
                "ok" if not vetoed else ("vetoed" if len(vetoed) == len(verdicts) else "partial")
            )
            payload = {
                "batch": batch.id,
                "attempt": attempt,
                "attempt_dir": str(attempt_dir),
                "desks": [name for name, _, _ in plan],
                "desk": desk,
                "construction": construction,
                "launch": launch.isoformat(),
                "catchup_start": start.isoformat(),
                "verdict": state,
                "members": [v.as_dict() for v in verdicts],
                "bridge": written,
                "streams": {t: runs[t].stream_record for t in members if t in runs},
                "door_record": None if door is None else str(door),
                "door_record_sha256": None if door is None else _sha256_file(door),
                "store_id": None if opened is None else opened.id,
                "veto_codes": list(VETO_CODES),
            }
            journal_module.append(journal_path, CATCHUP_VERDICT, strict_json(payload))
            report["desks"][desk] = {
                "construction": construction,
                "verdict": state,
                "members": {v.team: {**v.as_dict(), "bridge": written[v.team]} for v in verdicts},
            }
    return strict_json(report)  # type: ignore[return-value]


@dataclasses.dataclass(frozen=True)
class _TeamRun:
    team: str
    result: OfficialResult
    weeks: tuple[WeekBook, ...]  # the catch-up weeks of the frozen stream
    codes: tuple[str, ...]
    notes: tuple[str, ...]
    stream_record: Mapping[str, object]
    full_equity: SimResult | None


def _run_team(
    batch: sealed.Batch,
    team: str,
    *,
    store_root: Path,
    opened: store.CausalStore,
    door: Path,
    launch: pd.Timestamp,
    attempt_dir: Path,
    journal_path: Path,
    key: bytes | None,
    salt: bytes,
    evaluator: Callable[..., OfficialResult],
    replay: Callable[[Path, store.CausalStore, Sequence[pd.Timestamp]], BookStream],
    cpus: tuple[int, ...],
    integrity_mode: str,
    holdout_stream: str,
    attempt: int,
    policy: Policy,
) -> _TeamRun:
    entry = batch.finalist(team)
    candidate = Path(str(entry["candidate_dir"]))
    try:
        sealed.check_candidate(candidate, str(entry["candidate_sha"]), team)
    except sealed.SealedRefused as error:
        raise CatchupRefused(str(error)) from None
    start, end = stage_bounds(STAGE, catchup_end=launch)
    out_dir = attempt_dir / "official" / team
    out_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    before = evaluate.environment()
    try:
        result = evaluator(
            candidate,
            stage=STAGE,
            store_root=store_root,
            out_dir=out_dir,
            freeze_record=door,
            team=team,
            key=key,
            catchup_end=launch,
            cpus=cpus,
            integrity_mode=integrity_mode,
            secret_start_salt=salt,
        )
    except OrganizerFault as fault:
        raise _FaultError(fault.reason) from fault
    decisions = list(mondays(pass_start(STAGE, salt=salt), launch))
    try:
        full = replay(candidate, opened, decisions)
    except (LauncherError, LeakError, OrganizerFault) as error:
        raise _FaultError(f"the replay of the frozen stream failed: {error}") from error
    codes: list[str] = []
    notes: list[str] = []
    official_books = evaluate.book_stream(result)
    catch = tuple(w for w in full.weeks if start <= w.decision_time < end)
    prefix = BookStream(tuple(w for w in full.weeks if w.decision_time < start))
    if [w.decision_time for w in full.weeks] != decisions or full.sha256() != result.stream_sha:
        codes.append("PARITY")
        notes.append("the replayed pass is not the official catch-up stream")
    if prefix.sha256() != holdout_stream:
        codes.append("PARITY")
        notes.append("the pass before the catch-up start is not the sealed holdout pass")
    if BookStream(catch).sha256() != official_books.sha256():
        codes.append("PARITY")
        notes.append("the catch-up weeks are not the official books")
    card = json.loads(Path(result.artifacts[SCORECARD]).read_text(encoding="utf-8"))
    if (card.get("store") or {}).get("id") != opened.id:
        codes.append("DATA_INTEGRITY")
        notes.append("the official run read another store than the one verified")
    initial = EngineConfig.from_policy(policy).initial_equity
    fold = float(policy.scoring.fold_cost_multiplier)
    official_daily = {
        float(m): evaluate.daily_returns(result, m) for m in policy.costs.cost_multipliers
    }
    full_equity = None
    try:
        full_equity = simulate_bridge(
            catch, opened, start=start, end=end, share=initial, policy=policy
        )
    except (ValueError, KeyError) as error:
        codes.append("RECONCILIATION")
        notes.append(f"the bridge cannot be re-simulated: {error}")
    finite = all(np.isfinite(series.to_numpy(float)).all() for series in official_daily.values())
    if not finite:
        codes.append("NONFINITE")
        notes.append("the official daily returns hold a non-finite number")
    if full_equity is not None and finite:  # a non-finite run is NONFINITE, not also unreconciled
        found = reconciliation_problems(official_daily[fold], full_equity, initial, policy)
        codes += ["RECONCILIATION"] * bool(found)
        notes += found
    events = pd.read_parquet(result.artifacts["events.parquet"])
    if (events["kind"] == RESIDUAL).any() or (
        full_equity is not None and (full_equity.events["kind"] == RESIDUAL).any()
    ):
        codes.append(RESIDUAL)
        notes.append("the engine recorded a residual position at a settlement")
    notes += _performance_notes(result)
    stream_path = attempt_dir / STREAMS / f"{team}{STREAM_SUFFIX}"
    stream_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    full.to_frame().to_parquet(stream_path, index=False)
    after = evaluate.environment()
    changed = sorted(k for k in after if str(before[k]) != str(after[k]))
    record = {
        "path": str(stream_path),
        "sha256": _sha256_file(stream_path),
        "stream_sha": full.sha256(),
        "weeks": len(full.weeks),
        "first": decisions[0].isoformat(),
    }
    journal_module.append(
        journal_path,
        evaluate.OFFICIAL_EVALUATED,
        {
            "batch": batch.id,
            "stage": STAGE.value,
            "point": team,
            "team": team,
            "attempt": attempt,
            "out_dir": str(out_dir),
            "candidate_sha": result.candidate_sha,
            "scorecard_sha256": _sha256_file(Path(result.artifacts[SCORECARD])),
            "stream": record,
            "integrity_mode": integrity_mode,
            "evaluator": evaluate.evaluator_record(after, result, changed=bool(changed)),
        },
    )
    return _TeamRun(
        team,
        result,
        catch,
        tuple(sorted(set(codes))),
        tuple(notes),
        record,
        full_equity,
    )


# --------------------------------------------------------------------------------------------------
# the store


def _store_checks(
    store_root: Path,
    batch: sealed.Batch,
    launch: pd.Timestamp,
    *,
    salt: bytes,
    sealed_root: Path | None,
) -> tuple[list[str], list[str], str | None, store.CausalStore | None]:
    """``(codes, notes, door_generation, store)``: the store-level vetoes (every sleeve), the
    generation a door record must open (``None``: the freeze record opens the store itself) and
    the opened store -- or a refusal for a store that is not a generation of this policy holding
    the warm-up through the launch Monday."""

    try:
        manifest = snapshot.verify_generation(store_root)
    except (store.GenerationError, OSError, ValueError) as error:
        return ["DATA_INTEGRITY"], [f"the catch-up generation does not verify: {error}"], None, None
    if manifest.get("kind") != "generation":
        raise CatchupRefused(f"{store_root} is a {manifest.get('kind')}, not a generation")
    if manifest.get("policy_sha256") != batch.record.policy_sha256:
        raise CatchupRefused(f"{store_root} was built under another policy than the freeze's")
    opened = store.CausalStore.open(store_root, verify=False)
    first = pass_start(STAGE, salt=salt)
    if opened.end < launch or opened.start > first:
        raise CatchupRefused(
            f"the catch-up generation [{opened.start}, {opened.end}) does not hold the warm-up "
            f"through the launch Monday {launch}"
        )
    if manifest["id"] == batch.record.generation_id:
        return [], [], None, opened
    sealed_root = (
        Path(store_root).parent / batch.record.generation_id if sealed_root is None else sealed_root
    )
    found = append_invariance_problems(sealed_root, store_root, batch.record.generation_id)
    if found:
        return ["APPEND_INVARIANCE"], found, None, opened
    return [], [f"door record for generation {manifest['id'][:12]}"], str(manifest["id"]), opened


def _door(
    batch: sealed.Batch,
    generation_id: str,
    attempt_dir: Path,
    journal_path: Path,
    key: bytes,
) -> Path:
    """The door record of a later catch-up generation: the freeze record re-signed for it, every
    other field the freeze's and the journal head current; written once per attempt."""

    door = attempt_dir / DOOR
    record = dataclasses.replace(
        batch.record,
        created_at=_utc_now(),
        generation_id=generation_id,
        journal_head=journal_module.head(journal_path),
    )
    write_freeze_record(record, door, key)
    return door


def append_invariance_problems(sealed_root: Path, catchup_root: Path, sealed_id: str) -> list[str]:
    """How the catch-up generation rewrites the sealed one (empty: it only appends). Both are cut
    at the sealed generation's end into IS-style mounts (``snapshot.build_is_mount``: the data any
    decision before that instant can see) and compared file by file. A sealed generation that is
    missing or does not verify, or a catch-up generation that does not start with it and reach
    past its end, is the operator's error: ``CatchupRefused``, never a veto."""

    try:
        old = snapshot.verify_generation(Path(sealed_root), expected_id=sealed_id)
    except (store.GenerationError, OSError, ValueError) as error:
        # an operator's error (a wrong or missing --sealed-root), never a veto
        raise CatchupRefused(
            f"the sealed generation {sealed_id[:12]} is not at {sealed_root} or does not verify "
            f"({error}): give --sealed-root"
        ) from None
    cut = store.parse_time(old["end"])
    new = snapshot.verify_generation(Path(catchup_root))
    if new.get("start") != old.get("start") or store.parse_time(new["end"]) < cut:
        raise CatchupRefused(  # another store than a continuation: the operator's to fix
            f"the catch-up generation [{new.get('start')}, {new.get('end')}) does not extend the "
            f"sealed one [{old.get('start')}, {old.get('end')})"
        )
    with tempfile.TemporaryDirectory(prefix="t8-catchup-invariance-") as directory:
        scratch = Path(directory)
        try:
            a = snapshot.build_is_mount(Path(sealed_root), scratch / "sealed", cut=cut)
            b = snapshot.build_is_mount(Path(catchup_root), scratch / "catchup", cut=cut)
            ma = snapshot.verify_generation(scratch / "sealed" / f"{store.MOUNT_PREFIX}{a}")
            mb = snapshot.verify_generation(scratch / "catchup" / f"{store.MOUNT_PREFIX}{b}")
        finally:
            for path in scratch.rglob("*"):
                if path.is_dir():
                    path.chmod(0o700)
    differ = sorted(
        name
        for name in set(ma["files"]) | set(mb["files"])
        if ma["files"].get(name) != mb["files"].get(name)
    )
    if differ or ma.get("shape") != mb.get("shape"):
        return [
            f"the catch-up generation rewrites the sealed one before {cut}: "
            f"{', '.join(differ) or 'its shape'}"
        ]
    return []


# --------------------------------------------------------------------------------------------------
# the bridge


def simulate_bridge(
    weeks: Sequence[WeekBook],
    opened: store.CausalStore,
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    share: float,
    policy: Policy = POLICY,
) -> SimResult:
    """The frozen catch-up books traded flat from ``share`` at 1x over ``[start, end)``: exactly
    the desk's frozen reference (Task 34's ``paper.bridge_reference``: the books' symbols and BTC,
    the participation prefix, the policy's engine at the member's share)."""

    config = dataclasses.replace(EngineConfig.from_policy(policy), initial_equity=float(share))
    held = {p.symbol for week in weeks if week.status == "valid" for p in week.book.positions}
    symbols = sorted(held | {opened.benchmarks["BTC"]})
    market = load_market(
        opened, start, end, symbols, prefix_hours=config.participation_lookback_hours
    )
    return simulate(
        list(weeks),
        market,
        start=start,
        end=end,
        cost_multiplier=float(policy.scoring.fold_cost_multiplier),
        config=config,
    )


def reconciliation_problems(
    official: pd.Series, bridge: SimResult, initial: float, policy: Policy = POLICY
) -> list[str]:
    """Why the bridge does not reconcile: its daily returns are not the official run's (same
    days, ``POLICY.paper.parity_tolerance``), or its equity at a midnight is not the initial
    equity compounded by its daily returns."""

    problems = []
    ours = bridge.daily_returns
    if not ours.index.as_unit("us").equals(official.index.as_unit("us")):
        problems.append("the bridge's days are not the official run's")
    elif not _close(ours.to_numpy(float), official.to_numpy(float), policy):
        worst = int(np.nanargmax(np.abs(ours.to_numpy(float) - official.to_numpy(float))))
        problems.append(f"the bridge's daily return on {ours.index[worst].date()} is not official")
    equity = bridge.hourly_equity
    compounded = initial * np.cumprod(1.0 + ours.to_numpy(float))
    midnights = ours.index + _DAY
    marks = equity.reindex(midnights).to_numpy(float)
    if not _close(marks, compounded, policy):
        problems.append("the bridge's equity is not its daily returns compounded")
    return problems


def cash_rows(share: float, start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.Series, pd.Series]:
    """A vetoed sleeve's bridge: its share flat at every hour end of ``[start, end)``, a zero
    return every day."""

    hours = pd.date_range(start + _HOUR, end, freq="h", unit="us")
    days = pd.date_range(start, end - _DAY, freq="D", unit="us")
    return pd.Series(float(share), index=hours), pd.Series(0.0, index=days)


def _bridge(
    run: _TeamRun,
    share: float,
    start: pd.Timestamp,
    end: pd.Timestamp,
    opened: store.CausalStore,
    policy: Policy,
) -> tuple[tuple[pd.Series, pd.Series] | None, list[str]]:
    """A clean member's bridge rows at ``share`` (its catch-up books re-simulated), or ``None``
    with ``NONFINITE`` when they hold a non-finite number."""

    if run.full_equity is not None and share == EngineConfig.from_policy(policy).initial_equity:
        result = run.full_equity  # a single desk: the run already re-simulated at full equity
    else:
        result = simulate_bridge(
            run.weeks, opened, start=start, end=end, share=share, policy=policy
        )
    hourly, daily = result.hourly_equity, result.daily_returns
    finite = np.isfinite(hourly.to_numpy(float)).all() and np.isfinite(daily.to_numpy(float)).all()
    return ((hourly, daily), []) if finite else (None, ["NONFINITE"])


def _performance_notes(result: OfficialResult) -> list[str]:
    """What the catch-up shows and never acts on: the Sharpes, ruin, the twin and integrity."""

    s1, s2 = result.summary_1x, result.summary_2x
    notes = [f"sharpe 1x {s1.get('sharpe')}, 2x {s2.get('sharpe')} (never a veto)"]
    if s1.get("ruined") or s2.get("ruined"):
        notes.append("ruined (performance, never a veto)")
    if result.twin is not None and not result.twin.passed:
        notes.append("the sealed twin failed (integrity of the research, never a catch-up veto)")
    if not result.integrity.passed:
        notes.append("integrity failed (never a catch-up veto)")
    if s1.get("invalid_weeks"):
        notes.append(f"{s1.get('invalid_weeks')} invalid weeks (cash weeks, never a veto)")
    return notes


def _official_replay(
    cpus: tuple[int, ...] | None,
) -> Callable[[Path, store.CausalStore, Sequence[pd.Timestamp]], BookStream]:
    """The replay of a candidate over its Mondays in the official bwrap worker, confined (the
    Landlock ABI an official run needs): the desks' frozen stream."""

    def check(report: Mapping[str, object]) -> None:
        abi = report.get("landlock")
        if isinstance(abi, bool) or not isinstance(abi, int) or abi < LANDLOCK_MIN_ABI:
            raise OrganizerFault(
                f"the replay worker came up with Landlock {abi!r}",
                stage=STAGE,
                team="replay",
            )

    def run(candidate: Path, opened: store.CausalStore, decisions: Sequence[pd.Timestamp]):
        code = (Path(candidate) / "strategy.py").read_bytes()
        with tempfile.TemporaryDirectory(prefix="t8-catchup-replay-") as directory:
            private = Path(directory)
            worker = official_worker(private / "sdk", cpus)
            (private / "candidate").mkdir(mode=0o700)
            staged = stage_source(code, private / "candidate")
            done = strategy_pass(
                staged, opened, list(decisions), worker=worker, on_up=check, require_proc_cpu=True
            )
        return done.stream

    return run


# --------------------------------------------------------------------------------------------------
# helpers


def _release(
    records: Sequence[journal.Record], batch: sealed.Batch
) -> tuple[int, Mapping[str, Any]]:
    """The batch's ``release_published`` (its index) and the release it names, verified."""

    found = [
        (index, r.payload)
        for index, r in enumerate(records)
        if r.event_type == sealed.RELEASE_PUBLISHED and r.payload.get("batch") == batch.id
    ]
    if len(found) != 1:
        raise CatchupRefused("the sealed batch is not released: the catch-up follows the release")
    index, payload = found[0]
    path = Path(str(payload.get("release")))
    try:
        data = path.read_bytes()
    except OSError as error:
        raise CatchupRefused(f"the release {path} cannot be read: {error}") from None
    if hashlib.sha256(data).hexdigest() != payload.get("release_sha256"):
        raise CatchupRefused(f"{path} is not the release the journal published")
    return index, json.loads(data)


def _incident(
    journal_path: Path, batch: sealed.Batch, team: str, kind: str, detail: str, attempt: int
) -> None:
    journal_module.append(
        journal_path,
        journal_module.INCIDENT,
        {
            "batch": batch.id,
            "stage": STAGE.value,
            "point": team,
            "team": team,
            "kind": kind,
            "attempt": attempt,
            "detail": sealed.clip(detail),
        },
    )


def _close(a: np.ndarray, b: np.ndarray, policy: Policy) -> bool:
    if a.shape != b.shape or not (np.isfinite(a).all() and np.isfinite(b).all()):
        return False
    tolerance = policy.paper.parity_tolerance
    return bool(
        np.all(np.abs(a - b) <= tolerance * np.maximum(1.0, np.maximum(np.abs(a), np.abs(b))))
    )


@contextlib.contextmanager
def _finals(journal_path: Path) -> Iterator[None]:
    """The finals lock (``activation.finals_lock``) for the whole catch-up: one finals writer at a
    time, so no two catch-ups interleave. A refusal inside it -- the lock taken, an activation
    that no longer holds, a batch, salt, key or evaluator the sealed module refuses -- is a
    :class:`CatchupRefused`."""

    try:
        with activation.finals_lock(journal_path):
            yield
    except (activation.ActivationError, sealed.SealedRefused) as error:
        raise CatchupRefused(str(error)) from None


@contextlib.contextmanager
def _locked(out_root: Path) -> Iterator[None]:
    out_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(out_root / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CatchupRefused(f"another catch-up holds {out_root / LOCK}") from None
        yield
    finally:
        os.close(fd)


def _next_attempt(out_root: Path) -> Path:
    numbers = [
        int(match.group(1))
        for entry in out_root.iterdir()
        if (match := ATTEMPT.fullmatch(entry.name)) is not None
    ]
    attempt = out_root / f"attempt-{max(numbers, default=0) + 1:02d}"
    attempt.mkdir(mode=0o700)
    return attempt


def _write_json(path: Path, value: object) -> None:
    body = json.dumps(strict_json(value), allow_nan=False, sort_keys=True, indent=2) + "\n"
    path.write_text(body, encoding="utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "BRIDGE",
    "CATCHUP_VERDICT",
    "DESKS",
    "DOOR",
    "ENSEMBLE",
    "INTEGRITY_MODE",
    "STREAMS",
    "VETO_CODES",
    "BridgeSink",
    "CatchupError",
    "CatchupFaulted",
    "CatchupRefused",
    "FileBridge",
    "MemberVerdict",
    "append_invariance_problems",
    "bridge_rows",
    "cash_rows",
    "complete_verdicts",
    "desk_plan",
    "frozen_candidates",
    "member_shares",
    "reconciliation_problems",
    "run_catchup",
    "selection_problems",
    "simulate_bridge",
]
