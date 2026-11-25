"""The user's word over the finals (rulings R-POINT-OF-NO-RETURN, R-CANCEL-FINAL and
R-POINT-OF-NO-RETURN-ENFORCED; Task 33, Task 38). Organizer-only.

One reading of the journal's ``user_decision`` records, shared by the read-only status
(``scripts/top40v8_status.py``, which advises: stop and tell the user) and by the steps that can
never be undone, which refuse on it (:func:`finals_problem`): the sealed batch
(``sealed.run_sealed_batch``, before ``sealed_observed``), the release (``sealed.release``) and
the launch record (``desk.launch.launch``) -- and the catch-up (``catchup.run_catchup``), which
spends official runs on the user's desks. The deploy, which writes a desk and launches nothing,
refuses on the user's stops alone (:func:`stop_problem`: a hold in force, a cancel of the
tournament). Before this helper existed only the status read the user's word there, so a hold or
a cancel stopped the advice and never the batch.

**The stops** (:func:`stops`): the latest of each kind wins. A ``hold`` is in force until a later
``resume`` (before A1, a later green light lifts it too: the user's newest word); a round's pause
until its un-pause; a cancel stands -- a cancel of the tournament is final (R-CANCEL-FINAL).

**What each finals step stands on** (:data:`STANDS_ON`): the user's answer it rests on -- the
freeze (C3) for the sealed batch and the release, the desks (C4) for the catch-up and C5, the go
(C5) for the deploy and the launch record. Any later decision that takes an action withdraws it
(:func:`withdrawal`) -- a cancel of any scope, an approval of an amendment of A1 (never honoured
after A2), an extension of the rounds, any other word -- except a hold and a resume: a hold is a
stop of its own (:func:`stops`), and a resume lifts a hold only, never a withdrawal. The way on is
the user's new answer to that step's checkpoint, journaled verbatim.

:func:`finals_problem` is the guard: why a step must not run on the user's word now -- a cancel of
the tournament, a hold in force, or a withdrawal -- or ``None``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence

from crypto_trade.tournament.v8 import activation_check, journal

ACTIVATE = activation_check.ACTIVATE_ACTION
CANCEL = activation_check.CANCEL_ACTION
TOURNAMENT = activation_check.TOURNAMENT_SCOPE
HOLD, RESUME, FREEZE, LAUNCH = "hold", "resume", "freeze", "launch"
PAUSE, UNPAUSE = "pause_round", "unpause_round"  # round.PAUSE, round.UNPAUSE

C3_ANSWER = '{"action": "freeze"}'
C4_ANSWER = '{"desks": {"desk-1": "team-NN", "desk-2": "team-NN", "desk-3": "team-NN"}}'
C5_ANSWER = '{"action": "launch", "launch": "<the launch Monday>"}'

IRREVERSIBLE = {
    "holdout": "the sealed holdout batch",
    "release": "the release",
    "launch-record": "the launch",
}
"""The finals steps that can never be undone, by the status's stage name."""


def _is_freeze(decision: Mapping) -> bool:
    return decision.get("action") == FREEZE


def _is_desks(decision: Mapping) -> bool:
    return isinstance(decision.get("desks"), Mapping)


def _is_go(decision: Mapping) -> bool:
    return decision.get("action") == LAUNCH


Answer = Callable[[Mapping], bool]

STANDS_ON: Mapping[str, tuple[Answer, str, Answer, str]] = {
    "holdout": (_is_freeze, "C3", _is_freeze, C3_ANSWER),
    "release": (_is_freeze, "C3", _is_freeze, C3_ANSWER),
    "c4-desks": (_is_freeze, "C4", _is_desks, C4_ANSWER),
    "catch-up": (_is_desks, "C4", _is_desks, C4_ANSWER),
    "c5-launch": (_is_desks, "C5", _is_go, C5_ANSWER),
    "deploy": (_is_go, "C5", _is_go, C5_ANSWER),
    "launch-record": (_is_go, "C5", _is_go, C5_ANSWER),
}
"""Each finals step: the user's answer it stands on, and the checkpoint whose new answer is the
way on after a withdrawal (with that answer's test and shape) -- never a resume."""


@dataclasses.dataclass(frozen=True)
class Stops:
    """The user's stops in force, each by the index of its record: a cancel of the tournament,
    a global hold, each round's pause, each round's cancel."""

    cancelled: int | None
    hold: int | None
    paused: Mapping[str, int]
    cancelled_rounds: Mapping[str, int]


@dataclasses.dataclass(frozen=True)
class Withdrawal:
    """The latest decision of the user's that withdrew a finals step's answer: its index, the
    checkpoint whose new answer is the way on (and that answer's shape), and why, in words."""

    index: int
    checkpoint: str
    shape: str
    reason: str


def decisions(records: Sequence[journal.Record], start: int = 0) -> list[tuple[int, Mapping]]:
    """``(index, decision)`` of every ``user_decision`` from ``start`` on, in journal order."""

    found = []
    for index in range(max(0, start), len(records)):
        record = records[index]
        if record.event_type == journal.USER_DECISION:
            decision = record.payload.get("decision")
            if isinstance(decision, Mapping):
                found.append((index, decision))
    return found


