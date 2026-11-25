"""The V8 organizer journal is evidence, not a log.

Ported from ``tests/tournament/test_v6_journal.py`` @ 0490bfd7, with the V8 vocabulary, the
verbatim ``user_decision`` rule, and the rules ``read`` now re-applies to every record however it
was written.

Every organizer operation -- activation, rounds and segments, submissions, the sealed read, the
user's decisions -- is recorded before the thing it authorises happens, and the chain makes an
edit, a reorder or a removal detectable. The round runner rebuilds its state from this file.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import journal

# The closed V8 vocabulary, written out rather than imported: a test that compared the module's set
# with itself could not notice a name being added or dropped.
V8_EVENTS = frozenset(
    {
        # Activation, rehearsal, spikes.
        "activated_a1",
        "activated_a2",
        "rehearsal_started",
        "rehearsal_completed",
        "spike_receipt",
        # Rounds and segments.
        "round_opened",
        "segment_probed",
        "segment_launched",
        "segment_ended",
        "agent_handoff",
        "credit_granted",
        "infrastructure_fault",
        "incident",
        "repair_granted",
        # Theses and uniqueness.
        "thesis_registered",
        "registry_frozen",
        "collision_resolved",
        "directive_issued",
        "near_duplicate",
        # Submissions and results.
        "submission_received",
        "official_evaluated",
        "integrity_checked",
        "critic_reviewed",
        "scorecards_published",
        "leaderboard_published",
        "round_closed",
        "is_ranked",
        # The user.
        "user_decision",
        "rounds_extended",
        # Finals.
        "field_frozen",
        "sealed_observed",
        "release_published",
        "catchup_verdict",
        "desk_deployed",
        "launch",
        # Amendments.
        "amendment",
    }
)

DECISION: dict[str, object] = {
    "quote": "Go with team-03, team-07 and team-09 -- and keep the ensemble.",
    "decision": {"checkpoint": "C5", "desks": ["team-03", "team-07", "team-09"]},
}


def _payload(event: str) -> dict[str, object]:
    """A payload every rule accepts for ``event``."""

    if event == "user_decision":
        return dict(DECISION)
    if event == "incident":
        return {"kind": "witness_findings", "team_id": "team-01"}
    return {"team_id": "team-01"}


@pytest.fixture(name="path")
def _path(tmp_path: Path) -> Path:
    return journal.initialize(tmp_path / "organizer-journal.jsonl")


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _rechained(raw: dict[str, object], **changes: object) -> dict[str, object]:
    """``raw`` with ``changes`` applied and a digest recomputed to vouch for the result.

    Computed here rather than by the module: anyone holding the file can do exactly this, so the
    digest alone cannot keep such a record out -- only the checks ``read`` re-applies can.
    """

    body = {key: value for key, value in {**raw, **changes}.items() if key != "record_sha256"}
    return {**body, "record_sha256": hashlib.sha256(_canonical(body).encode()).hexdigest()}


def _forge(path: Path, event: str, payload: dict[str, object]) -> None:
    """Append a record by hand with a correct chain, bypassing ``append`` and its refusals (a
    genesis with its own anchor and mark, as anyone holding the file can write one)."""

    lines = [line for line in path.read_text().splitlines() if line.strip()]
    anchor = "ab" * 32
    body = {
        "schema_version": "top40-v8-journal-v1",
        "sequence": len(lines),
        "event_type": event,
        "payload": payload,
        "previous_sha256": json.loads(lines[-1])["record_sha256"]
        if lines
        else journal.genesis_previous(anchor),
        **({} if lines else {"anchor": anchor}),
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_canonical(_rechained(body)) + "\n")


# -- the chain ------------------------------------------------------------------------------------


def test_a_fresh_journal_is_empty_and_starts_from_genesis(tmp_path: Path) -> None:
    path = journal.initialize(tmp_path / "private" / "organizer-journal.jsonl")
    assert path.is_file()
    assert journal.read(path) == []
    assert journal.head(path) == journal.GENESIS
    assert journal.verify(path) is None


def test_initialize_refuses_to_overwrite(path: Path) -> None:
    """Silently truncating a journal would destroy the only record of what happened."""

    journal.append(path, "round_opened", {"round_id": "R1"})
    before = path.read_bytes()
    with pytest.raises(journal.JournalError, match="already exists"):
        journal.initialize(path)
    assert path.read_bytes() == before


def test_records_chain_to_their_predecessor(path: Path) -> None:
    first = journal.append(path, "round_opened", {"round_id": "R1"})
    second = journal.append(path, "segment_launched", {"round_id": "R1", "team_id": "team-01"})
    assert (first.sequence, second.sequence) == (0, 1)
    # the genesis carries its anchor and chains to its mark (R-GENESIS-MARK); no later record does
    assert len(first.anchor) == 2 * journal.ANCHOR_BYTES and second.anchor is None
    assert first.previous_sha256 == journal.genesis_previous(first.anchor) != journal.GENESIS
    assert second.previous_sha256 == first.record_sha256
    assert journal.head(path) == second.record_sha256


def test_every_line_carries_the_v8_schema_version(path: Path) -> None:
    journal.append(path, "round_opened", {"round_id": "R1"})
    assert journal.SCHEMA_VERSION == "top40-v8-journal-v1"
    assert json.loads(path.read_text())["schema_version"] == "top40-v8-journal-v1"


def test_the_digest_is_sha256_of_the_canonical_record(path: Path) -> None:
    """Pinned independently of the module, so an auditor can re-derive every digest by hand."""

    record = journal.append(path, "round_opened", {"round_id": "R1", "salt_sha256": "ab" * 32})
    body = {
        "schema_version": "top40-v8-journal-v1",
        "sequence": 0,
        "event_type": "round_opened",
        "payload": {"round_id": "R1", "salt_sha256": "ab" * 32},
        # the genesis: its own anchor, covered by the digest, and its mark (R-GENESIS-MARK)
        "previous_sha256": hashlib.sha256(
            b"top40-v8-genesis\0" + bytes.fromhex(record.anchor)
        ).hexdigest(),
        "anchor": record.anchor,
    }
    assert record.record_sha256 == hashlib.sha256(_canonical(body).encode()).hexdigest()


def test_append_returns_exactly_the_record_read_returns(path: Path) -> None:
    """The record a caller acts on is the record on disk: tuples come back as lists, keys as str."""

    record = journal.append(path, "is_ranked", {"order": ("team-03", "team-07"), "tiers": {1: "A"}})
    assert record == journal.read(path)[-1]
    assert record.payload == {"order": ["team-03", "team-07"], "tiers": {"1": "A"}}


def test_a_payload_with_integer_keys_still_verifies(path: Path) -> None:
    """V6 hashed the caller's payload but verified the decoded one, and integer keys sort apart
    from their strings: ranks 1..11 keyed by int wrote a record that failed its own verification,
    after which every append was refused for good. Measured against V6 @ 0490bfd7."""

    ranks = {rank: f"team-{rank:02d}" for rank in range(1, 12)}
    journal.append(path, "is_ranked", {"ranks": ranks})
    journal.verify(path)
    journal.append(path, "round_closed", {"round_id": "R1"})
    assert journal.read(path)[0].payload["ranks"]["10"] == "team-10"


# -- tamper detection -----------------------------------------------------------------------------


def test_an_edited_record_breaks_the_chain(path: Path) -> None:
    journal.append(path, "submission_received", {"team_id": "team-01"})
    journal.append(path, "official_evaluated", {"team_id": "team-01"})
    lines = path.read_text().splitlines()
    tampered = json.loads(lines[0])
    tampered["payload"]["team_id"] = "team-02"
    lines[0] = _canonical(tampered)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(journal.JournalError, match="tampered digest"):
        journal.verify(path)


def test_a_removed_record_breaks_the_chain(path: Path) -> None:
    journal.append(path, "submission_received", {"team_id": "team-01"})
    journal.append(path, "official_evaluated", {"team_id": "team-01"})
    journal.append(path, "sealed_observed", {"team_id": "team-01"})
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    with pytest.raises(journal.JournalError, match="out of order"):
        journal.verify(path)


def test_a_reordered_journal_is_rejected(path: Path) -> None:
    journal.append(path, "submission_received", {"team_id": "team-01"})
    journal.append(path, "official_evaluated", {"team_id": "team-01"})
    lines = path.read_text().splitlines()
    path.write_text("\n".join(reversed(lines)) + "\n")
    with pytest.raises(journal.JournalError):
        journal.verify(path)


def test_appending_verifies_the_chain_first(path: Path) -> None:
    """Appending onto a broken chain would bury the evidence of whatever broke it."""

    journal.append(path, "submission_received", {"team_id": "team-01"})
    path.write_text(path.read_text().replace('"team-01"', '"team-09"'))
    tampered = path.read_bytes()
    with pytest.raises(journal.JournalError, match="tampered digest"):
        journal.append(path, "official_evaluated", {"team_id": "team-01"})
    assert path.read_bytes() == tampered


def test_a_key_the_digest_does_not_cover_is_rejected(path: Path) -> None:
    """V6 ignored unknown keys, so a line could carry content that no digest vouched for."""

    journal.append(path, "user_decision", dict(DECISION))
    line = json.loads(path.read_text())
    line["approved_by"] = "the user"
    path.write_text(_canonical(line) + "\n")
    with pytest.raises(journal.JournalError, match="malformed"):
        journal.verify(path)


def _line(raw: object) -> bytes:
    return (_canonical(raw) + "\n").encode()


MALFORMATIONS: dict[str, Callable[[dict[str, object]], bytes]] = {
    "not-json": lambda raw: b"{not json\n",
    "not-an-object": lambda raw: _line([raw]),
    "missing-key": lambda raw: _line({k: v for k, v in raw.items() if k != "payload"}),
    "sequence-not-an-integer": lambda raw: _line({**raw, "sequence": "zero"}),
    # Re-chained, so the digest vouches for it: Python counts a ``bool`` as an ``int`` and
    # ``false`` as 0, so a forged ``"sequence": false`` passes the order check and only the type
    # check is left.
    "sequence-a-forged-boolean": lambda raw: _line(_rechained(raw, sequence=False)),
    "payload-not-an-object": lambda raw: _line({**raw, "payload": None}),
    "digest-not-a-string": lambda raw: _line({**raw, "record_sha256": None}),
    "other-schema-version": lambda raw: _line({**raw, "schema_version": "top40-v6-journal-v1"}),
    "not-utf8": lambda raw: b"\xff\xfe" + _line(raw),
    "no-final-newline": lambda raw: _line(raw)[:-1],
    # ``json`` writes NaN as the bare token ``NaN``, which is not JSON; re-chained so the digest
    # vouches for it and only strict parsing is left to refuse it.
    "payload-holds-nan": lambda raw: _line(_rechained(raw, payload={"sharpe": float("nan")})),
    # ``json`` reads ``1e999`` as infinity without ever calling ``parse_constant``. Made by text
    # substitution, because ``json`` cannot write the literal.
    "float-overflowing-to-infinity": lambda raw: _line(
        _rechained(raw, payload={"sharpe": 1.5})
    ).replace(b"1.5", b"1e999"),
    # Deeper than ``json`` can parse: its decoder raises ``RecursionError``, not ``ValueError``.
    "nested-too-deep": lambda raw: _line(_rechained(raw, payload={"deep": []})).replace(
        b'"deep":[]', b'"deep":' + b"[" * 100_000 + b"]" * 100_000
    ),
}


@pytest.mark.parametrize("corruption", sorted(MALFORMATIONS))
def test_a_malformed_journal_raises_journal_error_rather_than_crashing(
    path: Path, corruption: str
) -> None:
    """Whatever is wrong with the file, the answer is a ``JournalError``.

    A ``KeyError``, a ``UnicodeDecodeError`` or ``json``'s own ``ValueError`` or ``RecursionError``
    escaping ``read`` would crash a caller that handles a journal that does not verify -- the round
    runner, the status command -- instead of stopping it on the evidence.
    """

    journal.append(path, "round_opened", {"round_id": "R1"})
    raw = json.loads(path.read_text())
    path.write_bytes(MALFORMATIONS[corruption](raw))
    with pytest.raises(journal.JournalError):
        journal.verify(path)


@pytest.mark.parametrize("literal", ["1e999", "-1e999", "NaN", "Infinity", "-Infinity"])
def test_a_non_finite_literal_is_refused_at_parse_by_name(path: Path, literal: str) -> None:
    """Each non-finite literal is refused as the line is parsed, and the refusal names it.

    Two routes need two hooks. The bare tokens ``NaN``, ``Infinity`` and ``-Infinity`` reach
    ``parse_constant``. A literal too large for a double, such as ``1e999``, never does: it becomes
    an infinity inside ``float``, and the digest step then raised ``json``'s own ``ValueError``.
    ``parse_float`` catches that route.

    The message is what pins each hook. The digest-step backstop would also turn either case into a
    ``JournalError``, but one that names neither the literal nor strict parsing.
    """

    _forge(path, "official_evaluated", {"sharpe": 1.5})
    path.write_bytes(path.read_bytes().replace(b"1.5", literal.encode()))
    pattern = f"line 1 is not strict JSON: .*{re.escape(literal)}"
    with pytest.raises(journal.JournalError, match=pattern):
        journal.verify(path)


@pytest.mark.parametrize("failure", [ValueError, RecursionError])
def test_a_record_that_cannot_be_re_serialised_is_a_journal_error(
    path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    """Verifying a record re-serialises it, and whatever the encoder raises, ``read`` answers with
    a ``JournalError`` naming the line.

    A backstop, so it is simulated. No input is known to reach it once a line has parsed strictly:
    on this build the deepest nesting that parses also re-serialises. It is kept because the
    encoder's depth limit depends on the call stack it runs on, which a file cannot control.
    """

    journal.append(path, "round_opened", {"round_id": "R1"})

    def refuse(*args: object) -> str:
        raise failure("the encoder refused")

    monkeypatch.setattr(journal, "_digest", refuse)
    with pytest.raises(journal.JournalError, match="line 1"):
        journal.verify(path)


def test_a_journal_missing_its_final_newline_refuses_the_next_append(path: Path) -> None:
    """An editor that drops the final newline would make the next append glue two records into one
    line that no longer parses -- a journal broken by the act of extending it."""

    journal.append(path, "round_opened", {"round_id": "R1"})
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    stripped = path.read_bytes()
    with pytest.raises(journal.JournalError, match="newline"):
        journal.append(path, "round_closed", {"round_id": "R1"})
    assert path.read_bytes() == stripped


def test_a_missing_journal_is_an_error_rather_than_an_empty_history(tmp_path: Path) -> None:
    """'No events' and 'no journal' are different claims."""

    missing = tmp_path / "never-initialised.jsonl"
    for check in (journal.read, journal.verify, journal.head, journal.sealed_has_been_read):
        with pytest.raises(journal.JournalError, match="missing"):
            check(missing)


def test_a_missing_journal_is_still_an_error_rather_than_a_file_the_lock_creates(
    tmp_path: Path,
) -> None:
    """Taking the lock means opening the file, and opening in append mode would create it.

    Without the explicit check, ``append`` would silently manufacture the journal it was supposed to
    refuse -- turning "no journal" into "no events", which are different claims.
    """

    missing = tmp_path / "never-initialised.jsonl"
    with pytest.raises(journal.JournalError, match="missing"):
        journal.append(missing, "round_opened", {"round_id": "R1"})
    assert not missing.exists()


# -- the V8 vocabulary ----------------------------------------------------------------------------


def test_the_vocabulary_is_exactly_the_v8_set() -> None:
    assert journal.EVENT_TYPES == V8_EVENTS
    assert len(V8_EVENTS) == 36  # the existing vocabulary plus the runner's role handoff


@pytest.mark.parametrize("kind", [None, "", "   ", 7])
def test_an_incident_names_its_kind(path: Path, kind: object) -> None:
    payload = {"team_id": "team-01"} if kind is None else {"kind": kind}
    with pytest.raises(journal.JournalError, match="kind"):
        journal.append(path, journal.INCIDENT, payload)
    assert journal.read(path) == []


@pytest.mark.parametrize("event", sorted(V8_EVENTS))
def test_every_v8_event_appends(path: Path, event: str) -> None:
    record = journal.append(path, event, _payload(event))
    assert record.event_type == event
    assert [r.event_type for r in journal.read(path)] == [event]


@pytest.mark.parametrize(
    "event",
    [
        "quietly_promoted_a_finalist",
        "nominated",
        "tournament_activated",
        "trial_evaluator_fault",
        "Sealed_Observed",
        "",
    ],
)
def test_an_unknown_event_type_is_refused(path: Path, event: str) -> None:
    """Closed means closed: V6's names do not carry over, and a refusal writes nothing."""

    with pytest.raises(journal.JournalError, match="unknown event type"):
        journal.append(path, event, {})
    assert path.read_bytes() == b""


