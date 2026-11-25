"""Task 38: the user's word over the finals, one helper (R-POINT-OF-NO-RETURN-ENFORCED).

``user_word`` is the one reading of the user's decisions that the status advises on and the sealed
batch, the release and the launch refuse on (their real-path tests: ``test_v8_sealed``,
``test_v8_launch``). These tests pin the reading itself and that the status uses it."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import decide, journal, user_word
from crypto_trade.tournament.v8 import round as rounds

ROOT = Path(__file__).resolve().parents[2]


def _journal(tmp_path: Path, *decisions: dict) -> list[journal.Record]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "journal.jsonl"
    journal.initialize(path)
    journal.append(path, "activated_a1", {"kind": "A1"})
    for decision in decisions:
        journal.append(path, journal.USER_DECISION, {"quote": "w", "decision": decision})
    return journal.read(path)


def test_the_vocabulary_is_the_decision_vocabularys() -> None:
    assert (user_word.HOLD, user_word.RESUME, user_word.CANCEL) == (
        decide.HOLD,
        decide.RESUME,
        decide.CANCEL,
    )
    assert (user_word.FREEZE, user_word.LAUNCH, user_word.ACTIVATE) == (
        decide.FREEZE,
        decide.LAUNCH,
        decide.ACTIVATE,
    )
    assert user_word.TOURNAMENT == decide.TOURNAMENT
    assert (user_word.PAUSE, user_word.UNPAUSE) == (rounds.PAUSE, rounds.UNPAUSE)


def test_the_status_reads_the_users_word_through_the_library() -> None:
    spec = importlib.util.spec_from_file_location(
        "t38_status_cli", ROOT / "scripts" / "top40v8_status.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["t38_status_cli"] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop("t38_status_cli", None)
    assert module.STANDS_ON is user_word.STANDS_ON
    assert module.IRREVERSIBLE is user_word.IRREVERSIBLE
    assert module.Stops is user_word.Stops


FREEZE = {"action": "freeze"}


@pytest.mark.parametrize(
    ("decisions", "found"),
    [
        ((FREEZE,), None),
        ((FREEZE, {"action": "hold"}), "hold (#"),
        ((FREEZE, {"action": "hold"}, {"action": "resume"}), None),
        (({"action": "hold"}, FREEZE), "hold (#"),  # a later answer never lifts a hold
        ((FREEZE, {"action": "cancel", "scope": "tournament"}), "cancelled the tournament"),
        (({"action": "cancel", "scope": "tournament"}, FREEZE), "cancelled the tournament"),
        ((FREEZE, {"action": "cancel", "scope": "r2"}, {"action": "resume"}), "never a resume"),
        ((FREEZE, {"action": "amend", "reason": "fix"}), "approves an amendment of A1"),
        ((FREEZE, {"action": "proceed", "round_id": "r2"}), "'proceed'"),
        ((FREEZE, {"action": "proceed", "round_id": "r2"}, FREEZE), None),
        ((FREEZE, {"desks": {"desk-1": "team-01"}}), None),  # an answer of C4 takes no action
    ],
)
def test_finals_problem_reads_the_stops_and_the_withdrawals(tmp_path, decisions, found) -> None:
    records = _journal(tmp_path, *decisions)
    problem = user_word.finals_problem(records, "holdout")
    if found is None:
        assert problem is None
    else:
        assert problem is not None and found in problem


def test_finals_problem_names_only_finals_steps(tmp_path) -> None:
    records = _journal(tmp_path, FREEZE)
    with pytest.raises(ValueError, match="not a finals step"):
        user_word.finals_problem(records, "round-open")


@pytest.mark.parametrize("step", ["catch-up", "c5-launch", "deploy", "launch-record"])
def test_a_missing_answer_has_not_been_withdrawn_and_stops_still_apply(tmp_path, step) -> None:
    records = _journal(tmp_path / "missing", FREEZE)
    assert user_word.withdrawal(records, step) is None
    assert user_word.finals_problem(records, step) is None
    held = _journal(tmp_path / "held", FREEZE, {"action": "hold"})
    assert "hold (#" in user_word.finals_problem(held, step)
    cancelled = _journal(
        tmp_path / "cancelled", FREEZE, {"action": "cancel", "scope": "tournament"}
    )
    assert "cancelled the tournament" in user_word.finals_problem(cancelled, step)


def test_stop_problem_is_the_stops_alone(tmp_path) -> None:
    """What the deploy refuses on: a hold until a resume, a cancel of the tournament for good --
    and no withdrawal (the deploy stands on no single answer of the user's)."""

    assert user_word.stop_problem(_journal(tmp_path / "a", FREEZE)) is None
    assert user_word.stop_problem(_journal(tmp_path / "b", {"action": "proceed"})) is None
    held = _journal(tmp_path / "c", FREEZE, {"action": "hold"})
    assert "hold (#" in user_word.stop_problem(held)
    lifted = _journal(tmp_path / "d", {"action": "hold"}, {"action": "resume"})
    assert user_word.stop_problem(lifted) is None
    cancelled = _journal(tmp_path / "e", {"action": "cancel", "scope": "tournament"})
    assert "cancelled the tournament" in user_word.stop_problem(cancelled)
