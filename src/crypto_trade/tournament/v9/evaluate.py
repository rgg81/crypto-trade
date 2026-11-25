"""The official evaluation of a round (spec §7, §9; plan Task 31). Organizer-only.

After a round closes, every team's counted submission is evaluated officially, one team at a time
in the round's salted order, on the organizer's CPUs. This module finds the submissions, runs the
evaluations and journals what they found; ranking, uniqueness, the critic and publishing read
the journal and the artifacts it points to.

**Which submission.** Receipt metrics are never trusted: the official run recomputes everything.
The submission is the one the round runner counted (``round.round_views``: the last harvested
receipt whose evaluation the witness confirmed among the witnessed full-IS begins, with an ``ok``
end; a re-judged receipt's final verdict is its second ``submission_received``, ``rejudged_of``).
The round must be closed first: ``round.close_round`` runs the witness's final ``--once
--reverify`` pass and refuses to close while a receipt is still pending (R-RECEIPT-PENDING), so
nothing is ever silently dropped -- a receipt still unconfirmable is the orchestrator's to settle
(``top40v9_round.py repair --action settle_receipt``). A team without a counted receipt is unscored
that round and continues; in the final round its last counted submission of an earlier round
stands (``carried``). The candidate is the runner's verified copy of the lane's
``candidates/<sha>/strategy.py``; when the runner could not copy it, :func:`harvest` reads it from
the lane with the runner's own lane reads (R-LANE-READS: ``O_NOFOLLOW`` under directory fds,
``S_ISREG`` on the fd, size-capped), and its bytes must hash to the counted ``candidate_sha``.

**The trial count** behind the IS DSR is the witness copy's ``evaluations`` -- every begin,
orphans included (R-DSR-INPUTS); a copy that is absent or does not verify is the organizer's
problem, never a number to guess.

**The runs.** ``official.official_evaluate`` on the IS mount, integrity ``full``, pinned to
``POLICY.host.organizer_cpus``, each into a fresh, empty ``attempt-NN`` directory. An
``OrganizerFault`` is journaled as an ``incident`` and the team is not scored: the organizer
repairs and runs it again (an engine or kit bug: every team again, spec §7). The whole round runs
under one lock beside the outputs, with every temporary directory of the official evaluator,
integrity and the broker inside the organizer's own ``<out_root>/.tmp`` -- so after a run that
was SIGKILLed, the next one sweeps exactly what that run left (``.<attempt>.staging-*`` beside the
attempts, and ``t9-official-*`` and the rest under ``.tmp``) and never another process's files.

**What is journaled**, per team: ``official_evaluated`` (where the artifacts are, the scorecard's
sha256, the score, the submission it evaluated, the wall time, the decisions the workers ran and
the data kinds the candidate actually requested, ``broker.record_requests``) and
``integrity_checked`` (the verdict and, for a failure, its strategy attribution: ``integrity``
reports only strategy-linked failures, organizer faults being exceptions). A durability warning is
an ``incident``.

**The cost** (R-INTEGRITY-COST-SCHEDULE). Full integrity is 14 passes of the strategy (about a
thousand decisions per team). Every evaluation's wall time over its decisions is recorded; the
round's median, and the field's projected wall-clock at that median, are written beside the
attempts (``cost.json``). A median above ``POLICY.official.max_median_decision_seconds`` is an
``incident`` for the user at C1 -- never a reason to cut a check.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from crypto_trade.tournament.v9 import (
    broker,
    journal,
    kit,
    kit_build,
    ledger,
    loaded,
    probes,
    source_review,
)
from crypto_trade.tournament.v9 import round as rounds
from crypto_trade.tournament.v9.books import BookStream
from crypto_trade.tournament.v9.integrity import UNPARSEABLE, IntegrityReport
from crypto_trade.tournament.v9.invariance import CheckReport
from crypto_trade.tournament.v9.official import (
    ARTIFACTS,
    SCORECARD,
    OfficialResult,
    OrganizerFault,
    official_evaluate,
)
from crypto_trade.tournament.v9.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v9.scoring import Score
from crypto_trade.tournament.v9.source_review import Finding
from crypto_trade.tournament.v9.windows import Stage
from crypto_trade.tournament.v9.workspace import TeamStage

STAGE = Stage.IS
INTEGRITY_MODE = "full"
OFFICIAL_MODULE = "crypto_trade.tournament.v9.official"
EVALUATE_MODULE = "crypto_trade.tournament.v9.evaluate"
UV_LOCK = "uv.lock"
ATTEMPT = re.compile(r"attempt-([0-9]{2,})")
TMP = ".tmp"
LOCK = ".evaluate.lock"
COST = "cost.json"
RECEIPTS = "receipts"
OFFICIAL_EVALUATED = "official_evaluated"
INTEGRITY_CHECKED = "integrity_checked"
STAGING = re.compile(r"\.attempt-[0-9]{2,}\.staging-.+")
MAX_DETAIL_CHARS = rounds.MAX_DETAIL_CHARS

_SHA = re.compile(r"[0-9a-f]{64}")
_TEAM = re.compile(r"(?:team|canary)-[0-9]{2}")

journal_module = journal  # the module, under a name ``evaluate_round``'s ``journal=`` cannot shadow


class EvaluationError(RuntimeError):
    """The round cannot be evaluated as asked; nothing was scored."""


class EvaluationRefused(EvaluationError):  # noqa: N818 - named for what it reports
    """A precondition does not hold: an open round, a pending receipt, an unwitnessed ledger, a
    candidate copy that does not hash to its submission, another evaluation running."""


class HarvestError(EvaluationError):
    """A lane file the harvest reads is an invalid team artifact (a link, not a regular file, too
    large, malformed) or names a candidate the lane does not hold."""


class RoundFaulted(EvaluationError):  # noqa: N818 - named for what it reports
    """Some evaluations met an organizer fault: each is journaled as an ``incident`` and nothing of
    it was scored. ``faults`` maps the team to the fault; ``results`` holds the teams that were
    evaluated. Repair, then evaluate the faulted teams again."""

    def __init__(self, faults: Mapping[str, OrganizerFault], results: Mapping[str, OfficialResult]):
        self.faults = dict(faults)
        self.results = dict(results)
        names = ", ".join(sorted(self.faults))
        super().__init__(
            f"organizer faults in the official evaluation of {names}: journaled as incidents, "
            "nothing of them scored; repair and run them again"
        )


@dataclasses.dataclass(frozen=True)
class Submission:
    """A candidate to evaluate officially.

    ``candidate_dir`` is the organizer's copy (its ``strategy.py``); ``round_id`` is the round
    whose counted receipt names it (``None`` for a bare :func:`harvest`); ``carried`` marks an
    earlier round's submission standing in the final round; ``trial_count`` is the witnessed
    ``evaluations`` of the team's ledger, every begin, orphans included (``None`` until read)."""

    team: str
    candidate_sha: str
    candidate_dir: Path
    round_id: str | None = None
    receipt_sha256: str | None = None
    carried: bool = False
    trial_count: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.team, str) or not _TEAM.fullmatch(self.team):
            raise ValueError(f"a team id is team-NN or canary-NN: {self.team!r}")
        if not isinstance(self.candidate_sha, str) or not _SHA.fullmatch(self.candidate_sha):
            raise ValueError(f"candidate_sha must be a sha256: {self.candidate_sha!r}")
        object.__setattr__(self, "candidate_dir", Path(self.candidate_dir))
        count = self.trial_count
        if count is not None and (isinstance(count, bool) or not isinstance(count, int)):
            raise ValueError(f"trial_count must be a count or None: {count!r}")
        if count is not None and count < 0:
            raise ValueError(f"trial_count must be a count or None: {count!r}")

    def as_dict(self) -> dict[str, object]:
        return {
            "round_id": self.round_id,
            "receipt_sha256": self.receipt_sha256,
            "carried": self.carried,
            "trial_count": self.trial_count,
        }