def test_a_payload_must_be_a_mapping(path: Path) -> None:
    """V6 passed the payload through ``dict()``, which quietly accepts a list of pairs."""

    with pytest.raises(journal.JournalError, match="mapping"):
        journal.append(path, "round_opened", [("round_id", "R1")])  # type: ignore[arg-type]
    assert path.read_bytes() == b""


@pytest.mark.parametrize(
    ("payload", "where"),
    [
        pytest.param({"sharpe": float("nan")}, "sharpe", id="nan"),
        pytest.param({"metrics": {"max_dd": float("inf")}}, "metrics.max_dd", id="nested-infinity"),
        pytest.param(
            {"folds": [0.4, {"sharpe": float("-inf")}]},
            "folds[1].sharpe",
            id="minus-infinity-in-a-list",
        ),
        # The path of a number under an empty key is "" -- which must still count as found.
        pytest.param({"": float("nan")}, "", id="nan-under-an-empty-key"),
    ],
)
def test_a_non_finite_number_is_refused_and_nothing_is_written(
    path: Path, payload: dict[str, object], where: str
) -> None:
    """Journal payloads are strict JSON (ruling R-JOURNAL-NAN).

    NaN and the infinities have no JSON spelling: ``json`` would write the bare tokens ``NaN`` and
    ``Infinity``, which strict readers refuse. A producer encodes an undefined number as null, and
    the refusal names where the offending number sits, so the producer can be found.
    """

    with pytest.raises(journal.JournalError, match=re.escape(f"at {where};")):
        journal.append(path, "official_evaluated", payload)
    assert path.read_bytes() == b""