def seq(records: Sequence[journal.Record], index: int) -> str:
    return f"#{records[index].sequence}"


def stops(records: Sequence[journal.Record]) -> Stops:
    """The user's stops in force: the latest of each kind wins (a resume lifts a hold, and so does
    a green light given before A1 -- the user's newest word; an un-pause lifts a round's pause; a
    cancel stands)."""

    a1 = next(
        (index for index, record in enumerate(records) if record.event_type == "activated_a1"), -1
    )
    cancelled: int | None = None
    hold: int | None = None
    paused: dict[str, int] = {}
    cancelled_rounds: dict[str, int] = {}
    for index, decision in decisions(records):
        action = decision.get("action")
        if action == CANCEL:
            scope = decision.get("scope")
            if scope == TOURNAMENT:
                cancelled = index
            elif isinstance(scope, str):
                cancelled_rounds[scope] = index
        elif action == HOLD:
            hold = index
        elif action == RESUME or (action == ACTIVATE and (a1 < 0 or index < a1)):
            hold = None
        elif action == PAUSE:
            paused[str(decision.get("round_id"))] = index
        elif action == UNPAUSE:
            paused.pop(str(decision.get("round_id")), None)
    return Stops(cancelled, hold, paused, cancelled_rounds)


def withdrawal(records: Sequence[journal.Record], step: str) -> Withdrawal | None:
    """The user's latest word that withdrew the answer ``step`` stands on (:data:`STANDS_ON`),
    or ``None`` -- also for a step that stands on no answer of the user's. Every decision that
    takes an action after the latest standing answer withdraws it, except a hold and a resume
    and a new answer to the step's checkpoint."""

    spec = STANDS_ON.get(step)
    if spec is None:
        return None
    stands, checkpoint, answers, shape = spec
    stood = max((i for i, d in decisions(records) if stands(d)), default=-1)
    if stood < 0:
        # A missing answer is checked by the step's own prerequisites; earlier checkpoints
        # cannot withdraw an answer that was never given.
        return None
    withdrawals = [
        i
        for i in range(stood + 1, len(records))
        if activation_check.is_action(records[i])
        and records[i].payload["decision"]["action"] not in (HOLD, RESUME)
        and not answers(records[i].payload["decision"])
    ]
    if not withdrawals:
        return None
    latest = withdrawals[-1]
    decision = records[latest].payload["decision"]
    said = f"the user's word {seq(records, latest)}"
    if activation_check.is_approval(records[latest]):
        reason = (
            f"{said} approves an amendment of A1, which can no longer be honoured: A2 is "
            "journaled (amend before A2, or not at all)"
        )
    elif decision["action"] == CANCEL:
        reason = (
            f"{said} is a cancel (scope {decision.get('scope')!r}), which stands: a resume never "
            "lifts a cancel (R-CANCEL-FINAL)"
        )
    else:
        reason = f"{said} is {decision['action']!r}: it withdraws the go-ahead this step stood on"
    return Withdrawal(latest, checkpoint, shape, reason)


def stop_problem(records: Sequence[journal.Record]) -> str | None:
    """The user's stop in force over every finals step -- a cancel of the tournament (final) or a
    hold not yet lifted by a resume -- or ``None``. What a step that stands on no single answer
    of the user's (the deploy, which writes a desk and launches nothing) refuses on."""

    found = stops(records)
    if found.cancelled is not None:
        return (
            f"the user cancelled the tournament ({seq(records, found.cancelled)}): final "
            "(R-CANCEL-FINAL) -- nothing more runs on this journal"
        )
    if found.hold is not None:
        return (
            f"the user's hold ({seq(records, found.hold)}) is in force: launch nothing new until "
            "their resume, journaled verbatim"
        )
    return None


def finals_problem(records: Sequence[journal.Record], step: str) -> str | None:
    """Why the finals step ``step`` (a key of :data:`STANDS_ON`) must not run on the user's word
    now -- ``None`` when nothing stands in its way: the user cancelled the tournament (final), a
    hold of theirs is in force (until a resume), or a later word withdrew the answer the step
    stands on (:func:`withdrawal`; the way on is their new answer to its checkpoint, never a
    resume). The status advises on exactly this; the irreversible steps refuse on it."""

    if step not in STANDS_ON:
        raise ValueError(f"{step!r} is not a finals step: {sorted(STANDS_ON)}")
    stopped = stop_problem(records)
    if stopped is not None:
        return stopped
    withdrawn = withdrawal(records, step)
    if withdrawn is not None:
        return (
            f"{withdrawn.reason}; the way on is their new {withdrawn.checkpoint} answer, never a "
            "resume (R-POINT-OF-NO-RETURN)"
        )
    return None


__all__ = [
    "C3_ANSWER",
    "C4_ANSWER",
    "C5_ANSWER",
    "IRREVERSIBLE",
    "STANDS_ON",
    "Stops",
    "Withdrawal",
    "decisions",
    "finals_problem",
    "seq",
    "stop_problem",
    "stops",
    "withdrawal",
]