@dataclasses.dataclass(frozen=True)
class CostReport:
    """The round's measured cost (R-INTEGRITY-COST-SCHEDULE): each evaluated team's wall seconds
    per decision, their median, the median decisions per team, and the field's projected serial
    wall-clock at that median (``POLICY.teams`` teams); ``escalate`` when the median is above
    ``POLICY.official.max_median_decision_seconds``."""

    seconds_per_decision: Mapping[str, float]
    median_seconds_per_decision: float | None
    decisions_per_team: float | None
    projected_field_seconds: float | None
    field_teams: int
    threshold_seconds: float
    escalate: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "seconds_per_decision": dict(sorted(self.seconds_per_decision.items())),
            "median_seconds_per_decision": self.median_seconds_per_decision,
            "decisions_per_team": self.decisions_per_team,
            "projected_field_seconds": self.projected_field_seconds,
            "field_teams": self.field_teams,
            "threshold_seconds": self.threshold_seconds,
            "escalate": self.escalate,
        }


@dataclasses.dataclass(frozen=True)
class Evaluated:
    """One team's official evaluation as the journal records it: the result rebuilt from its
    verified artifacts, and the ``official_evaluated`` payload."""

    team: str
    result: OfficialResult
    payload: Mapping[str, Any]


# --------------------------------------------------------------------------------------------------
# harvest and submissions


def harvest(
    stage: TeamStage, organizer_dir: Path, *, candidate_sha: str | None = None
) -> Submission | None:
    """Copy the lane's ``outbox/SUBMISSION.json`` and the candidate it names (or
    ``candidate_sha``, the one the runner counted) into ``organizer_dir/<team>/``; ``None`` when
    the outbox holds no receipt.

    Every lane read is the runner's (``round.read_lane_file``: no link followed, a regular file
    within the cap); the receipt is parsed as the runner parses it, its metrics never read. A
    lane artifact that is not what the kit writes, a malformed receipt, or a candidate whose bytes
    do not hash to its name is a :class:`HarvestError`. The candidate lands alone as
    ``<team>/<sha>/strategy.py`` (the one shape the broker runs), the receipt as
    ``<team>/receipts/<sha256 of its bytes>.json``."""

    if candidate_sha is not None and not _SHA.fullmatch(str(candidate_sha)):
        raise ValueError(f"candidate_sha must be a sha256: {candidate_sha!r}")
    try:
        data = rounds.read_lane_file(stage.lane, kit.OUTBOX, kit.SUBMISSION)
    except rounds.LaneFileError as error:
        raise HarvestError(f"{stage.team}'s receipt is an invalid team artifact: {error}") from None
    if data is None:
        return None
    # The runner's own receipt parser: the candidate and the ledger references, never the metrics.
    named, _begin, _end, why = rounds._receipt_fields(data)
    if named is None:
        raise HarvestError(f"{stage.team}'s receipt is refused: {why}")
    wanted = candidate_sha or named
    try:
        source = rounds.read_lane_file(
            stage.lane, kit.CANDIDATES, wanted, kit.STRATEGY, limit=rounds.MAX_CANDIDATE_BYTES
        )
    except rounds.LaneFileError as error:
        raise HarvestError(
            f"{stage.team}'s candidate is an invalid team artifact: {error}"
        ) from None
    if source is None:
        raise HarvestError(f"{stage.team}'s lane holds no candidates/{wanted[:12]}/strategy.py")
    if _sha256(source) != wanted:
        raise HarvestError(f"{stage.team}'s candidates/{wanted[:12]} does not hash to its name")
    team_dir = Path(organizer_dir) / stage.team
    receipt = _sha256(data)
    _write_private(team_dir / RECEIPTS / f"{receipt}.json", data)
    candidate = team_dir / wanted
    _write_private(candidate / kit.STRATEGY, source)
    return Submission(stage.team, wanted, candidate, receipt_sha256=receipt)


def round_submissions(
    journal_path: Path,
    round_id: str,
    *,
    rounds_dir: Path,
    witness_out: Path,
    final: bool = False,
    stages: Mapping[str, TeamStage] | None = None,
    organizer_dir: Path | None = None,
) -> tuple[dict[str, Submission], dict[str, str]]:
    """The submission each team of the closed round ``round_id`` is evaluated on, and why each
    other team is unscored this round: ``(submissions, unscored)``.

    The counted candidate (``round.round_views``) is read from the runner's copy,
    ``<rounds_dir>/<round>/harvest/<team>/candidates/<sha>/strategy.py``. A copy the runner could
    not make is harvested from the lane (``stages`` and ``organizer_dir``). A team with no counted
    receipt is unscored, unless ``final``: then its last counted submission of an earlier round
    stands (``carried``). Each team's ``trial_count`` is its witness copy's ``evaluations``."""

    records = journal.read(journal_path)
    counted, unscored = counted_candidates(records, round_id, final=final)
    submissions: dict[str, Submission] = {}
    for team, (source_round, candidate) in counted.items():
        directory = Path(rounds_dir) / source_round / "harvest" / team / "candidates" / candidate
        if not (directory / kit.STRATEGY).is_file():
            if stages is None or organizer_dir is None or team not in stages:
                raise EvaluationRefused(
                    f"the runner holds no copy of {team}'s candidate {candidate[:12]} and no "
                    "stage was given to harvest it from"
                )
            taken = harvest(stages[team], organizer_dir, candidate_sha=candidate)
            if taken is None:
                raise EvaluationRefused(f"{team}'s outbox no longer holds a receipt to harvest")
            directory = taken.candidate_dir
        _check_candidate(directory, candidate, team)
        submissions[team] = Submission(
            team,
            candidate,
            directory,
            round_id=source_round,
            receipt_sha256=_counted_receipt(records, source_round, team, candidate),
            carried=source_round != round_id,
            trial_count=witnessed_trials(witness_out, team),
        )
    return submissions, unscored