def _cyclic() -> dict[str, object]:
    payload: dict[str, object] = {"round_id": "R1"}
    payload["self"] = payload
    return payload


def _nested(depth: int) -> list[object]:
    deep: list[object] = []
    for _ in range(depth):
        deep = [deep]
    return deep


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"members": {"BTCUSDT", "ETHUSDT"}}, id="set"),
        pytest.param({1: "team-01", "2": "team-02"}, id="mixed-key-types"),
        pytest.param(_cyclic(), id="reference-cycle"),
        pytest.param({"count": 10**5000}, id="integer-past-the-digit-limit"),
        pytest.param({"deep": _nested(100_000)}, id="nested-too-deep"),
    ],
)
def test_a_payload_json_cannot_write_is_refused_and_nothing_is_written(
    path: Path, payload: dict[str, object]
) -> None:
    """Strict JSON is one rule: a value ``json`` cannot write is refused by the journal.

    ``json`` may refuse with a ``TypeError`` (a set, keys of mixed types), a ``ValueError`` (a
    reference cycle, an integer past the digit limit) or a ``RecursionError`` (nesting past its
    depth limit). In every case the caller gets a ``JournalError`` and nothing is written.

    The cycle and the depth also pin the walk that looks for non-finite numbers. It visits each
    container once and does not recurse, so neither a cycle nor depth can stop it before ``json``
    has refused the payload.
    """

    with pytest.raises(journal.JournalError, match="not strict JSON"):
        journal.append(path, "round_opened", payload)
    assert path.read_bytes() == b""