def counted_candidates(
    records: Sequence[journal.Record], round_id: str, *, final: bool
) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """``({team: (source_round, candidate_sha)}, {team: why unscored})`` for every team of the
    closed round ``round_id``: the runner's counted candidate (``round.round_views``), or -- when
    ``final`` -- the last counted candidate of an earlier round (carried). Refused: a round never
    opened, a round not closed, a receipt still pending."""

    opened = rounds.round_opened(records, round_id)
    if opened is None:
        raise EvaluationRefused(f"round {round_id} was never opened")
    if not rounds.round_is_closed(records, round_id):
        raise EvaluationRefused(
            f"round {round_id} is not closed: `top40v9_round.py close` runs the witness's final "
            "--once --reverify pass and settles every pending receipt before anything is "
            "evaluated"
        )
    views = rounds.round_views(records, round_id)
    earlier = _earlier_rounds(records, round_id)
    counted: dict[str, tuple[str, str]] = {}
    unscored: dict[str, str] = {}
    for team in sorted(opened.get("teams", ())):
        view = views[team]
        if view.pending:
            raise EvaluationRefused(
                f"{team} has receipts still pending in round {round_id}: settle them first"
            )
        source_round, candidate = round_id, view.last_candidate
        if candidate is None and final:
            for previous in reversed(earlier):
                found = rounds.round_views(records, previous).get(team)
                if found is not None and found.last_candidate:
                    source_round, candidate = previous, found.last_candidate
                    break
        if candidate is None:
            unscored[team] = (
                "no counted submission in this round"
                if not final
                else "no counted submission in this round or an earlier one"
            )
            continue
        counted[team] = (source_round, candidate)
    return counted, unscored


def witnessed_trials(witness_out: Path, team: str) -> int:
    """``evaluations`` of the witness copy of ``team``'s ledger: every begin, orphans included
    (R-DSR-INPUTS). Refused when the copy is absent (the witness never ran: the count is unknown,
    not zero) or does not verify (the organizer's copy)."""

    summary = ledger.Ledger(rounds.witness_copy(witness_out, team)).verify()
    if not summary.present:
        raise EvaluationRefused(
            f"no witness copy of {team}'s ledger: its trial count is unknown, not zero"
        )
    if summary.broken:
        raise EvaluationRefused(
            f"the witness copy of {team}'s ledger does not verify ({summary.detail}): the "
            "organizer's copy must be repaired before its DSR can be priced"
        )
    status, _ = rounds.witness_status(witness_out)
    entry = ((status or {}).get("teams") or {}).get(team)
    accepted = entry.get("summary") if isinstance(entry, Mapping) else None
    if (
        status is None
        or status.get("schema") != ledger.WITNESS_STATUS_SCHEMA
        or status.get("source_authority") != ledger.WITNESS_AUTHORITY
        or team in (status.get("errors") or {})
        or any(team in (status.get(flag) or ()) for flag in ("tampered", "broken", "oversized"))
        or not isinstance(accepted, Mapping)
        or any(accepted.get(key) != value for key, value in summary.as_dict().items())
    ):
        raise EvaluationRefused(
            f"{team}'s trial count lacks a complete host witness status bound to its copied head"
        )
    return summary.evaluations


def ledger_disclosure(witness_out: Path, team: str) -> dict[str, object]:
    """What travels with a team's results about its ledger: the witnessed counts, and whether the
    witness's ``status.json`` lists it tampered or oversized (ledger docstring)."""

    summary = ledger.Ledger(rounds.witness_copy(witness_out, team)).verify()
    status, _ = rounds.witness_status(witness_out)
    listed = {name: team in ((status or {}).get(name) or ()) for name in ("tampered", "oversized")}
    return {
        "evaluations": summary.evaluations if summary.present else None,
        "completed": summary.completed if summary.present else None,
        "orphaned": summary.orphaned if summary.present else None,
        **listed,
    }


# --------------------------------------------------------------------------------------------------
# the round's evaluation


def evaluate_round(
    round_id: str,
    *,
    submissions: Mapping[str, Submission],
    store_root: Path,
    out_root: Path,
    journal: Path,
    final: bool = False,
    cpus: tuple[int, ...] | None = None,
    rerun_reason: str | None = None,
    evaluator: Callable[..., OfficialResult] = official_evaluate,
    clock: Callable[[], float] = time.monotonic,
    policy: Policy = POLICY,
) -> dict[str, OfficialResult]:
    """Evaluate every submission officially, one after another in the round's salted order
    (``round_opened``'s ``order``), and journal each evaluation; return the results by team.

    ``store_root`` is the IS mount; ``out_root/<round>/<team>/attempt-NN`` receives each run's
    artifacts; ``final`` is whether this is the final IS round (journaled, so every later step can
    check it is told the same); ``cpus`` defaults to ``POLICY.host.organizer_cpus``;
    ``rerun_reason`` says why a round already evaluated runs again (an engine or kit fix). Each
    evaluation is journaled with the evaluator's fingerprint (:func:`evaluator_record`). An
    organizer fault is journaled and, once every other team is done, raised as
    :class:`RoundFaulted`. ``evaluator`` is ``official.official_evaluate`` (tests pass a fake with
    its signature)."""

    journal_path = Path(journal)
    if evaluator is not official_evaluate and is_tournament_journal(journal_path):
        raise EvaluationRefused(  # before the journal is so much as read
            "a substitute evaluator serves tests and the rehearsal only, never the tournament "
            "journal"
        )
    out_root = Path(out_root)
    records = journal_module.read(journal_path)
    moved = a1_code_problems(records, journal_path=journal_path)
    if moved:  # after A1, never evaluated by another evaluator or pipeline than A1's (N5)
        raise EvaluationRefused("A1 does not hold: " + "; ".join(moved))
    reads = _store_id(Path(store_root))  # never skipped (gaps fix round 4, R3)
    if reads is None:
        raise EvaluationRefused(
            f"the store root {store_root} holds no readable store manifest: the official "
            "evaluation reads the IS mount A1's chain binds (data/top40v9/mounts/is-<id>)"
        )
    stale = mount_problems(records, {str(store_root): reads}, journal_path=journal_path)
    if stale:  # ... nor on another IS mount than the chain's (R-DATA-AMEND, fix round 3 N1)
        raise EvaluationRefused("; ".join(stale))
    opened = rounds.round_opened(records, round_id)
    if opened is None:
        raise EvaluationRefused(f"round {round_id} was never opened")
    order = [team for team in opened.get("order", ()) if team in submissions]
    strangers = sorted(set(submissions) - set(order))
    if strangers:
        raise EvaluationRefused(f"{strangers} are not teams of round {round_id}")
    if rerun_reason is not None and (not isinstance(rerun_reason, str) or not rerun_reason.strip()):
        raise EvaluationRefused("a re-run needs its reason")
    for team in order:
        submission = submissions[team]
        if submission.team != team:
            raise EvaluationRefused(f"the submission filed under {team} is {submission.team}'s")
        if submission.trial_count is None:
            raise EvaluationRefused(
                f"{team}'s submission has no witnessed trial count: the IS DSR needs it"
            )
        _check_candidate(submission.candidate_dir, submission.candidate_sha, team)
    cpus = tuple(policy.host.organizer_cpus) if cpus is None else tuple(cpus)

    results: dict[str, OfficialResult] = {}
    faults: dict[str, OrganizerFault] = {}
    timings: dict[str, tuple[float, int]] = {}
    round_dir = out_root / round_id
    with _evaluation_lock(out_root), _private_tmp(out_root / TMP) as private:
        swept = _sweep(round_dir, private)
        if swept:
            _incident(
                journal_path,
                round_id,
                None,
                "evaluation_leftovers",
                "an earlier evaluation left files behind (killed?); swept before this one",
                swept=swept,
            )
        for team in order:
            submission = submissions[team]
            out_dir = _next_attempt(round_dir / team)
            attempt = int(ATTEMPT.fullmatch(out_dir.name).group(1))  # type: ignore[union-attr]
            started = clock()
            before = environment()  # the bytes this run uses: the same before, after and loaded
            with broker.record_requests() as requests:
                try:
                    result = evaluator(
                        submission.candidate_dir,
                        stage=STAGE,
                        store_root=Path(store_root),
                        out_dir=out_dir,
                        freeze_record=None,
                        team=team,
                        trial_count=submission.trial_count,
                        cpus=cpus,
                        integrity_mode=INTEGRITY_MODE,
                    )
                except OrganizerFault as fault:
                    faults[team] = fault
                    _incident(
                        journal_path,
                        round_id,
                        team,
                        "organizer_fault",
                        fault.reason,
                        stage=fault.stage.value,
                        attempt=attempt,
                        stderr=_clip(fault.stderr),
                        candidate_sha=submission.candidate_sha,
                    )
                    continue
            seconds = max(0.0, clock() - started)
            after = environment()
            changed = sorted(
                key
                for key in after
                if len({str(before[key]), str(after[key]), str(LOADED_ENVIRONMENT[key])}) > 1
            )
            if changed:  # the run used no one evaluator: journaled, and never current
                _incident(
                    journal_path,
                    round_id,
                    team,
                    "evaluator_changed",
                    f"{', '.join(changed)} changed during the evaluation (or since this process "
                    "loaded it): re-evaluate every team",
                    attempt=attempt,
                )
            results[team] = result
            _journal_run(
                journal_path,
                round_id,
                team,
                submission,
                result,
                out_dir=out_dir,
                attempt=attempt,
                seconds=seconds,
                requests=requests,
                rerun_reason=rerun_reason,
                final=final,
                evaluator=evaluator_record(after, result, changed=bool(changed)),
            )
    # the cost of the round's latest evaluations, the earlier runs of a partial re-run included
    for record in journal_module.read(journal_path):
        payload = record.payload
        if record.event_type == OFFICIAL_EVALUATED and payload.get("round_id") == round_id:
            timings[str(payload["team"])] = (float(payload["seconds"]), int(payload["decisions"]))
    cost = cost_report(timings, policy=policy)
    if timings:
        _write_json(round_dir / COST, cost.as_dict())
    if cost.escalate:
        _incident(
            journal_path,
            round_id,
            None,
            "integrity_cost",
            (
                f"the median official wall time per decision is "
                f"{cost.median_seconds_per_decision:.3g} s, above "
                f"{cost.threshold_seconds:g} s: raise the schedule with the user at C1 (no check "
                "is cut)"
            ),
            cost=cost.as_dict(),
        )
    if faults:
        raise RoundFaulted(faults, results)
    return results


def cost_report(timings: Mapping[str, tuple[float, int]], *, policy: Policy = POLICY) -> CostReport:
    """The cost of a round's evaluations: ``timings`` maps each team to its evaluation's wall
    seconds and the decisions its workers ran."""

    per = {team: seconds / count for team, (seconds, count) in timings.items() if count > 0}
    threshold = float(policy.official.max_median_decision_seconds)
    field = len(policy.teams)
    if not per:
        return CostReport({}, None, None, None, field, threshold, False)
    median = statistics.median(per.values())
    decisions = statistics.median(count for _, count in timings.values() if count > 0)
    projected = median * decisions * field
    return CostReport(
        per, median, float(decisions), projected, field, threshold, median > threshold
    )


# --------------------------------------------------------------------------------------------------
# the journal's view of an evaluated round


def round_results(journal_path: Path, round_id: str) -> dict[str, Evaluated]:
    """Each team's latest official evaluation of ``round_id``, rebuilt from its artifacts and
    verified against the journal: the scorecard's sha256 is the one journaled, and every artifact's
    sha256 is the one the scorecard records."""

    latest: dict[str, Mapping[str, Any]] = {}
    for record in journal_module.read(journal_path):
        payload = record.payload
        if record.event_type == OFFICIAL_EVALUATED and payload.get("round_id") == round_id:
            latest[str(payload["team"])] = payload
    return {
        team: Evaluated(
            team,
            load_result(
                Path(str(payload["out_dir"])), scorecard_sha256=payload["scorecard_sha256"]
            ),
            payload,
        )
        for team, payload in sorted(latest.items())
    }


@dataclasses.dataclass(frozen=True)
class CurrentRound:
    """A round ready to be ranked, reviewed, published or decided on (rulings R-RANK-COMPLETE,
    R-EVALUATOR-FINGERPRINT): every team with a counted submission holds a current official
    evaluation of exactly that candidate, all by one evaluator. ``unscored`` names every other
    team and why; ``faults`` lists each team's organizer-fault incidents of the round, every one
    of them repaired since (an evaluation is newer); ``fingerprint`` is the round's evaluator
    fingerprint and ``store_id`` the IS mount its runs read."""

    round_id: str
    final: bool
    results: Mapping[str, Evaluated]
    unscored: Mapping[str, str]
    faults: Mapping[str, tuple[Mapping[str, Any], ...]]
    fingerprint: str | None
    store_id: str | None

    def official(self) -> dict[str, OfficialResult]:
        return {team: item.result for team, item in self.results.items()}