def test_events_can_be_filtered_by_type(path: Path) -> None:
    journal.append(path, "round_opened", {"round_id": "R1"})
    journal.append(path, "submission_received", {"team_id": "team-01", "candidate": "a"})
    journal.append(path, "submission_received", {"team_id": "team-02", "candidate": "b"})
    received = list(journal.iter_events(path, "submission_received"))
    assert [record.payload["team_id"] for record in received] == ["team-01", "team-02"]


def test_iter_events_refuses_a_name_outside_the_vocabulary(path: Path) -> None:
    """A misspelt event would otherwise read as "this never happened" -- the quiet way for a resume
    or a gate to go wrong. Refused at the call, not on first iteration."""

    journal.append(path, "segment_ended", {"team_id": "team-01"})
    with pytest.raises(journal.JournalError, match="unknown event type"):
        journal.iter_events(path, "segment_end")


# -- the rules hold on the file, not only on the way in -------------------------------------------


def test_the_chain_is_not_a_signature(path: Path) -> None:
    """Anyone holding the file can chain a record by hand. Stated, so nobody relies on more: what
    stops a hand-written record is the rules ``read`` re-applies, below -- not the digests."""

    journal.append(path, "round_opened", {"round_id": "R1"})
    _forge(path, "round_closed", {"round_id": "R1"})
    assert [r.event_type for r in journal.read(path)] == ["round_opened", "round_closed"]