def current_results(
    journal_path: Path, round_id: str, *, final: bool, live: bool = True
) -> CurrentRound:
    """The round's current official results, or :class:`EvaluationRefused` naming every reason it
    is not ready -- never a ranking around a team:

    - a team with a counted submission (``counted_candidates``) and no official evaluation;
    - a team whose latest ``organizer_fault`` incident is newer than its latest evaluation (a
      re-run that faulted keeps nothing stale: repair and run it again);
    - a team whose latest evaluation is of another candidate than the one counted;
    - an evaluation made with another ``final`` than the one given (review M1);
    - evaluations by different evaluators (different fingerprints: code, libraries, interpreter,
      policy or IS mount): after an engine or kit fix every team runs again (spec §7). A
      same-code partial re-run is the same fingerprint and stays legal;
    - an evaluation whose evaluator changed during the run;
    - with ``live`` (ruling R-FINGERPRINT-LIVE): an evaluator on disk -- or loaded by this
      process -- that is not the one the round was evaluated with ("code changed since
      evaluation: re-evaluate every team"); after A1, an evaluator or decision pipeline that
      is not A1's (:func:`a1_code_problems`); and once a data or policy amendment rebound A1's
      IS mount, an evaluation on another mount than the chain's ("data amended: re-evaluate
      every team", :func:`mount_problems`; ruling R-DATA-AMEND).

    ``final`` decides who is unscored (an earlier round's submission stands in the final round)."""

    records = journal_module.read(journal_path)
    counted, unscored = counted_candidates(records, round_id, final=final)
    latest: dict[str, tuple[int, Mapping[str, Any]]] = {}
    faults: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for index, record in enumerate(records):
        payload = record.payload
        if payload.get("round_id") != round_id:
            continue
        team = payload.get("team")
        if record.event_type == OFFICIAL_EVALUATED:
            latest[str(team)] = (index, payload)
        elif record.event_type == journal_module.INCIDENT and payload.get("kind") == (
            "organizer_fault"
        ):
            faults.setdefault(str(team), []).append((index, payload))
    problems: list[str] = []
    for team, (_, candidate) in sorted(counted.items()):
        found = latest.get(team)
        last_fault = faults.get(team, [(-1, {})])[-1][0]
        if found is None:
            why = " after an organizer fault" if team in faults else ""
            problems.append(f"{team} has no official evaluation{why}: evaluate it")
        elif last_fault > found[0]:
            problems.append(
                f"{team}'s latest evaluation faulted (organizer) after its last result: repair "
                "and evaluate it again"
            )
        elif found[1].get("candidate_sha") != candidate:
            problems.append(f"{team}'s evaluation is not of its counted candidate {candidate[:12]}")
        elif found[1].get("final") is not final:
            problems.append(
                f"{team} was evaluated with final={found[1].get('final')!r}, not final={final}"
            )
    for team in sorted(set(latest) - set(counted)):
        problems.append(f"{team} has an evaluation but no counted submission with final={final}")
    prints: dict[str, list[str]] = {}
    for team in sorted(set(latest) & set(counted)):
        evaluator = latest[team][1].get("evaluator") or {}
        prints.setdefault(str(evaluator.get("fingerprint")), []).append(team)
        if evaluator.get("changed_during_run"):
            problems.append(f"{team}'s evaluator changed during its run: re-evaluate every team")
    if len(prints) > 1:
        groups = {fp[:12]: teams for fp, teams in sorted(prints.items())}
        problems.append(
            f"the latest evaluations are by different evaluators ({groups}): after an engine, "
            "kit, policy or mount change every team is evaluated again"
        )
    if not problems and live and counted:
        problems += _live_problems(latest[min(counted)][1].get("evaluator") or {})
    if live:  # after A1, never read for a decision by other code than A1's (Task 32 N5)
        problems += [
            f"A1 does not hold: {problem}"
            for problem in a1_code_problems(records, journal_path=journal_path)
        ]
        # ... nor on other data than A1's chain binds now (R-DATA-AMEND, fix round 3 N1)
        problems += mount_problems(
            records,
            {
                team: (latest[team][1].get("evaluator") or {}).get("store_id")
                for team in sorted(set(latest) & set(counted))
            },
            journal_path=journal_path,
        )
    if problems:
        raise EvaluationRefused(f"round {round_id} is not ready: " + "; ".join(problems))
    results = {
        team: Evaluated(
            team,
            load_result(
                Path(str(latest[team][1]["out_dir"])),
                scorecard_sha256=latest[team][1]["scorecard_sha256"],
            ),
            latest[team][1],
        )
        for team in sorted(counted)
    }
    evaluators = [item.payload.get("evaluator") or {} for item in results.values()]
    return CurrentRound(
        round_id=round_id,
        final=final,
        results=results,
        unscored=dict(sorted(unscored.items())),
        faults={team: tuple(p for _, p in items) for team, items in sorted(faults.items())},
        fingerprint=evaluators[0].get("fingerprint") if evaluators else None,
        store_id=evaluators[0].get("store_id") if evaluators else None,
    )


def _live_problems(recorded: Mapping[str, object]) -> list[str]:
    """Why the evaluator now -- on disk, and as this process loaded it -- is not ``recorded``."""

    now = {**environment(), "policy_sha256": policy_sha256()}
    loaded = {**LOADED_ENVIRONMENT, "policy_sha256": policy_sha256()}
    keys = ("code_sha256", "uv_lock_sha256", "python", "policy_sha256")
    differ = sorted(k for k in keys if recorded.get(k) != now[k] or recorded.get(k) != loaded[k])
    if not differ:
        return []
    return [f"code changed since evaluation: re-evaluate every team ({', '.join(differ)})"]


def closure_fingerprint(
    roots: Sequence[str],
    src: Path = kit_build.SRC_ROOT,
    *,
    extra: Sequence[str] = (),
    as_loaded: bool = False,
) -> str:
    """sha256 over the sources of ``roots``' import closure within the package
    (``kit_build.closure``, which always adds the SDK) and the modules ``extra``, each as
    ``name\\0<sha256>``: of its file's bytes on disk now, or -- ``as_loaded`` -- of what this
    process loaded (``loaded.module_digest``; a module not imported yet counts as on disk)."""

    on_disk, as_imported = closure_fingerprints(roots, src, extra=extra)
    return as_imported if as_loaded else on_disk


def closure_fingerprints(
    roots: Sequence[str], src: Path = kit_build.SRC_ROOT, *, extra: Sequence[str] = ()
) -> tuple[str, str]:
    """:func:`closure_fingerprint` on disk and as loaded, from one walk of the closure."""

    src = Path(src)
    disk, imported = hashlib.sha256(), hashlib.sha256()
    for name in sorted({*kit_build.closure(tuple(roots), src=src), *extra}):
        path = _module_path(name, src)
        if path is None:
            continue  # ``from module import attribute``: no file of its own
        sha = _file_sha256(path)
        disk.update(f"{name}\0{sha}\n".encode())
        imported.update(f"{name}\0{loaded.module_digest(name) or sha}\n".encode())
    return disk.hexdigest(), imported.hexdigest()


def code_fingerprint(src: Path = kit_build.SRC_ROOT) -> str:
    """sha256 over the v9 sources an official evaluation runs, on disk now: every module of
    ``official``'s import closure within the package (the SDK, which every worker gets a copy of,
    included) and this module, ``evaluate.py`` (how the run is set up: the integrity mode, the
    trial count, the CPUs), each by its file's bytes."""

    return closure_fingerprint((OFFICIAL_MODULE,), src, extra=(EVALUATE_MODULE,))


def uv_lock_sha256(src: Path = kit_build.SRC_ROOT) -> str | None:
    """The sha256 of ``uv.lock`` beside ``src`` (the library versions), ``None`` without one."""

    lock = Path(src).parent / UV_LOCK
    return _file_sha256(lock) if lock.is_file() else None


def environment(src: Path = kit_build.SRC_ROOT) -> dict[str, object]:
    """The evaluator as it is on disk now (ruling R-FINGERPRINT-LIVE): the code fingerprint, the
    sha256 of ``uv.lock`` (``None`` without one) and the interpreter's version."""

    return {
        "code_sha256": code_fingerprint(src),
        "uv_lock_sha256": uv_lock_sha256(src),
        "python": sys.version,
    }


def _loaded_environment() -> dict[str, object]:
    """The evaluator this process loaded (re-review N7): each module's source as it was imported
    (``loaded.module_digest``: exact under the import guard), ``uv.lock`` and the interpreter."""

    code = closure_fingerprint((OFFICIAL_MODULE,), extra=(EVALUATE_MODULE,), as_loaded=True)
    return {"code_sha256": code, "uv_lock_sha256": uv_lock_sha256(), "python": sys.version}


def evaluator_record(
    env: Mapping[str, object], result: OfficialResult, *, changed: bool = False
) -> dict[str, object]:
    """The evaluator a result came from (rulings R-EVALUATOR-FINGERPRINT, R-FINGERPRINT-LIVE):
    ``env`` (``environment()``, read before and after the run), the policy and the IS mount its
    scorecard records, whether the environment changed during the run, and their joint
    ``fingerprint``."""

    card = _scorecard(result)
    store = card.get("store") if isinstance(card.get("store"), Mapping) else {}
    record = {
        "code_sha256": env.get("code_sha256"),
        "uv_lock_sha256": env.get("uv_lock_sha256"),
        "python": env.get("python"),
        "policy_sha256": card.get("policy_sha256"),
        "store_id": store.get("id") if isinstance(store, Mapping) else None,
        "changed_during_run": bool(changed),
    }
    body = json.dumps(record, sort_keys=True, separators=(",", ":"))
    return {**record, "fingerprint": hashlib.sha256(body.encode()).hexdigest()}


def a1_code_problems(
    records: Sequence[journal.Record],
    src: Path = kit_build.SRC_ROOT,
    *,
    journal_path: Path | None = None,
) -> list[str]:
    """How the code that runs now differs from what A1 bound (empty: it does not, or there is no
    A1 yet): the evaluator (``environment``: code, ``uv.lock``, interpreter) against the journaled
    ``activated_a1``'s ``evaluator``, and the decision pipeline (``rank.pipeline``) against its
    ``pipeline_fingerprint`` -- as A1's amendments leave them (ruling R-A1-AMENDMENT, gap G6): the
    latest ``amendment`` of kind ``a1_rebind`` wins, each read in journal order and checked
    (:func:`_a1_chain`: after A1 and before any A2, the user's approval before it, chained to the
    link before, its record the very file it journaled and binding what its payload says, and --
    given ``journal_path`` -- its signature under the journal's key). Defence in depth (Task 32
    re-review N5): evaluation and ranking compare these themselves, from the journal, so an edit
    to the activation checker cannot hide an edit to the code it checks. The one helper both
    call."""

    bound = [(i, r.payload) for i, r in enumerate(records) if r.event_type == "activated_a1"]
    if not bound:
        return []
    a1_index, payload = bound[-1]
    head, problems, _ = _a1_chain(records, a1_index, payload, journal_path)
    then = dict(head.get("evaluator") or {})  # type: ignore[call-overload]
    now = environment(Path(src))
    moved = [
        key for key in ("code_sha256", "uv_lock_sha256", "python") if then.get(key) != now[key]
    ]
    if moved:
        problems.append(f"the evaluator is not the one A1 bound ({', '.join(moved)} moved)")
    from crypto_trade.tournament.v9 import rank  # rank imports this module

    try:
        pipeline = rank.pipeline(Path(src))["fingerprint"]
    except rank.RankError as error:
        problems.append(f"the decision pipeline cannot be fingerprinted: {error}")
    else:
        if pipeline != head.get("pipeline_fingerprint"):
            problems.append("the decision pipeline is not the one A1 bound")
    return problems


A1_REBIND = "a1_rebind"  # activation_check.A1_REBIND: an amendment of A1 (R-A1-AMENDMENT)


def _is_approval(record: journal.Record) -> bool:
    """The user's approval of an amendment: ``user_decision`` ``{"action": "amend", "reason":
    <non-empty text>}`` (``activation_check.is_approval``, read here from the journal alone)."""

    decision = record.payload.get("decision")
    return (
        record.event_type == journal.USER_DECISION
        and isinstance(decision, Mapping)
        and decision.get("action") == "amend"
        and isinstance(decision.get("reason"), str)
        and bool(decision["reason"].strip())
    )