def test_a_hand_written_record_outside_the_vocabulary_fails_verification(path: Path) -> None:
    journal.append(path, "round_opened", {"round_id": "R1"})
    _forge(path, "quietly_promoted_a_finalist", {"team_id": "team-01"})
    with pytest.raises(journal.JournalError, match="line 2 .*unknown event type"):
        journal.verify(path)


def test_a_hand_written_late_amendment_fails_verification(path: Path) -> None:
    """The sealed door holds on the file, not only at ``append``."""

    journal.append(path, "amendment", {"amendment": "prospective", "affects": ["policy"]})
    journal.append(path, "sealed_observed", {"team_id": "team-01"})
    _forge(path, "amendment", {"amendment": "smuggled", "affects": ["policy"]})
    with pytest.raises(journal.JournalError, match="line 3 .*no amendment after the first sealed"):
        journal.verify(path)
    # Nothing can be appended on top of it either, which would bury the smuggled record.
    with pytest.raises(journal.JournalError):
        journal.append(path, "release_published", {"release": "release.json"})


def test_a_hand_written_user_decision_without_a_quote_fails_verification(path: Path) -> None:
    _forge(path, "user_decision", {"decision": {"checkpoint": "C5"}})
    with pytest.raises(journal.JournalError, match="line 1 .*'quote'"):
        journal.verify(path)


# -- the user's decisions, verbatim ---------------------------------------------------------------


def test_user_decision_is_recorded_verbatim(path: Path) -> None:
    """Stored exactly as given -- not stripped, not normalised, not re-encoded."""

    quote = '  ok -- go with team-03 + team-07,\n"pause" R3 — café \\ fine?  '
    decision = {"checkpoint": "C2", "action": "proceed", "pause": ["R3"]}
    journal.append(path, "user_decision", {"quote": quote, "decision": decision, "stage": "C2"})
    stored = journal.read(path)[-1].payload
    assert stored["quote"] == quote
    assert stored["decision"] == decision


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"decision": {"checkpoint": "C2"}}, id="no-quote"),
        pytest.param({"quote": "", "decision": {"checkpoint": "C2"}}, id="empty-quote"),
        pytest.param({"quote": " \n\t ", "decision": {"checkpoint": "C2"}}, id="blank-quote"),
        pytest.param({"quote": None, "decision": {"checkpoint": "C2"}}, id="null-quote"),
        pytest.param({"quote": 42, "decision": {"checkpoint": "C2"}}, id="number-quote"),
        pytest.param({"quote": ["go"], "decision": {"checkpoint": "C2"}}, id="list-quote"),
    ],
)
def test_user_decision_without_a_verbatim_quote_is_refused(
    path: Path, payload: dict[str, object]
) -> None:
    with pytest.raises(journal.JournalError, match="non-empty string 'quote'"):
        journal.append(path, "user_decision", payload)
    assert path.read_bytes() == b""


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"quote": "go"}, id="no-decision"),
        pytest.param({"quote": "go", "decision": "proceed"}, id="string-decision"),
        pytest.param({"quote": "go", "decision": None}, id="null-decision"),
        pytest.param({"quote": "go", "decision": ["proceed"]}, id="list-decision"),
    ],
)
def test_user_decision_without_a_decision_mapping_is_refused(
    path: Path, payload: dict[str, object]
) -> None:
    with pytest.raises(journal.JournalError, match="a 'decision' mapping"):
        journal.append(path, "user_decision", payload)
    assert path.read_bytes() == b""


# -- the sealed read is a one-way door ------------------------------------------------------------


def test_sealed_has_been_read_flips_on_the_first_sealed_observation(path: Path) -> None:
    assert journal.sealed_has_been_read(path) is False
    journal.append(path, "field_frozen", {"finalists": ["team-03", "team-07"]})
    assert journal.sealed_has_been_read(path) is False
    journal.append(path, "sealed_observed", {"team_id": "team-03"})
    assert journal.sealed_has_been_read(path) is True


def test_the_journal_refuses_an_amendment_after_the_first_sealed_read(path: Path) -> None:
    """The door cannot be walked around by calling ``append`` directly.

    A rule enforced only in the module that drives the sealed batch -- the one place that is
    supposed to obey it -- is a rule with a one-line way around it, and the record it would leave is
    indistinguishable from a legitimate one.
    """

    journal.append(path, "amendment", {"amendment": "prospective", "affects": ["policy"]})
    journal.append(path, "sealed_observed", {"team_id": "team-03"})

    with pytest.raises(journal.JournalError, match="no amendment after the first sealed read"):
        journal.append(path, "amendment", {"amendment": "smuggled", "affects": ["policy"]})

    assert len(list(journal.iter_events(path, "amendment"))) == 1
    # The door is on amendments, not on the journal: the finals and the user's decisions go on.
    journal.append(path, "release_published", {"release": "release.json"})
    journal.append(path, "user_decision", dict(DECISION))
    assert journal.read(path)[-1].event_type == "user_decision"


def test_the_refused_amendment_leaves_no_record(path: Path) -> None:
    """A refusal that still journalled would make the refusal itself look like an amendment."""

    journal.append(path, "sealed_observed", {"team_id": "team-03"})
    before = path.read_bytes()
    with pytest.raises(journal.JournalError):
        journal.append(path, "amendment", {"amendment": "too late", "affects": ["policy"]})
    assert path.read_bytes() == before


# -- the finals' milestones happen once (R-ONCE-ONLY-EVENTS, Task 32) ----------------------------

MILESTONES = (
    "activated_a1",
    "activated_a2",
    "field_frozen",
    "sealed_observed",
    "release_published",
    "launch",
)


def test_the_milestones_are_exactly_the_finals_six() -> None:
    assert journal.ONCE_ONLY == frozenset(MILESTONES)
    assert journal.ONCE_ONLY <= journal.EVENT_TYPES


@pytest.mark.parametrize("event", MILESTONES)
def test_a_second_milestone_is_refused_and_nothing_is_written(path: Path, event: str) -> None:
    journal.append(path, event, _payload(event))
    journal.append(path, "incident", _payload("incident"))  # anything in between
    before = path.read_bytes()
    with pytest.raises(journal.JournalError, match=f"{event} happens once"):
        journal.append(path, event, _payload(event))
    assert path.read_bytes() == before


@pytest.mark.parametrize("event", MILESTONES)
def test_a_hand_chained_second_milestone_fails_verification(path: Path, event: str) -> None:
    journal.append(path, event, _payload(event))
    _forge(path, event, {"forged": True})
    with pytest.raises(journal.JournalError, match=f"line 2 .*{event} happens once"):
        journal.verify(path)


def test_other_events_repeat_freely(path: Path) -> None:
    for _ in range(3):
        journal.append(path, "catchup_verdict", {"desk": "desk-1"})
        journal.append(path, "user_decision", dict(DECISION))
    assert len(journal.read(path)) == 6