def _a1_chain(
    records: Sequence[journal.Record],
    a1_index: int,
    a1: Mapping[str, object],
    journal_path: Path | None,
) -> tuple[Mapping[str, object], list[str], list[object]]:
    """The evaluator and pipeline fingerprint A1 and its amendments bind -- the latest link's --,
    every problem of the chain, read in journal order (the first problem ends the walk: a broken
    link binds nothing after it), and the IS mounts the chain bound in turn: A1's, then each data
    or policy amendment's (R-POLICY-AMEND-DATA, R-DATA-AMEND) -- the last is the one it binds
    now."""

    head: Mapping[str, object] = a1
    mounts: list[object] = [a1.get("mount_id")]
    previous, previous_index = a1.get("record_sha256"), a1_index
    a2 = [i for i, r in enumerate(records) if r.event_type == "activated_a2"]
    key: bytes | None = None
    number = 0
    for index, record in enumerate(records):
        payload = record.payload
        if record.event_type != journal.AMENDMENT or payload.get("kind") != A1_REBIND:
            continue
        number += 1
        where = f"A1's amendment {number}"
        # the user's decisions that take an action, between the previous link and this one: the
        # last of them must be the approval it names (a later cancel or hold withdraws it)
        actions = [
            records[i]
            for i in range(previous_index + 1, index)
            if records[i].event_type == journal.USER_DECISION
            and "action" in (records[i].payload.get("decision") or {})
        ]
        if index < a1_index or (a2 and index > a2[0]):
            return head, [f"{where} is not between A1 and A2: it amends nothing"], mounts
        if payload.get("previous_sha256") != previous:
            return head, [f"{where} does not chain to the link before it"], mounts
        if (
            not actions
            or not _is_approval(actions[-1])
            or (payload.get("approval_sha256") != actions[-1].record_sha256)
        ):
            return (
                head,
                [f"{where} has no approval of the user's, as their latest word, before it"],
                mounts,
            )
        path = Path(str(payload.get("record")))
        try:
            data = path.read_bytes()
            signed = json.loads(data)["record"]
            body = signed["bindings"]
            named = (signed["previous_sha256"], signed["approval"]["record_sha256"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            return head, [f"{where}'s record {path} cannot be read: {error}"], mounts
        if _sha256(data) != payload.get("record_sha256"):
            return head, [f"{where}'s record {path} is not the file it journaled"], mounts
        if (
            body.get("evaluator") != payload.get("evaluator")
            or dict(body.get("pipeline") or {}).get("fingerprint")
            != payload.get("pipeline_fingerprint")
            or named != (payload.get("previous_sha256"), payload.get("approval_sha256"))
            or body.get("mount_id") != payload.get("mount_id")
        ):
            return head, [f"{where}'s record does not bind what its journal payload says"], mounts
        if journal_path is not None:  # its signature, under the journal's own key
            from crypto_trade.tournament.v9 import activation_check  # it imports this module

            try:
                key = key or activation_check.resolve_key(Path(journal_path))
                activation_check.read_amendment(path, key)
            except activation_check.ActivationError as error:
                return head, [f"{where}'s signature does not verify: {error}"], mounts
        head, previous, previous_index = payload, payload.get("record_sha256"), index
        if payload.get("mount_id") is not None:  # a data or policy amendment rebound the data
            mounts.append(payload["mount_id"])
    return head, [], mounts


def a1_mounts(
    records: Sequence[journal.Record], *, journal_path: Path | None = None
) -> tuple[str | None, str | None]:
    """``(A1's own IS mount, the mount A1's chain binds now)``, both ``None`` before A1. They
    differ once a data or policy amendment rebound the data (R-DATA-AMEND, R-POLICY-AMEND-DATA):
    every evaluation on another mount than the chain's is then stale (:func:`mount_problems`).
    A chain that does not verify binds nothing past its first broken link
    (:func:`a1_code_problems` names it)."""

    bound = [(i, r.payload) for i, r in enumerate(records) if r.event_type == "activated_a1"]
    if not bound:
        return None, None
    a1_index, payload = bound[-1]
    _, _, mounts = _a1_chain(records, a1_index, payload, journal_path)
    original, current = (None if mount is None else str(mount) for mount in (mounts[0], mounts[-1]))
    return original, current


def mount_problems(
    records: Sequence[journal.Record],
    store_ids: Mapping[str, object],
    *,
    journal_path: Path | None = None,
) -> list[str]:
    """Ruling R-DATA-AMEND (gaps fix round 3, N1; round 4, R2): after A1, every evaluation --
    ``store_ids`` maps what was evaluated (a team, a ranking) to the IS mount its run read --
    must be on the mount A1's chain binds **now**, whatever A1's own mount was: a chain that
    rebinds the data and later rebinds it back (A -> B -> A) leaves the B results stale too. Empty
    only before A1. Once the chain has rebound the data the problem says "data amended:
    re-evaluate every team"; before, "not on A1's IS mount"."""

    bound = [(i, r.payload) for i, r in enumerate(records) if r.event_type == "activated_a1"]
    if not bound:
        return []
    a1_index, payload = bound[-1]
    _, _, mounts = _a1_chain(records, a1_index, payload, journal_path)
    current = None if mounts[-1] is None else str(mounts[-1])
    why = (
        "data amended: re-evaluate every team"
        if len(mounts) > 1
        else "not on A1's IS mount: re-evaluate every team on it"
    )
    return [
        f"{name} was evaluated on IS mount {str(store)[:12]}, not the one A1's chain binds now "
        f"({str(current)[:12]}): {why}"
        for name, store in sorted(store_ids.items())
        if store != current
    ]


def _store_id(store_root: Path) -> str | None:
    """The id of the frozen store at ``store_root`` (its manifest's), or ``None`` when none reads
    there (``evaluate_round`` refuses it)."""

    from crypto_trade.tournament.v9 import store as frozen  # the module, beside a name ``store``

    try:
        _, found = frozen.read_manifest(Path(store_root))
    except (frozen.GenerationError, OSError, ValueError):
        return None
    return str(found)


def is_tournament_journal(path: Path) -> bool:
    """Whether ``path`` is the tournament journal (``probes.JOURNAL``, read at call time) through
    any alias -- a hard link, a symlink, a relative path, a bind mount: the same
    ``(st_dev, st_ino)`` (as ``round.py`` decides it; its helper is private, so this is the public
    one). A path that does not exist is compared by its real path."""

    try:
        first, second = os.stat(path), os.stat(probes.JOURNAL)
    except OSError:
        return os.path.realpath(path) == os.path.realpath(probes.JOURNAL)
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def load_result(out_dir: Path, *, scorecard_sha256: object = None) -> OfficialResult:
    """The ``OfficialResult`` an official run published as ``out_dir``. The scorecard must hash to
    ``scorecard_sha256`` when one is given, and every artifact to the sha256 it records."""

    out_dir = Path(out_dir)
    path = out_dir / SCORECARD
    data = path.read_bytes()
    if scorecard_sha256 is not None and _sha256(data) != scorecard_sha256:
        raise EvaluationError(f"{path} is not the scorecard the journal recorded")
    card = json.loads(data.decode("utf-8"))
    artifacts: dict[str, str] = {}
    for name in ARTIFACTS:
        target = out_dir / name
        if name != SCORECARD:
            expected = (card.get("artifacts") or {}).get(name, {}).get("sha256")
            if expected is None or _file_sha256(target) != expected:
                raise EvaluationError(f"{target} is not the artifact its scorecard recorded")
        artifacts[name] = str(target)
    integrity = card["integrity"]
    cpu = integrity.get("cpu_seconds_max")
    report = IntegrityReport(
        passed=bool(integrity["passed"]),
        source_findings=tuple(Finding(**item) for item in integrity["source_findings"]),
        invalid_weeks=tuple(integrity["invalid_weeks"]),
        checks=tuple(CheckReport(**item) for item in integrity["checks"]),
        cpu_seconds_max=math.nan if cpu is None else float(cpu),
        detail=str(integrity["detail"]),
    )
    score = card.get("score")
    return OfficialResult(
        stage=Stage(card["stage"]),
        candidate_sha=card["candidate_sha"],
        stream_sha=card["stream_sha"],
        summary_1x=dict(card["summary_1x"]),
        summary_2x=dict(card["summary_2x"]),
        score=None if score is None else Score(**score),
        integrity=report,
        artifacts=artifacts,
    )


def daily_returns(result: OfficialResult, multiplier: float) -> pd.Series:
    """The official run's daily returns at ``multiplier``, from its ``daily_<m>x.csv``, indexed by
    tz-aware UTC day. Parsed round-trip: the CSV holds each float's shortest repr, and pandas'
    default float reader can move its last bit (polish item 25), so the series read is exactly the
    one the run wrote."""

    path = Path(result.artifacts[f"daily_{float(multiplier):g}x.csv"])
    frame = pd.read_csv(path, float_precision="round_trip")
    index = pd.DatetimeIndex(pd.to_datetime(frame["day"], utc=True), name="day").as_unit("us")
    return pd.Series(frame["return"].to_numpy(dtype=float), index=index, name="return")


def book_stream(result: OfficialResult) -> BookStream:
    """The official run's published books (its ``books.parquet``: the stage weeks)."""

    return BookStream.from_frame(pd.read_parquet(result.artifacts["books.parquet"]))


def integrity_failures(result: OfficialResult) -> list[str]:
    """The names of what failed in ``result``'s integrity: ``source_review``, ``invalid_weeks``
    and every failed check, in that order (empty when it passed)."""

    failed = []
    findings = list(result.integrity.source_findings)
    if any(f.kind == UNPARSEABLE for f in findings) or not source_review.passed(findings):
        failed.append("source_review")
    if result.integrity.invalid_weeks:
        failed.append("invalid_weeks")
    failed += [check.name for check in result.integrity.checks if not check.passed]
    if result.twin is not None and not result.twin.passed:
        failed.append("sealed_twin")
    return failed


# --------------------------------------------------------------------------------------------------
# helpers


def _journal_run(
    journal_path: Path,
    round_id: str,
    team: str,
    submission: Submission,
    result: OfficialResult,
    *,
    out_dir: Path,
    attempt: int,
    seconds: float,
    requests: broker.RequestRecord,
    rerun_reason: str | None,
    final: bool,
    evaluator: Mapping[str, object],
) -> None:
    scorecard = Path(result.artifacts[SCORECARD])
    decisions = requests.decisions
    score = None if result.score is None else result.score.as_dict()
    journal_module.append(
        journal_path,
        OFFICIAL_EVALUATED,
        {
            "round_id": round_id,
            "team": team,
            "stage": result.stage.value,
            "attempt": attempt,
            "out_dir": str(out_dir),
            "candidate_sha": result.candidate_sha,
            "stream_sha": result.stream_sha,
            "scorecard_sha256": _file_sha256(scorecard),
            "submission": submission.as_dict(),
            "score": score,
            "seconds": seconds,
            "decisions": decisions,
            "seconds_per_decision": seconds / decisions if decisions else None,
            "data_read": requests.as_dict(),
            "durability_warning": result.durability_warning,
            "rerun_reason": rerun_reason,
            "final": bool(final),
            "evaluator": dict(evaluator),
        },
    )
    passed = bool(result.integrity.passed) and (result.twin is None or result.twin.passed)
    journal_module.append(
        journal_path,
        INTEGRITY_CHECKED,
        {
            "round_id": round_id,
            "team": team,
            "attempt": attempt,
            "source": "official",
            "mode": INTEGRITY_MODE,
            "passed": passed,
            # integrity reports strategy-linked failures only; organizer faults are exceptions
            "attribution": None if passed else "strategy",
            "failed": integrity_failures(result),
            "cpu_seconds_max": _finite_or_none(result.integrity.cpu_seconds_max),
            "detail": _clip(result.integrity.detail),
        },
    )
    if result.durability_warning is not None:
        _incident(
            journal_path,
            round_id,
            team,
            "durability_warning",
            result.durability_warning,
            attempt=attempt,
        )


def _incident(
    journal_path: Path,
    round_id: str,
    team: str | None,
    kind: str,
    detail: str,
    **extra: object,
) -> None:
    payload: dict[str, object] = {"round_id": round_id, "kind": kind, "detail": _clip(detail)}
    if team is not None:
        payload["team"] = team
    payload.update(extra)
    journal_module.append(journal_path, journal_module.INCIDENT, payload)


def _earlier_rounds(records: Sequence[journal.Record], round_id: str) -> list[str]:
    """The rounds opened before ``round_id``, in journal order."""

    seen: list[str] = []
    for record in records:
        if record.event_type != "round_opened":
            continue
        name = str(record.payload.get("round_id"))
        if name == round_id:
            return seen
        if name not in seen:
            seen.append(name)
    return seen


def _counted_receipt(
    records: Sequence[journal.Record], round_id: str, team: str, candidate: str
) -> str | None:
    """The receipt digest of the counted ``submission_received`` that names ``candidate``."""

    found = None
    for record in rounds.round_records(records, round_id):
        payload = record.payload
        if (
            record.event_type == "submission_received"
            and payload.get("team") == team
            and payload.get("counts")
            and payload.get("candidate_sha") == candidate
        ):
            found = payload.get("receipt_sha256")
    return found if isinstance(found, str) else None


def _check_candidate(directory: Path, candidate: str, team: str) -> None:
    path = Path(directory) / kit.STRATEGY
    try:
        data = path.read_bytes()
    except OSError as error:
        raise EvaluationRefused(f"{team}'s candidate {path} cannot be read: {error}") from None
    if _sha256(data) != candidate:
        raise EvaluationRefused(
            f"{team}'s candidate copy {path} does not hash to the submitted {candidate[:12]}"
        )


def _next_attempt(team_dir: Path) -> Path:
    """A fresh ``attempt-NN`` under ``team_dir``, one past every attempt there, created empty so
    its number is never reused -- not even after a run that faulted and published nothing (the
    official evaluator takes an empty ``out_dir`` and renames its run over it)."""

    team_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    numbers = [
        int(match.group(1))
        for entry in team_dir.iterdir()
        if (match := ATTEMPT.fullmatch(entry.name)) is not None
    ]
    attempt = team_dir / f"attempt-{max(numbers, default=0) + 1:02d}"
    attempt.mkdir(mode=0o700)
    return attempt


@contextlib.contextmanager
def _evaluation_lock(out_root: Path) -> Iterator[None]:
    out_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(out_root / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EvaluationRefused(
                f"another official evaluation holds {out_root / LOCK}"
            ) from None
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _private_tmp(directory: Path) -> Iterator[Path]:
    """Every temporary directory made inside the block (``tempfile``'s default directory) lands
    in ``directory``, the organizer's own: a killed run's leftovers are then exactly what the
    next run sweeps. Restored on exit."""

    with contextlib.suppress(FileExistsError):  # not a directory (a dangling link): refused below
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise EvaluationRefused(f"{directory} must be the organizer's own directory, mode 0700")
    previous = tempfile.tempdir
    tempfile.tempdir = str(directory)
    try:
        yield directory
    finally:
        tempfile.tempdir = previous


def _sweep(round_dir: Path, private: Path) -> list[str]:
    """Remove what a killed evaluation left: the staging directories beside the attempts and
    everything in the private temporary directory. Returns what was removed (names only)."""

    removed: list[str] = []
    for entry in sorted(private.iterdir()):
        _remove(entry)
        removed.append(f"{TMP}/{entry.name}")
    if round_dir.is_dir():
        for team_dir in sorted(round_dir.iterdir()):
            if not team_dir.is_dir() or team_dir.is_symlink():
                continue
            for entry in sorted(team_dir.iterdir()):
                if STAGING.fullmatch(entry.name):
                    _remove(entry)
                    removed.append(f"{team_dir.name}/{entry.name}")
    return removed


def _remove(path: Path) -> None:
    """Remove ``path``, a frozen (0555) tree included."""

    def writable_retry(function: Callable[..., object], name: str, error: BaseException) -> None:
        if isinstance(error, FileNotFoundError):
            return
        for target in (os.path.dirname(name), name):
            with contextlib.suppress(OSError):
                os.chmod(target, stat.S_IRWXU)
        function(name)

    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, onexc=writable_retry)
    else:
        path.unlink(missing_ok=True)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.part")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: object) -> None:
    body = json.dumps(value, allow_nan=False, sort_keys=True, indent=2) + "\n"
    _write_private(path, body.encode())


def _finite_or_none(value: float) -> float | None:
    return value if math.isfinite(value) else None


def _clip(text: object) -> str:
    return rounds._clip(text, MAX_DETAIL_CHARS)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scorecard(result: OfficialResult) -> dict[str, Any]:
    try:
        card = json.loads(Path(result.artifacts[SCORECARD]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError):
        return {}
    return card if isinstance(card, dict) else {}


def _module_path(name: str, src: Path) -> Path | None:
    parts = name.split(".")
    single = src.joinpath(*parts[:-1], parts[-1] + ".py")
    if single.is_file():
        return single
    package = src.joinpath(*parts, "__init__.py")
    return package if package.is_file() else None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


LOADED_ENVIRONMENT: dict[str, object] = _loaded_environment()
"""The evaluator this process loaded (:func:`_loaded_environment`, read once, at import): an
evaluation, and every check of a round, also compares with it -- a change on disk after this
process loaded its code is a change too."""

__all__ = [
    "COST",
    "INTEGRITY_CHECKED",
    "LOADED_ENVIRONMENT",
    "OFFICIAL_EVALUATED",
    "CostReport",
    "CurrentRound",
    "Evaluated",
    "EvaluationError",
    "EvaluationRefused",
    "HarvestError",
    "RoundFaulted",
    "Submission",
    "a1_code_problems",
    "a1_mounts",
    "book_stream",
    "code_fingerprint",
    "cost_report",
    "closure_fingerprint",
    "closure_fingerprints",
    "counted_candidates",
    "current_results",
    "daily_returns",
    "environment",
    "evaluate_round",
    "evaluator_record",
    "harvest",
    "is_tournament_journal",
    "integrity_failures",
    "ledger_disclosure",
    "load_result",
    "mount_problems",
    "round_results",
    "round_submissions",
    "uv_lock_sha256",
    "witnessed_trials",
]