# -- concurrent writers ---------------------------------------------------------------------------
#
# `append` is a read-verify-write cycle. Two writers that read the same chain compute the same
# `sequence` and the same `previous_sha256`, both write, and the chain forks into two records
# claiming one position and one parent -- after which every read raises, permanently, because the
# evidence of which came first is gone. The round runner fills three slots at once, every segment
# journals, and the organizer's own tools write the same file, so parallel appends are the ordinary
# operating condition of the tournament, not a rare interleaving.


def _hammer_journal(path: Path, writers: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Writers made to overlap: each holds the chain state it parsed for 50ms before writing.

    The slow parse is what makes this deterministic rather than a hopeful sleep. ``append`` parses
    the journal through ``_records`` while it holds the exclusive lock -- it cannot call the public
    ``read``, whose shared lock would wait on the append itself -- so ``_records`` is what is
    patched, and the delay lands *inside* whatever exclusion ``append`` holds. That is the point: a
    lock that did not span the read would not serialise these.
    """

    real_records = journal._records
    widened: list[int] = []

    def slow_records(resolved, data):  # type: ignore[no-untyped-def]
        records = real_records(resolved, data)
        threading.Event().wait(0.05)
        widened.append(1)
        return records

    monkeypatch.setattr(journal, "_records", slow_records)
    gate = threading.Barrier(writers)

    def write(index: int) -> None:
        gate.wait(timeout=10)
        journal.append(path, "segment_ended", {"team_id": f"team-{index:02d}"})

    threads = [threading.Thread(target=write, args=(index,)) for index in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # Patching a function ``append`` no longer calls would leave these tests green and toothless.
    assert len(widened) >= writers, "the slow parse never ran inside append"


def test_concurrent_threads_leave_a_chain_that_still_verifies(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three slots and the organizer, four appends, one verifiable chain."""

    _hammer_journal(path, 4, monkeypatch)
    monkeypatch.undo()

    records = journal.read(path)
    assert [record.event_type for record in records] == ["segment_ended"] * 4
    assert [record.sequence for record in records] == [0, 1, 2, 3]
    assert {record.payload["team_id"] for record in records} == {
        "team-00",
        "team-01",
        "team-02",
        "team-03",
    }


def test_concurrent_threads_do_not_fork_the_chain(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fork, stated directly: no two records may claim one position or one parent.

    `read` raising is the *symptom*; this is the corruption itself, so a future change that made
    `read` more forgiving could not quietly make this pass.
    """

    _hammer_journal(path, 2, monkeypatch)
    monkeypatch.undo()

    records = journal.read(path)
    assert len(records) == 2
    assert len({record.sequence for record in records}) == 2
    assert len({record.previous_sha256 for record in records}) == 2
    assert records[1].previous_sha256 == records[0].record_sha256


_CHILD = """
import sys, time
from crypto_trade.tournament.v8 import journal

path, start, team = sys.argv[1], float(sys.argv[2]), sys.argv[3]

# Widen the read-verify-write window exactly as the threaded reproducer does, so the two processes
# genuinely overlap rather than merely being launched together.
real_records = journal._records
def slow_records(resolved, data):
    records = real_records(resolved, data)
    time.sleep(0.05)
    print("widened", flush=True)
    return records
journal._records = slow_records

while time.time() < start:
    time.sleep(0.001)
journal.append(path, "submission_received", {"team_id": team})
"""


def test_two_separate_processes_do_not_fork_the_chain(path: Path) -> None:
    """Slots may be separate *processes*, and a threading lock would sail through the tests above.

    That is the fixture-blind mistake: a guard tested only along a dimension it happens to cover.
    `flock` is what makes this pass, and removing it fails this test while leaving every threaded
    one green.
    """

    script = textwrap.dedent(_CHILD)
    # Two seconds of head start: both children must be past their imports before the start time,
    # or they would not overlap at all and the test would pass without testing anything.
    start = time.time() + 2.0
    children = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", script, str(path), f"{start:.3f}", team],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for team in ("team-01", "team-02")
    ]
    for child in children:
        output, errors = child.communicate(timeout=60)
        assert child.returncode == 0, errors.decode()
        assert b"widened" in output, "the slow parse never ran inside the child's append"

    records = journal.read(path)
    assert [record.sequence for record in records] == [0, 1]
    assert {record.payload["team_id"] for record in records} == {"team-01", "team-02"}
    assert records[1].previous_sha256 == records[0].record_sha256


def test_a_reader_waits_for_an_append_in_progress(path: Path, tmp_path: Path) -> None:
    """Readers take a shared lock, so none ever sees a record half-written.

    Unlocked, a reader racing another process's append could see a partly written last line and
    report an intact journal as torn: review measured 2 false errors in about 26k reads. Here it is
    made deterministic. The test holds the writer's exclusive lock with half a record on disk; the
    reader must still be waiting 100ms later, and must return the whole record once the line is
    finished and the lock released.
    """

    template = journal.initialize(tmp_path / "template.jsonl")
    journal.append(template, "round_opened", {"round_id": "R1"})
    journal.append(template, "round_closed", {"round_id": "R1"})
    # the template's own genesis (its anchor is its own), then its next record, byte for byte
    first, line = template.read_bytes().splitlines(keepends=True)[:2]
    path.write_bytes(first)

    seen: list[list[journal.Record]] = []
    failures: list[journal.JournalError] = []

    def read_in_thread() -> None:
        try:
            seen.append(journal.read(path))
        except journal.JournalError as error:
            failures.append(error)

    with path.open("ab") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.write(line[: len(line) // 2])
        handle.flush()
        reader = threading.Thread(target=read_in_thread, daemon=True)
        reader.start()
        reader.join(timeout=0.1)
        assert reader.is_alive(), f"the reader did not wait for the writer: {failures or seen}"
        handle.write(line[len(line) // 2 :])
        handle.flush()
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    reader.join(timeout=10)

    assert not failures
    assert [record.event_type for record in seen[0]] == ["round_opened", "round_closed"]


# -- the anchor (Task 32 R2-1) ------------------------------------------------------------------


def test_two_journals_begun_alike_never_share_a_genesis(tmp_path: Path) -> None:
    """Every journal's genesis chains to fresh random bits: two journals that begin with the very
    same event have different genesis digests, so nothing bound to one is ever another's."""

    first, second = (journal.initialize(tmp_path / f"{name}.jsonl") for name in ("a", "b"))
    one = journal.append(first, "rehearsal_started", {"teams": ["canary-01"]})
    two = journal.append(second, "rehearsal_started", {"teams": ["canary-01"]})
    assert one.payload == two.payload and one.record_sha256 != two.record_sha256
    assert one.previous_sha256 != two.previous_sha256
    journal.verify(first)
    journal.verify(second)


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _write(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("".join(_canonical(record) + "\n" for record in records))


def _filled(path: Path, count: int = 5) -> list[dict[str, object]]:
    journal.append(path, "round_opened", {"round_id": "R1"})
    for index in range(count - 1):
        journal.append(path, "segment_launched", {"round_id": "R1", "segment_id": index})
    return _lines(path)


@pytest.mark.parametrize("cut", [1, 3])
def test_a_journal_cut_at_its_head_is_refused(path: Path, cut: int) -> None:
    """R-GENESIS-MARK: drop the first records and the journal no longer verifies -- as it stands,
    and even renumbered and digested again by hand: its new first record carries no anchor and
    chains to a real record, never to a genesis mark."""

    records = _filled(path)
    _write(path, records[cut:])
    with pytest.raises(journal.JournalError):
        journal.read(path)
    renumbered: list[dict[str, object]] = []
    for index, record in enumerate(records[cut:]):
        previous = record["previous_sha256"] if index == 0 else renumbered[-1]["record_sha256"]
        renumbered.append(_rechained(record, sequence=index, previous_sha256=previous))
    _write(path, renumbered)
    with pytest.raises(journal.JournalError, match="carries no anchor of 64 hex digits"):
        journal.read(path)
    # an anchor forged onto it: the new first record still chains to a real record, not its mark
    renumbered[0] = _rechained(renumbered[0], anchor="cd" * 32)
    for index in range(1, len(renumbered)):
        previous = renumbered[index - 1]["record_sha256"]
        renumbered[index] = _rechained(renumbered[index], previous_sha256=previous)
    _write(path, renumbered)
    with pytest.raises(journal.JournalError, match="does not chain to its own anchor's mark"):
        journal.read(path)


@pytest.mark.parametrize("anchor", [None, "", "z" * 64, "0" * 63, "A" * 64])
def test_a_first_record_without_a_genesis_anchor_is_refused(path: Path, anchor) -> None:
    body = {
        "schema_version": "top40-v8-journal-v1",
        "sequence": 0,
        "event_type": "round_opened",
        "payload": {"round_id": "R1"},
        "previous_sha256": "0" * 64,  # the old zero head
        **({} if anchor is None else {"anchor": anchor}),
    }
    path.write_text(_canonical(_rechained(body)) + "\n")
    with pytest.raises(journal.JournalError, match="carries no anchor of 64 hex digits"):
        journal.read(path)


def test_an_anchor_on_a_later_record_is_refused(path: Path) -> None:
    records = _filled(path, 3)
    records[1] = _rechained(records[1], anchor="cd" * 32)
    records[2] = _rechained(records[2], previous_sha256=records[1]["record_sha256"])
    _write(path, records)
    with pytest.raises(journal.JournalError, match="line 2 carries an anchor"):
        journal.read(path)
