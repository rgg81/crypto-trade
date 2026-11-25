"""The V8 trial ledger and its organizer-side witness.

Every evaluation a team runs with the kit writes a hash-chained ``begin`` record -- fsynced before
any data is opened -- and an ``end`` record after it. The engine asks for the ``LedgerTicket`` that
only ``Ledger.begin`` mints, which guards the kit's own code paths against skipping the begin. A
host-side witness copies the records to organizer storage every 60 s and flags any change to what
it has seen; its count of begins -- every evaluation, orphans included -- is a lower bound that
feeds the reported deflated Sharpe. The host service enforces registered trial and byte quotas.

Ported in spirit from ``tests/tournament/test_v6_research_ledger.py`` and
``tests/tournament/test_v8_journal.py``: the chain, strict JSON, the shared-lock reader and the
two-process writer test follow the journal's.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import dataclasses
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import pickle
import re
import socket
import subprocess
import sys
import textwrap
import threading
import time
import tracemalloc
import types
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import jail, ledger
from crypto_trade.tournament.v8.ledger import (
    Ledger,
    LedgerError,
    LedgerRecord,
    LedgerSummary,
    LedgerTicket,
    WitnessReport,
    witness,
)

SCHEMA = "top40-v8-trial-ledger-v1"
GENESIS = "0" * 64
KIT_SHA = hashlib.sha256(b"kit").hexdigest()
POLICY_SHA = hashlib.sha256(b"policy").hexdigest()
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _begin(book: Ledger, candidate: str = "alpha", *, label: str | None = None) -> LedgerTicket:
    return book.begin(
        candidate_sha=_sha(candidate),
        strategy_relpath="strategy/strategy.py",
        window="is",
        kit_sha=KIT_SHA,
        policy_sha=POLICY_SHA,
        mount_id="is-fixture",
        label=label,
    )


def _end(book: Ledger, ticket: LedgerTicket, status: str = "ok") -> LedgerRecord:
    return book.end(ticket, status=status, metrics={"sharpe_1x": 0.5, "weeks": 156})


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _write_rows(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(_canonical(row) + "\n" for row in rows))


def _digest(row: dict) -> str:
    return hashlib.sha256(
        _canonical({key: value for key, value in row.items() if key != "digest"}).encode()
    ).hexdigest()


def _rechain(rows: list[dict]) -> list[dict]:
    """Renumber, relink and re-digest every row -- exactly what anyone holding the file can do.

    A careful forger also re-points every end that named its begin correctly at that begin's new
    sequence and digest; an end that was already wrong is left wrong. Computed here rather than by
    the module: the chain is not a signature, so a forged ledger verifies on its own. Only the
    witness's copy can tell it from the one it saw.
    """

    previous = GENESIS
    moved: dict[tuple[int, str], tuple[int, str]] = {}  # a begin's old (sequence, digest) -> new
    chained = []
    for sequence, row in enumerate(rows, start=1):
        body = dict(row["body"])
        if row["kind"] == "end":
            named = (body["begin_sequence"], body["begin_digest"])
            body["begin_sequence"], body["begin_digest"] = moved.get(named, named)
        rewritten = {**row, "sequence": sequence, "previous": previous, "body": body}
        rewritten["digest"] = _digest(rewritten)
        if row["kind"] == "begin":
            moved[(row["sequence"], row["digest"])] = (sequence, rewritten["digest"])
        previous = rewritten["digest"]
        chained.append(rewritten)
    return chained


@pytest.fixture(name="path")
def _path(tmp_path: Path) -> Path:
    return tmp_path / "lane" / "ledger.jsonl"


@pytest.fixture(name="book")
def _book(path: Path) -> Ledger:
    return Ledger(path)


# -- the record and the chain ---------------------------------------------------------------------


def test_a_ledger_nothing_was_written_to_reads_empty_and_verifies_as_absent(
    path: Path, book: Ledger
) -> None:
    assert book.read() == []
    summary = book.verify()
    assert summary.present is False
    assert summary.broken is False
    assert (summary.records, summary.evaluations, summary.completed, summary.orphaned) == (
        0,
        0,
        0,
        0,
    )
    assert summary.distinct_candidates == 0
    assert summary.head == GENESIS
    assert "no ledger" in summary.detail
    assert not path.exists(), "reading must never create the ledger"


def test_absent_empty_and_intact_are_three_distinct_disclosures(path: Path, book: Ledger) -> None:
    """V6's lesson: a missing file says nothing about how many evaluations ran; an empty one says
    none did. A count of zero must never stand in for "unknown"."""

    absent = book.verify()
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    empty = book.verify()
    _begin(book)
    intact = book.verify()

    assert (absent.present, absent.broken) == (False, False)
    assert (empty.present, empty.broken, empty.records) == (True, False, 0)
    assert (intact.present, intact.broken, intact.records) == (True, False, 1)
    assert len({absent.detail, empty.detail, intact.detail}) == 3


def test_begin_appends_a_begin_record_and_mints_its_ticket(path: Path, book: Ledger) -> None:
    ticket = _begin(book, label="first look")

    (record,) = book.read()
    assert isinstance(ticket, LedgerTicket)
    assert (ticket.sequence, ticket.begin_digest) == (1, record.digest)
    assert record.kind == "begin"
    assert record.sequence == 1
    assert record.previous == GENESIS
    body = dict(record.body)
    assert STAMP.fullmatch(str(body.pop("began_at")))
    assert body == {
        "candidate_sha": _sha("alpha"),
        "strategy_relpath": "strategy/strategy.py",
        "window": "is",
        "kit_sha": KIT_SHA,
        "policy_sha": POLICY_SHA,
        "mount_id": "is-fixture",
        "label": "first look",
    }


def _spy_on_fsync(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, bytes | None]]:
    """Record every fsync: the path synced, and a file's content at that moment (None: a dir)."""

    synced: list[tuple[Path, bytes | None]] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        real_fsync(fd)
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        synced.append((target, target.read_bytes() if target.is_file() else None))

    monkeypatch.setattr(os, "fsync", spy)
    return synced


def test_the_begin_record_is_fsynced_before_begin_returns(
    path: Path, book: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The begin must survive a crash of the evaluation it opens: written *and* synced first."""

    synced = _spy_on_fsync(monkeypatch)
    _begin(book)
    monkeypatch.undo()

    on_disk = path.read_bytes()
    file_syncs = [content for target, content in synced if target == path.resolve()]
    assert file_syncs, "begin returned without fsyncing the ledger"
    assert file_syncs[-1] == on_disk, "the record was not in the file when it was synced"
    # The first record also creates the file, and a file whose directory entry is lost in a crash
    # takes its records with it.
    assert (path.parent.resolve(), None) in synced, "the new ledger's directory was not synced"


def test_begin_is_written_before_end(path: Path, book: Ledger) -> None:
    """The begin is on disk while the evaluation runs; the end follows and names its begin."""

    ticket = _begin(book)

    # Mid-evaluation: a fresh reader -- the witness, or a crash survivor -- already sees the begin.
    assert [record.kind for record in Ledger(path).read()] == ["begin"]

    record = _end(book, ticket)
    begin, end = book.read()
    assert [begin.kind, end.kind] == ["begin", "end"]
    assert end == record
    assert end.sequence == 2
    assert end.previous == begin.digest
    assert end.body["begin_sequence"] == ticket.sequence == begin.sequence
    assert end.body["begin_digest"] == ticket.begin_digest == begin.digest
    assert end.body["status"] == "ok"
    assert end.body["metrics"] == {"sharpe_1x": 0.5, "weeks": 156}
    assert STAMP.fullmatch(str(end.body["ended_at"]))


def test_the_chain_verifies(path: Path, book: Ledger) -> None:
    first = _begin(book, "alpha")
    _end(book, first)
    book.note("switching to the funding family")
    second = _begin(book, "beta", label="v2")
    _end(book, second, status="error")

    records = book.read()
    assert [record.sequence for record in records] == [1, 2, 3, 4, 5]
    assert [record.kind for record in records] == ["begin", "end", "note", "begin", "end"]
    previous = GENESIS
    lines = path.read_text().splitlines()
    for record, line in zip(records, lines, strict=True):
        raw = json.loads(line)
        assert set(raw) == {"schema", "sequence", "kind", "body", "previous", "digest"}
        assert raw["schema"] == SCHEMA
        assert record.previous == previous
        # The digest is sha256 of the canonical record without its digest, and the line is that
        # record in canonical form: one record, one spelling.
        assert record.digest == _digest(raw)
        assert line == _canonical(raw)
        previous = record.digest

    summary = book.verify()
    assert summary.broken is False
    assert summary.present is True
    assert summary.records == 5
    assert summary.head == records[-1].digest
    assert "intact" in summary.detail


def test_end_and_note_return_exactly_the_record_read_returns(book: Ledger) -> None:
    ticket = _begin(book)
    ended = book.end(ticket, status="ok", metrics={"sharpe_1x": 1.25, "max_dd": -0.1})
    noted = book.note('ünïcode and "quotes"\nand a newline')
    assert book.read()[1:] == [ended, noted]
    assert noted.body["text"] == 'ünïcode and "quotes"\nand a newline'


def test_an_edited_record_breaks_the_chain(path: Path, book: Ledger) -> None:
    ticket = _begin(book, "alpha")
    _end(book, ticket)
    _begin(book, "beta")
    rows = _rows(path)
    rows[0]["body"]["candidate_sha"] = _sha("something else")
    _write_rows(path, rows)

    summary = book.verify()
    assert summary.broken is True
    assert "sequence 1" in summary.detail
    assert "edited" in summary.detail
    assert summary.records == 0, "nothing at or after the break is vouched for"
    with pytest.raises(LedgerError, match="edited"):
        book.read()


def test_an_edited_record_with_a_fresh_digest_breaks_the_link_after_it(
    path: Path, book: Ledger
) -> None:
    _begin(book, "alpha")
    _begin(book, "beta")
    _begin(book, "gamma")
    rows = _rows(path)
    rows[1]["body"]["label"] = "renamed"
    rows[1]["digest"] = _digest(rows[1])  # vouched for again -- but sequence 3 names the old one
    _write_rows(path, rows)

    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 2
    assert "sequence 3" in summary.detail
    assert "does not chain" in summary.detail


def test_a_removed_record_breaks_the_chain(path: Path, book: Ledger) -> None:
    for candidate in ("alpha", "beta", "gamma"):
        _begin(book, candidate)
    rows = _rows(path)
    _write_rows(path, [rows[0], rows[2]])

    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 1
    assert "removed" in summary.detail


def test_a_sequence_gap_breaks_the_chain_even_when_relinked(path: Path, book: Ledger) -> None:
    """Sequences are contiguous: a removal re-linked by hand, numbers left as they were, shows."""

    for candidate in ("alpha", "beta", "gamma"):
        _begin(book, candidate)
    first, _, third = _rows(path)
    relinked = {**third, "previous": first["digest"]}
    relinked["digest"] = _digest(relinked)
    _write_rows(path, [first, relinked])

    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 1
    assert "where sequence 2 belongs" in summary.detail


def test_a_reordered_ledger_breaks_the_chain(path: Path, book: Ledger) -> None:
    _begin(book, "alpha")
    _begin(book, "beta")
    rows = _rows(path)
    _write_rows(path, [rows[1], rows[0]])

    assert book.verify().broken is True
    with pytest.raises(LedgerError):
        book.read()


def test_appending_onto_a_broken_ledger_is_refused_and_writes_nothing(
    path: Path, book: Ledger
) -> None:
    """Extending a ledger that no longer verifies would bury whatever broke it."""

    ticket = _begin(book, "alpha")
    rows = _rows(path)
    rows[0]["body"]["window"] = "is-edited"
    _write_rows(path, rows)
    before = path.read_bytes()

    with pytest.raises(LedgerError, match="does not verify"):
        _begin(book, "beta")
    with pytest.raises(LedgerError, match="does not verify"):
        book.end(ticket, status="ok", metrics={})
    with pytest.raises(LedgerError, match="does not verify"):
        book.note("anything")
    assert path.read_bytes() == before


def test_a_ledger_cut_mid_record_is_broken_and_refuses_the_next_append(
    path: Path, book: Ledger
) -> None:
    _begin(book, "alpha")
    _begin(book, "beta")
    data = path.read_bytes()
    path.write_bytes(data[:-20])  # the last record loses its tail and its newline

    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 1
    assert "without a newline" in summary.detail
    with pytest.raises(LedgerError):
        _begin(book, "gamma")
    assert path.read_bytes() == data[:-20]


# -- counting -------------------------------------------------------------------------------------


def test_distinct_candidates_counts_unique_candidate_sha(book: Ledger) -> None:
    for candidate in ("alpha", "beta", "alpha", "alpha", "gamma", "beta"):
        _end(book, _begin(book, candidate))

    summary = book.verify()
    assert summary.distinct_candidates == 3
    assert summary.evaluations == 6
    assert summary.completed == 6


def test_an_orphaned_begin_is_an_evaluation_that_never_completed(book: Ledger) -> None:
    """A begin with no end -- a crash, a kill, a timeout -- is a trial that was hidden from no one.

    The begin is written before the data opens, so the team may already have seen what the run
    showed. Counting only begins that reached their end would let a team kill an evaluation it
    did not like and take it off the count.
    """

    _end(book, _begin(book, "alpha"))
    _begin(book, "beta")  # killed before its end
    _end(book, _begin(book, "gamma"))
    _begin(book, "delta")  # still running, or crashed

    summary = book.verify()
    assert summary.evaluations == 4, "every begin is an evaluation: the deflated Sharpe's count"
    assert summary.completed == 2
    assert summary.orphaned == 2
    assert summary.distinct_candidates == 4


def test_notes_are_records_but_not_evaluations(book: Ledger) -> None:
    book.note("reading the data notes")
    _end(book, _begin(book))
    book.note("the momentum idea is dead")

    summary = book.verify()
    assert summary.records == 4
    assert summary.evaluations == 1
    assert summary.completed == 1


def test_a_failed_evaluation_still_counts(book: Ledger) -> None:
    _end(book, _begin(book, "alpha"), status="error")
    _end(book, _begin(book, "beta"), status="timeout")
    assert book.verify().evaluations == 2


# -- the ticket -----------------------------------------------------------------------------------


def test_a_ticket_cannot_be_constructed_outside_begin(book: Ledger) -> None:
    with pytest.raises(LedgerError, match="Ledger.begin"):
        LedgerTicket(sequence=1, begin_digest=_sha("x"))
    # The minting window closes when begin returns: a begin in this very thread opens nothing.
    _begin(book)
    with pytest.raises(LedgerError, match="Ledger.begin"):
        LedgerTicket(1, _sha("x"))  # type: ignore[call-arg]
    assert len(book.read()) == 1


def test_a_ticket_cannot_be_forged_from_a_real_one(book: Ledger) -> None:
    ticket = _begin(book)
    with pytest.raises(LedgerError, match="Ledger.begin"):
        dataclasses.replace(ticket, sequence=2)


def test_a_copied_ticket_is_the_same_ticket(book: Ledger) -> None:
    ticket = _begin(book)
    assert copy.copy(ticket) == ticket
    assert pickle.loads(pickle.dumps(ticket)) == ticket
    book.end(copy.deepcopy(ticket), status="ok", metrics={})
    assert book.verify().evaluations == 1


def test_end_refuses_anything_but_a_ticket(path: Path, book: Ledger) -> None:
    ticket = _begin(book)
    before = path.read_bytes()
    lookalike = types.SimpleNamespace(sequence=ticket.sequence, begin_digest=ticket.begin_digest)
    with pytest.raises(LedgerError, match="LedgerTicket"):
        book.end(lookalike, status="ok", metrics={})  # type: ignore[arg-type]
    with pytest.raises(LedgerError, match="LedgerTicket"):
        book.end((1, ticket.begin_digest), status="ok", metrics={})  # type: ignore[arg-type]
    assert path.read_bytes() == before


def test_a_ticket_ends_its_begin_only_once(path: Path, book: Ledger) -> None:
    ticket = _begin(book)
    _end(book, ticket)
    before = path.read_bytes()
    with pytest.raises(LedgerError, match="the begin at sequence 1 already has an end"):
        _end(book, ticket)
    with pytest.raises(LedgerError, match="the begin at sequence 1 already has an end"):
        _end(book, copy.copy(ticket))
    assert path.read_bytes() == before


def test_a_ticket_from_another_ledger_is_refused(tmp_path: Path, path: Path, book: Ledger) -> None:
    _begin(book, "alpha")
    other = Ledger(tmp_path / "other" / "ledger.jsonl")
    foreign = _begin(other, "beta")
    before = path.read_bytes()
    with pytest.raises(LedgerError, match="not a begin this ledger holds"):
        _end(book, foreign)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "target, named_digest, reason",
    [
        pytest.param(1, "alpha", "already has an end", id="second-end"),
        pytest.param(2, "alpha", "not a begin record", id="ends-an-end"),
        pytest.param(9, "alpha", "not a begin record", id="ends-nothing"),
        # Sequence 3 is beta's begin, still open: only the digest rule stands in the way.
        pytest.param(3, "forged", "another digest", id="wrong-digest"),
    ],
)
def test_a_hand_written_end_that_no_ticket_could_write_breaks_the_chain(
    path: Path, book: Ledger, target: int, named_digest: str, reason: str
) -> None:
    """``read`` re-applies the ticket's rules: a correctly chained forgery still fails them."""

    alpha = _begin(book, "alpha")
    _end(book, alpha)
    _begin(book, "beta")
    digests = {"alpha": alpha.begin_digest, "forged": _sha("x")}
    rows = _rows(path)
    body = {**rows[1]["body"], "begin_sequence": target, "begin_digest": digests[named_digest]}
    _write_rows(path, _rechain([*rows, {**rows[1], "body": body}]))

    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 3
    assert "sequence 4" in summary.detail
    assert reason in summary.detail


# -- strict JSON and the input rules --------------------------------------------------------------


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_metric_is_refused_and_nothing_is_written(
    path: Path, book: Ledger, value: float
) -> None:
    """Ruling R-JOURNAL-NAN: ledger payloads are strict JSON; an undefined number is a null."""

    ticket = _begin(book)
    before = path.read_bytes()
    with pytest.raises(LedgerError, match="sharpe_2x"):
        book.end(ticket, status="ok", metrics={"sharpe_1x": 1.0, "sharpe_2x": value})
    assert path.read_bytes() == before
    _end(book, ticket)  # the ticket is still good for an honest end


def test_an_undefined_metric_is_written_as_null(book: Ledger) -> None:
    ticket = _begin(book)
    book.end(ticket, status="ok", metrics={"sharpe_1x": None, "trades": 0, "cagr": -0.25})
    assert book.read()[1].body["metrics"] == {"sharpe_1x": None, "trades": 0, "cagr": -0.25}


@pytest.mark.parametrize(
    "metrics",
    [
        pytest.param({"ruined": True}, id="bool"),
        pytest.param({"sharpe": "1.2"}, id="string"),
        pytest.param({"folds": [1.0, 2.0]}, id="list"),
        pytest.param({"nested": {"sharpe": 1.0}}, id="mapping"),
        pytest.param({1: 1.0}, id="integer-key"),
        pytest.param({"": 1.0}, id="empty-key"),
        pytest.param([("sharpe", 1.0)], id="not-a-mapping"),
        pytest.param({"trades": 2**53 + 1}, id="inexact-integer"),
        pytest.param({"trades": 10**5000}, id="past-the-digit-limit"),
    ],
)
def test_metrics_must_be_a_flat_mapping_of_numbers(
    path: Path, book: Ledger, metrics: object
) -> None:
    ticket = _begin(book)
    before = path.read_bytes()
    with pytest.raises(LedgerError):
        book.end(ticket, status="ok", metrics=metrics)  # type: ignore[arg-type]
    assert path.read_bytes() == before


@pytest.mark.parametrize("status", ["", 7, None])
def test_status_must_be_a_non_empty_string(path: Path, book: Ledger, status: object) -> None:
    ticket = _begin(book)
    with pytest.raises(LedgerError):
        book.end(ticket, status=status, metrics={})  # type: ignore[arg-type]
    assert len(book.read()) == 1


@pytest.mark.parametrize(
    "field, value",
    [
        ("candidate_sha", "abc"),
        ("candidate_sha", _sha("alpha").upper()),
        ("candidate_sha", _sha("alpha") + "0"),
        ("kit_sha", ""),
        ("policy_sha", None),
        ("strategy_relpath", ""),
        ("window", ""),
        ("mount_id", 3),
        ("label", 3),
        ("label", "x" * (ledger.MAX_TEXT_CHARS + 1)),
    ],
)
def test_begin_refuses_a_malformed_field_and_writes_nothing(
    path: Path, book: Ledger, field: str, value: object
) -> None:
    fields: dict[str, object] = {
        "candidate_sha": _sha("alpha"),
        "strategy_relpath": "strategy/strategy.py",
        "window": "is",
        "kit_sha": KIT_SHA,
        "policy_sha": POLICY_SHA,
        "mount_id": "is-fixture",
        "label": None,
    }
    fields[field] = value
    with pytest.raises(LedgerError, match=field):
        book.begin(**fields)  # type: ignore[arg-type]
    assert not path.exists()


@pytest.mark.parametrize("text", ["", 5, None, "x" * (ledger.MAX_TEXT_CHARS + 1)])
def test_a_note_must_be_non_empty_text(path: Path, book: Ledger, text: object) -> None:
    with pytest.raises(LedgerError):
        book.note(text)  # type: ignore[arg-type]
    assert not path.exists()


def _valid_first(path: Path) -> bytes:
    """A ledger holding one good begin; returns its bytes."""

    _begin(Ledger(path))
    return path.read_bytes()


def _good_second(path: Path) -> dict:
    """The row a correct second record would be, for malforming one field at a time."""

    first = _rows(path)[0]
    row = {
        "schema": SCHEMA,
        "sequence": 2,
        "kind": "note",
        "body": {"text": "fine", "noted_at": "2026-10-04T12:00:00.000000Z"},
        "previous": first["digest"],
    }
    return {**row, "digest": _digest(row)}


NOTED = "2026-10-04T12:00:00.000000Z"


def _vouched(row: dict, **changes: object) -> bytes:
    """``row`` with ``changes`` and a digest recomputed to vouch for them, as a forger would -- so
    only the rule under test can refuse the line, never the digest."""

    changed = {**row, **changes}
    return _canonical({**changed, "digest": _digest(changed)}).encode()


def _begin_body(**changes: object) -> dict:
    return {
        "candidate_sha": _sha("x"),
        "strategy_relpath": "strategy/strategy.py",
        "window": "is",
        "kit_sha": KIT_SHA,
        "policy_sha": POLICY_SHA,
        "mount_id": "is-fixture",
        "label": None,
        "began_at": NOTED,
        **changes,
    }


def _end_body(row: dict, **changes: object) -> dict:
    """An end for the ledger's first record, which ``row`` (a second record) chains to."""

    body = {
        "begin_sequence": 1,
        "begin_digest": row["previous"],
        "status": "ok",
        "metrics": {"sharpe_1x": 0.5},
        "ended_at": NOTED,
    }
    return {**body, **changes}


MALFORMED_LINES = {
    "not-json": lambda row: b"{not json",
    "a-list": lambda row: b"[1,2,3]",
    "a-string": lambda row: b'"begin"',
    "missing-key": lambda row: _canonical(
        {key: value for key, value in row.items() if key != "previous"}
    ).encode(),
    "extra-key": lambda row: _canonical({**row, "comment": "uncovered"}).encode(),
    "bool-sequence": lambda row: _canonical({**row, "sequence": True}).encode(),
    "string-sequence": lambda row: _canonical({**row, "sequence": "2"}).encode(),
    "unknown-kind": lambda row: _canonical({**row, "kind": "peek"}).encode(),
    "wrong-schema": lambda row: _canonical({**row, "schema": "top40-v6-ledger"}).encode(),
    "body-not-object": lambda row: _canonical({**row, "body": ["text"]}).encode(),
    "digest-not-hex": lambda row: _canonical({**row, "digest": "z" * 64}).encode(),
    # The body rules, each line vouched for by a fresh digest: only ``read`` re-applying the rules
    # every writer obeys can refuse these.
    "note-without-text": lambda row: _vouched(row, body={"noted_at": NOTED}),
    "note-text-not-a-string": lambda row: _vouched(row, body={"text": 5, "noted_at": NOTED}),
    "bad-stamp": lambda row: _vouched(row, body={"text": "x", "noted_at": "yesterday"}),
    "impossible-stamp": lambda row: _vouched(
        row, body={"text": "x", "noted_at": "2026-02-30T12:00:00.000000Z"}
    ),
    "begin-uppercase-sha": lambda row: _vouched(
        row, kind="begin", body=_begin_body(candidate_sha=_sha("x").upper())
    ),
    "begin-empty-window": lambda row: _vouched(row, kind="begin", body=_begin_body(window="")),
    "end-bool-metric": lambda row: _vouched(
        row, kind="end", body=_end_body(row, metrics={"ruined": True})
    ),
    "end-bool-begin-sequence": lambda row: _vouched(
        row, kind="end", body=_end_body(row, begin_sequence=True)
    ),
    "end-empty-status": lambda row: _vouched(row, kind="end", body=_end_body(row, status="")),
    "non-canonical-spacing": lambda row: json.dumps(row, sort_keys=True).encode(),
    "non-canonical-order": lambda row: json.dumps(
        dict(reversed(list(row.items()))), separators=(",", ":")
    ).encode(),
    "duplicate-key": lambda row: _canonical(row).encode()[:-1] + b',"kind":"note"}',
    "nan-literal": lambda row: _canonical(row).encode().replace(b'"fine"', b"NaN"),
    "infinity-literal": lambda row: _canonical(row).encode().replace(b'"fine"', b"-Infinity"),
    "overflowing-float": lambda row: _canonical(row).encode().replace(b'"fine"', b"1e999"),
    "huge-integer": lambda row: (
        _canonical({**row, "sequence": 0})
        .encode()
        .replace(b'"sequence":0', b'"sequence":' + b"9" * 5000)
    ),
    "deep-nesting": lambda row: b'{"body":' + b"[" * 100_000 + b"]" * 100_000 + b"}",
    "not-utf8": lambda row: _canonical(row).encode().replace(b"fine", b"\xff\xfe"),
    "blank-line": lambda row: b"",
    "crlf": lambda row: _canonical(row).encode() + b"\r",
}


@pytest.mark.parametrize("name", sorted(MALFORMED_LINES))
def test_a_malformed_line_raises_only_ledger_error(path: Path, name: str) -> None:
    """Every malformed input is the ledger's refusal -- never a KeyError, TypeError, ValueError,
    RecursionError or UnicodeDecodeError. A caller that handles a ledger that does not verify must
    be stopped by the evidence, not crashed by it."""

    first = _valid_first(path)
    bad = MALFORMED_LINES[name](_good_second(path))
    path.write_bytes(first + bad + b"\n")
    book = Ledger(path)

    with pytest.raises(LedgerError):
        book.read()
    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 1, summary.detail
    with pytest.raises(LedgerError):
        _begin(book, "beta")
    assert path.read_bytes() == first + bad + b"\n"


def test_a_boolean_sequence_is_refused_even_where_it_equals_one(path: Path) -> None:
    """``true == 1`` in Python: a forged first record numbered ``true`` must still be refused."""

    _valid_first(path)
    forged = _rechain(_rows(path))[0]
    forged["sequence"] = True
    forged["digest"] = _digest(forged)
    _write_rows(path, [forged])

    summary = Ledger(path).verify()
    assert summary.broken is True
    assert summary.records == 0


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity", b"1e999"])
def test_a_non_finite_metric_on_disk_is_refused_as_not_strict_json(
    path: Path, literal: bytes
) -> None:
    """The parse refuses the literal itself, before any rule sees the number it would become."""

    book = Ledger(path)
    _end(book, _begin(book))
    data = path.read_bytes()
    path.write_bytes(data.replace(b'"sharpe_1x":0.5', b'"sharpe_1x":' + literal))

    summary = book.verify()
    assert summary.broken is True
    assert summary.records == 1
    assert "not strict JSON" in summary.detail


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda row: _canonical(row).encode(), id="the-good-note"),
        pytest.param(lambda row: _vouched(row, body={"text": "x", "noted_at": NOTED}), id="note"),
        pytest.param(lambda row: _vouched(row, kind="begin", body=_begin_body()), id="begin"),
        pytest.param(lambda row: _vouched(row, kind="end", body=_end_body(row)), id="end"),
    ],
)
def test_the_malformed_lines_differ_from_a_good_line_only_by_their_defect(
    path: Path, build
) -> None:
    """The table above means something only if each line, without its one defect, verifies."""

    first = _valid_first(path)
    path.write_bytes(first + build(_good_second(path)) + b"\n")
    assert Ledger(path).verify().records == 2


def test_a_symlinked_ledger_is_refused(tmp_path: Path) -> None:
    """The kit never writes through a link: a ledger pointed elsewhere is one the witness cannot
    see, so the team's records would land where nobody counts them."""

    target = tmp_path / "elsewhere.jsonl"
    target.write_bytes(b"")
    link = tmp_path / "ledger.jsonl"
    link.symlink_to(target)
    book = Ledger(link)

    with pytest.raises(LedgerError):
        _begin(book)
    assert target.read_bytes() == b""
    with pytest.raises(LedgerError):
        book.read()
    assert book.verify().broken is True


def _in_thread(call, timeout: float = 10.0):  # type: ignore[no-untyped-def]
    """Run ``call`` with a deadline, so a guard that is missing fails the test instead of hanging
    it; returns the result or raises what ``call`` raised."""

    outcome: list[tuple[bool, object]] = []

    def run() -> None:
        try:
            outcome.append((True, call()))
        except BaseException as error:  # noqa: BLE001 - re-raised below
            outcome.append((False, error))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), f"{call} blocked for {timeout} s"
    ok, value = outcome[0]
    if not ok:
        raise value  # type: ignore[misc]
    return value


def test_a_fifo_at_the_ledger_path_is_refused_without_blocking(path: Path) -> None:
    """Opening a FIFO for reading blocks until a writer appears -- unless the open will not wait."""

    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    book = Ledger(path)
    with pytest.raises(LedgerError, match="not a regular file"):
        _in_thread(book.read)
    assert _in_thread(book.verify).broken is True
    with pytest.raises(LedgerError, match="not a regular file"):
        _in_thread(lambda: _begin(book))


def test_a_ledger_whose_directory_cannot_exist_is_a_ledger_error(tmp_path: Path) -> None:
    blocker = tmp_path / "lane"
    blocker.write_text("a file where the lane directory should be")
    with pytest.raises(LedgerError):
        _begin(Ledger(blocker / "ledger.jsonl"))
    with pytest.raises(LedgerError):
        Ledger(blocker / "ledger.jsonl").read()


def test_a_failed_write_leaves_the_ledger_as_it_was(
    path: Path, book: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write cut short -- a full disk -- must not leave half a record for the next to join."""

    _begin(book, "alpha")
    before = path.read_bytes()
    real_write = os.write

    def half_then_full(fd: int, data: bytes) -> int:
        if Path(os.readlink(f"/proc/self/fd/{fd}")) == path.resolve():
            real_write(fd, bytes(data[: len(data) // 2]))
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", half_then_full)
    with pytest.raises(LedgerError, match="No space left"):
        _begin(book, "beta")
    monkeypatch.undo()

    assert path.read_bytes() == before
    _begin(book, "gamma")
    assert book.verify().evaluations == 2


# -- concurrent writers and readers ---------------------------------------------------------------
#
# `begin` is a read-verify-write cycle. Two writers that read the same chain compute the same
# sequence and the same predecessor, both write, and the chain forks -- after which the ledger
# refuses every append for good. A team runs evaluations in parallel shells as a matter of course.


def _widen(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make every append hold the chain it parsed for 50 ms before writing.

    ``_chain_of`` is what the append parses with *inside* its exclusive section, so the delay
    lands inside whatever exclusion the append holds: a lock that did not span the read would not
    serialise these.
    """

    real = ledger._chain_of
    widened: list[int] = []

    def slow(data: bytes):  # type: ignore[no-untyped-def]
        chain = real(data)
        threading.Event().wait(0.05)
        widened.append(1)
        return chain

    monkeypatch.setattr(ledger, "_chain_of", slow)
    return widened


def test_concurrent_threads_do_not_fork_the_chain(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    widened = _widen(monkeypatch)
    gate = threading.Barrier(4)
    errors: list[BaseException] = []

    def run(index: int) -> None:
        try:
            gate.wait(timeout=10)
            _begin(Ledger(path), f"candidate-{index}")
        except BaseException as error:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(error)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    monkeypatch.undo()

    assert not errors
    assert len(widened) >= 4, "the slow parse never ran inside begin"
    records = Ledger(path).read()
    assert [record.sequence for record in records] == [1, 2, 3, 4]
    assert len({record.previous for record in records}) == 4
    assert Ledger(path).verify().distinct_candidates == 4


_CHILD = """
import sys, threading, time
from pathlib import Path
from crypto_trade.tournament.v8 import ledger

path, start, candidate = sys.argv[1], float(sys.argv[2]), sys.argv[3]

# Widen the read-verify-write window exactly as the threaded test does, so the two processes
# genuinely overlap rather than merely being launched together.
real = ledger._chain_of
def slow(data):
    chain = real(data)
    threading.Event().wait(0.05)
    print("widened", flush=True)
    return chain
ledger._chain_of = slow

while time.time() < start:
    time.sleep(0.001)
ledger.Ledger(Path(path)).begin(
    candidate_sha=candidate,
    strategy_relpath="strategy/strategy.py",
    window="is",
    kit_sha="1" * 64,
    policy_sha="2" * 64,
    mount_id="is-fixture",
    label=None,
)
"""


def test_two_processes_beginning_at_once_are_serialised(path: Path) -> None:
    """Evaluations are separate *processes*: only ``flock`` serialises them.

    A thread lock would sail through the threaded test above while leaving this wide open -- the
    fixture-blind mistake. Removing the exclusive ``flock`` fails this test.
    """

    script = textwrap.dedent(_CHILD)
    # Two seconds of head start: both children must be past their imports before the start time,
    # or they would not overlap at all and the test would pass without testing anything.
    start = time.time() + 2.0
    children = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", script, str(path), f"{start:.3f}", _sha(candidate)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for candidate in ("alpha", "beta")
    ]
    for child in children:
        output, errors = child.communicate(timeout=60)
        assert child.returncode == 0, errors.decode()
        assert b"widened" in output, "the slow parse never ran inside the child's begin"

    records = Ledger(path).read()
    assert [record.sequence for record in records] == [1, 2]
    assert records[1].previous == records[0].digest
    assert {record.body["candidate_sha"] for record in records} == {_sha("alpha"), _sha("beta")}


def test_verify_raises_on_a_lock_timeout_rather_than_report_a_broken_chain(
    path: Path, book: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock held too long says nothing about the ledger: "broken" would be a false finding."""

    _begin(book)
    monkeypatch.setattr(ledger, "LOCK_TIMEOUT_SECONDS", 0.2)
    with path.open("rb") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        with pytest.raises(LedgerError, match="stayed locked"):
            book.verify()
        with pytest.raises(LedgerError, match="stayed locked"):
            _begin(book, "beta")
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    assert book.verify().evaluations == 1


def test_a_reader_waits_for_an_append_in_progress(path: Path, tmp_path: Path) -> None:
    """Readers take a shared lock, so none ever sees a record half-written.

    The test holds the writer's exclusive lock with half a record on disk. The reader must still
    be waiting 100 ms later, and must return the whole record once the line is finished and the
    lock released -- not report an intact ledger as torn.
    """

    template = tmp_path / "template.jsonl"
    template.write_bytes(_valid_first(path))
    path.write_bytes(template.read_bytes())
    _begin(Ledger(template), "beta")
    line = template.read_bytes().splitlines(keepends=True)[1]

    seen: list[list[LedgerRecord]] = []
    failures: list[LedgerError] = []

    def read_in_thread() -> None:
        try:
            seen.append(Ledger(path).read())
        except LedgerError as error:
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
    assert [record.sequence for record in seen[0]] == [1, 2]


# -- the witness ----------------------------------------------------------------------------------


@pytest.fixture(name="copy_path")
def _copy_path(tmp_path: Path) -> Path:
    return tmp_path / "private" / "witness" / "team-01" / "ledger.jsonl"


def test_the_witness_copies_new_records_byte_for_byte(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    ticket = _begin(book, "alpha")
    _end(book, ticket)
    _begin(book, "beta")

    report = witness(path, copy_path)
    assert isinstance(report, WitnessReport)
    assert report.copied == 3
    assert report.tampered is False
    assert report.broken is False
    assert copy_path.read_bytes() == path.read_bytes()
    assert isinstance(report.summary, LedgerSummary)
    summary = report.summary
    assert (summary.records, summary.evaluations, summary.completed, summary.orphaned) == (
        3,
        2,
        1,
        1,
    )
    assert report.team_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()

    again = witness(path, copy_path)
    assert again.copied == 0
    assert again.summary.records == 3

    book.note("later")
    assert witness(path, copy_path).copied == 1
    assert copy_path.read_bytes() == path.read_bytes()
    assert Ledger(copy_path).verify().records == 4


def test_the_witness_creates_its_copy_before_the_team_has_a_ledger(
    path: Path, copy_path: Path
) -> None:
    """A copy that exists says the witness ran and saw nothing; one that is missing says nothing."""

    report = witness(path, copy_path)
    assert report.copied == 0
    assert report.tampered is False
    assert report.broken is False
    assert copy_path.read_bytes() == b""
    assert report.summary.present is True
    assert report.summary.evaluations == 0
    assert not path.exists(), "the witness must never create the team's ledger"


def test_the_witness_never_writes_the_team_ledger(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    _begin(book)
    before = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
    witness(path, copy_path)
    witness(path, copy_path)
    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) == before


def test_the_witness_copy_is_durable_from_its_first_pass(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Witnessed records are synced before the pass ends -- and so is the copy's directory entry,
    or a crash could take the whole copy, and with it every trial it held."""

    _begin(book)
    synced = _spy_on_fsync(monkeypatch)
    witness(path, copy_path)
    monkeypatch.undo()

    record = synced.index((copy_path.resolve(), copy_path.read_bytes()))
    # The directory is synced right after the records -- not merely later, by some other write.
    assert synced[record + 1] == (copy_path.parent.resolve(), None)


def test_the_witness_detects_a_deletion(path: Path, book: Ledger, copy_path: Path) -> None:
    for candidate in ("alpha", "beta", "gamma"):
        _begin(book, candidate)
    witness(path, copy_path)
    held = copy_path.read_bytes()
    rows = _rows(path)
    _write_rows(path, [rows[0], rows[2]])

    report = witness(path, copy_path)
    assert report.tampered is True
    assert "sequence 2" in report.detail
    assert "removed" in report.detail
    assert copy_path.read_bytes() == held, "the witness copy is append-only"
    assert report.summary.evaluations == 3, "a deletion cannot take a witnessed evaluation off"


def test_the_witness_detects_a_deletion_the_team_re_chained(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    """The team's own chain verifies after a careful rewrite; only the witness can tell."""

    for candidate in ("alpha", "beta", "gamma"):
        _end(book, _begin(book, candidate))
    witness(path, copy_path)
    rows = _rows(path)
    _write_rows(path, _rechain([rows[0], rows[1], rows[4], rows[5]]))  # drop beta's trial
    assert book.verify().broken is False
    assert book.verify().evaluations == 2

    report = witness(path, copy_path)
    assert report.tampered is True
    assert "sequence 3" in report.detail
    assert report.summary.evaluations == 3


def test_the_witness_detects_an_edit(path: Path, book: Ledger, copy_path: Path) -> None:
    ticket = _begin(book, "alpha")
    book.end(ticket, status="ok", metrics={"sharpe_1x": -0.4})
    witness(path, copy_path)
    rows = _rows(path)
    rows[1]["body"]["metrics"]["sharpe_1x"] = 1.4
    _write_rows(path, _rechain(rows))

    report = witness(path, copy_path)
    assert report.tampered is True
    assert "sequence 2" in report.detail
    assert "edited" in report.detail
    assert Ledger(copy_path).read()[1].body["metrics"] == {"sharpe_1x": -0.4}


def _drop_last_record(path: Path) -> None:
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))


def _cut_mid_record(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:-30])


def _empty(path: Path) -> None:
    path.write_bytes(b"")


def _delete(path: Path) -> None:
    path.unlink()


def _swap_for_a_link(path: Path) -> None:
    hidden = path.with_name("hidden.jsonl")
    path.rename(hidden)
    path.symlink_to(hidden)


def _swap_for_a_directory(path: Path) -> None:
    path.unlink()
    path.mkdir()


@pytest.mark.parametrize(
    "truncate",
    [_drop_last_record, _cut_mid_record, _empty, _delete, _swap_for_a_link, _swap_for_a_directory],
)
def test_truncation_is_tampering(path: Path, book: Ledger, copy_path: Path, truncate) -> None:
    _end(book, _begin(book, "alpha"))
    _begin(book, "beta")
    witness(path, copy_path)
    held = copy_path.read_bytes()

    truncate(path)
    report = witness(path, copy_path)
    assert report.tampered is True, report.detail
    assert copy_path.read_bytes() == held
    assert report.summary.evaluations == 2


def test_tampering_stays_witnessed_after_the_team_puts_the_file_back(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    """Edit, wait for the witness, restore: the restore cannot un-witness the edit."""

    _end(book, _begin(book, "alpha"))
    witness(path, copy_path)
    original = path.read_bytes()
    rows = _rows(path)
    rows[0]["body"]["label"] = "never happened"
    _write_rows(path, _rechain(rows))
    tampered_bytes = path.read_bytes()

    caught = witness(path, copy_path)
    assert caught.tampered is True
    path.write_bytes(original)
    later = witness(path, copy_path)
    assert later.tampered is True
    assert "earlier" in later.detail

    log = ledger.findings_path(copy_path)
    assert any(json.loads(line)["tampered"] for line in log.read_text().splitlines())
    evidence = ledger.evidence_dir(copy_path) / ledger.EVIDENCE_FIRST
    assert evidence.read_bytes() == tampered_bytes, "the tampered ledger is kept as evidence"

    # Witnessing carries on once the file is whole again: new records are still copied.
    _begin(book, "beta")
    resumed = witness(path, copy_path)
    assert resumed.copied == 1
    assert resumed.tampered is True


def test_a_steady_tamper_is_logged_once(path: Path, book: Ledger, copy_path: Path) -> None:
    _begin(book)
    witness(path, copy_path)
    _empty(path)
    for _ in range(3):
        assert witness(path, copy_path).tampered is True
    findings = ledger.findings_path(copy_path).read_text().splitlines()
    assert len(findings) == 1


def test_every_change_of_state_is_logged(path: Path, book: Ledger, copy_path: Path) -> None:
    """Tamper, restore, tamper the same way again: three findings. Without the "agrees again"
    line between them, the second tamper would look like the first one still standing."""

    _begin(book)
    witness(path, copy_path)
    original = path.read_bytes()
    for _ in range(2):
        _empty(path)
        witness(path, copy_path)
        path.write_bytes(original)
        witness(path, copy_path)

    findings = [
        json.loads(line) for line in ledger.findings_path(copy_path).read_text().splitlines()
    ]
    assert [finding["tampered"] for finding in findings] == [True, False, True, False]


def test_a_record_beyond_the_witnessed_prefix_that_does_not_verify_is_broken_not_tampered(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    """Nothing witnessed changed, so nothing was hidden -- but the ledger can no longer grow."""

    _begin(book, "alpha")
    witness(path, copy_path)
    _begin(book, "beta")
    _begin(book, "gamma")
    with path.open("ab") as handle:
        handle.write(b'{"garbage": true}\n')

    report = witness(path, copy_path)
    assert report.tampered is False
    assert report.broken is True
    assert report.copied == 2, "the valid new records before the bad line are still witnessed"
    assert "line 4" in report.detail
    assert report.summary.evaluations == 3
    # The refusal belongs to the team's ledger; the copy holds only what verified.
    assert report.summary.broken is False
    assert Ledger(copy_path).verify().broken is False


def test_a_torn_tail_is_reported_and_not_copied(path: Path, book: Ledger, copy_path: Path) -> None:
    _begin(book, "alpha")
    witness(path, copy_path)
    with path.open("ab") as handle:
        handle.write(b'{"schema":"top40-v8-trial-ledger-v1","seq')

    report = witness(path, copy_path)
    assert report.tampered is False
    assert report.broken is True
    assert "without a newline" in report.detail
    assert report.copied == 0


def test_a_locked_team_ledger_is_skipped_not_judged(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    """A writer that holds the lock is mid-append; the witness waits a little, then moves on."""

    _begin(book, "alpha")
    with path.open("rb") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        report = witness(path, copy_path, lock_timeout=0.2)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    assert report.broken is True
    assert report.tampered is False
    assert "locked" in report.detail
    assert report.copied == 0

    assert witness(path, copy_path).copied == 1


def test_a_witness_copy_that_does_not_verify_is_an_organizer_error(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    _begin(book)
    witness(path, copy_path)
    copy_path.write_bytes(copy_path.read_bytes().replace(b'"window":"is"', b'"window":"IS"'))
    with pytest.raises(LedgerError, match="witness copy"):
        witness(path, copy_path)


def test_the_witness_refuses_to_use_the_team_ledger_as_its_copy(path: Path, book: Ledger) -> None:
    _begin(book)
    before = path.read_bytes()
    with pytest.raises(LedgerError, match="witness copy"):
        witness(path, path.parent / "." / path.name)
    assert path.read_bytes() == before


def test_a_fifo_swapped_in_for_the_team_ledger_does_not_block_the_witness(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    _begin(book)
    witness(path, copy_path)
    path.unlink()
    os.mkfifo(path)

    report = _in_thread(lambda: witness(path, copy_path))
    assert report.tampered is True
    assert "not a regular file" in report.detail


@pytest.mark.parametrize("plant", ["directory", "fifo", "socket", "link", "self-loop"])
def test_anything_but_a_regular_file_is_tampering_even_before_any_record(
    path: Path, copy_path: Path, plant: str
) -> None:
    """The kit only ever writes a regular file at the ledger's path, so anything else there is
    interference -- sticky, with evidence, and never the organizer's error -- even when nothing
    has been witnessed yet (review I2)."""

    path.parent.mkdir(parents=True)
    if plant == "directory":
        path.mkdir()
    elif plant == "fifo":
        os.mkfifo(path)
    elif plant == "socket":
        # bound by its name from inside its directory: an AF_UNIX address holds at most 107
        # bytes, which a long temporary path overruns (polish item 23)
        server = socket.socket(socket.AF_UNIX)
        with contextlib.chdir(path.parent):
            server.bind(path.name)
    elif plant == "link":
        path.symlink_to(copy_path)  # names the organizer's copy: only the host could resolve it
    else:
        path.symlink_to(path.name)

    report = _in_thread(lambda: witness(path, copy_path))
    assert report.tampered is True, report.detail
    assert report.broken is False
    assert report.tampered_since == report.at
    kept = ledger.evidence_dir(copy_path) / ledger.EVIDENCE_FIRST
    assert kept.read_bytes(), "a description of what stood there is kept as evidence"
    if plant in ("link", "self-loop"):
        assert b"link target" in kept.read_bytes()
    assert copy_path.read_bytes() == b"", "nothing is copied from interference"


def test_an_oversized_team_ledger_is_not_read_past_the_witnessed_prefix(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The witness reads team-controlled files on the organizer's host, so it bounds the read --
    and still checks every witnessed byte, so a huge file cannot hide an edit."""

    _begin(book, "alpha")
    witness(path, copy_path)
    _begin(book, "beta")
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", len(copy_path.read_bytes()))

    report = witness(path, copy_path)
    assert report.tampered is False
    assert report.broken is True
    assert "larger than" in report.detail
    assert report.copied == 0

    rows = _rows(path)
    rows[0]["body"]["window"] = "is-edited"
    _write_rows(path, _rechain(rows))
    assert witness(path, copy_path).tampered is True


def test_a_pass_with_nothing_new_says_so(path: Path, book: Ledger, copy_path: Path) -> None:
    _begin(book)
    witness(path, copy_path)
    report = witness(path, copy_path)
    assert report.detail == "no new records; the witness holds 1 record"


def test_the_witnessed_count_includes_orphans(path: Path, book: Ledger, copy_path: Path) -> None:
    _end(book, _begin(book, "alpha"))
    _begin(book, "beta")  # the session was killed mid-evaluation
    report = witness(path, copy_path)
    assert (report.summary.evaluations, report.summary.completed, report.summary.orphaned) == (
        2,
        1,
        1,
    )
    assert report.summary.distinct_candidates == 2


def test_witness_report_as_dict_is_strict_json(path: Path, book: Ledger, copy_path: Path) -> None:
    _end(book, _begin(book))
    report = witness(path, copy_path)
    payload = report.as_dict()
    text = json.dumps(payload, allow_nan=False)
    assert json.loads(text)["summary"]["evaluations"] == 1
    assert json.loads(text)["tampered"] is False


# -- fix round 1: the review's probes, as regressions ------------------------------------------


def _team_reads(
    monkeypatch: pytest.MonkeyPatch, team: Path, grow_to: int | None = None
) -> list[int]:
    """Count the bytes ``os.pread`` returns from ``team``; optionally grow the file on the first
    read, as a team's sparse truncate landing mid-read would."""

    real_pread = os.pread
    reads: list[int] = []

    def counted(fd: int, size: int, offset: int) -> bytes:
        if Path(os.readlink(f"/proc/self/fd/{fd}")) != team:
            return real_pread(fd, size, offset)
        if grow_to is not None and not reads:
            os.truncate(team, grow_to)
        chunk = real_pread(fd, size, offset)
        reads.append(len(chunk))
        return chunk

    monkeypatch.setattr(os, "pread", counted)
    return reads


def test_a_ledger_grown_mid_read_is_read_no_further_than_the_cap(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I1: the cap bounds what is read, never what ``fstat`` said. A team grows its file
    after the witness has opened it -- a sparse truncate is instant, and ``flock`` is advisory --
    and the witness still reads at most cap + 1 bytes, holds no more, and says the ledger is
    oversized."""

    _begin(book, "alpha")
    witness(path, copy_path)
    _begin(book, "beta")
    cap = 64 * 1024
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", cap)
    reads = _team_reads(monkeypatch, path.resolve(), grow_to=64 * 1024 * 1024)
    tracemalloc.start()
    try:
        report = witness(path, copy_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    monkeypatch.undo()

    assert path.stat().st_size == 64 * 1024 * 1024, "the growth really happened mid-read"
    assert sum(reads) <= cap + 1
    assert peak < 1024 * 1024, f"the witness held {peak} bytes for a cap of {cap}"
    assert (report.oversized, report.broken, report.tampered) == (True, True, False)
    assert report.copied == 1, "the record inside the cap is still witnessed"
    assert report.summary.evaluations == 2


def test_at_full_scale_the_witness_holds_a_window_not_the_cap(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I1 at the real cap: the team's file is sparse-grown to 80 MiB mid-read. The witness
    walks it a window at a time, so it holds a few MiB at most -- never the 64 MiB cap, let alone
    the file -- and still reads no more than cap + 1 bytes."""

    _begin(book, "alpha")
    witness(path, copy_path)
    reads = _team_reads(monkeypatch, path.resolve(), grow_to=80 * 1024 * 1024)
    tracemalloc.start()
    try:
        report = witness(path, copy_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    monkeypatch.undo()

    assert sum(reads) <= ledger.MAX_TEAM_LEDGER_BYTES + 1
    assert peak < 4 * 1024 * 1024, f"the witness held {peak} bytes"
    assert (report.oversized, report.broken, report.tampered) == (True, True, False)


@pytest.mark.parametrize(
    "cut, complete", [(_drop_last_record, 1), (_cut_mid_record, 1), (_empty, 0)]
)
def test_a_truncation_says_how_much_of_the_witnessed_ledger_is_left(
    path: Path, book: Ledger, copy_path: Path, cut, complete: int
) -> None:
    """The finding is evidence for a human: it says the file was cut, and where."""

    _end(book, _begin(book))
    witness(path, copy_path)
    cut(path)
    report = witness(path, copy_path)
    assert "truncated" in report.detail
    assert f"holds {complete} of the 2 witnessed records" in report.detail


def test_a_pass_that_fails_after_copying_leaves_the_copy_as_it_was(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records are appended as they verify and synced at the end; a failure in between -- here,
    the sync -- takes the half-witnessed records back out."""

    _begin(book, "alpha")
    witness(path, copy_path)
    held = copy_path.read_bytes()
    _begin(book, "beta")
    copy = copy_path.resolve()
    real_fsync = os.fsync

    def failing(fd: int) -> None:
        if Path(os.readlink(f"/proc/self/fd/{fd}")) == copy:
            raise OSError(errno.EIO, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", failing)
    with pytest.raises(LedgerError, match="Input/output error"):
        witness(path, copy_path)
    monkeypatch.undo()
    assert copy_path.read_bytes() == held
    assert witness(path, copy_path).copied == 1


def test_a_read_error_on_the_team_ledger_is_broken_not_an_organizer_error(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _begin(book, "alpha")
    witness(path, copy_path)
    team = path.resolve()
    real_pread = os.pread

    def failing(fd: int, size: int, offset: int) -> bytes:
        if Path(os.readlink(f"/proc/self/fd/{fd}")) == team:
            raise OSError(errno.EIO, "Input/output error")
        return real_pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", failing)
    report = witness(path, copy_path)
    monkeypatch.undo()
    assert (report.broken, report.tampered) == (True, False)
    assert "cannot be read" in report.detail


def test_a_tamper_seen_is_never_downgraded_to_a_read_error(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the team's file cannot be read once the witnessed prefix is known to be gone -- to
    describe it, or to copy it as evidence -- the tampering still stands."""

    _begin(book)
    witness(path, copy_path)
    path.write_bytes(b"something else entirely\n")

    def unreadable(team: int, target: Path, limit: int) -> tuple[str, int]:
        raise ledger._TeamReadError("the team ledger cannot be read: Input/output error")

    monkeypatch.setattr(ledger, "_stream", unreadable)
    report = witness(path, copy_path)
    assert (report.tampered, report.broken) == (True, False)
    assert "could not be kept" in report.detail
    assert not ledger.evidence_dir(copy_path).joinpath(ledger.EVIDENCE_FIRST).exists()


def test_a_team_side_read_is_bounded_too(
    path: Path, book: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kit's own readers -- and an organizer tool that verifies a team's file -- read no more
    than the cap either."""

    _begin(book)
    cap = 64 * 1024
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", cap)
    reads = _team_reads(monkeypatch, path.resolve(), grow_to=16 * 1024 * 1024)
    summary = book.verify()
    assert sum(reads) <= cap + 1
    assert (summary.broken, summary.records) == (True, 1)
    assert "larger than" in summary.detail


def test_a_failure_on_the_organizers_side_is_an_error_never_a_team_finding(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full organizer disk must not read as the team's file being unreadable: that would turn a
    tamper into a mere read error. It raises, and the copy goes back to what it held."""

    _begin(book, "alpha")
    witness(path, copy_path)
    held = copy_path.read_bytes()
    _begin(book, "beta")

    def full_disk(fd: int, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ledger, "_append_bytes", full_disk)
    with pytest.raises(LedgerError, match="No space left"):
        witness(path, copy_path)
    monkeypatch.undo()
    assert copy_path.read_bytes() == held
    assert not ledger.findings_path(copy_path).exists(), "nothing was found about the team"

    path.write_bytes(b"")  # now a real tamper, and the evidence cannot be written
    real_stream = ledger._stream

    def no_room(team: int, target: Path, limit: int) -> tuple[str, int]:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ledger, "_stream", no_room)
    with pytest.raises(LedgerError, match="No space left"):
        witness(path, copy_path)
    monkeypatch.setattr(ledger, "_stream", real_stream)
    assert witness(path, copy_path).tampered is True


@pytest.mark.parametrize("where", ["after-the-prefix", "over-the-prefix"])
def test_a_flood_of_short_lines_costs_about_its_own_size(
    path: Path, book: Ledger, copy_path: Path, where: str
) -> None:
    """Review I1: lines are walked one at a time and the prefix is compared chunk by chunk, so a
    flood of short lines costs about its own size -- not the ~17x a whole-buffer split cost."""

    _begin(book)
    witness(path, copy_path)
    flood = b"ab\n" * (1024 * 1024)
    if where == "after-the-prefix":
        with path.open("ab") as handle:
            handle.write(flood)
    else:
        path.write_bytes(flood)
    tracemalloc.start()
    try:
        report = witness(path, copy_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 2 * len(flood), f"{peak} bytes held for a {len(flood)}-byte flood"
    assert report.tampered is (where == "over-the-prefix")
    assert report.summary.evaluations == 1


def test_the_kit_never_writes_a_ledger_past_the_cap(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kit refuses the record that would push the ledger past what the witness reads, so an
    honest team never reaches the cap -- and a ledger past it is a writer that bypassed the kit."""

    _begin(book)
    cap = len(path.read_bytes()) * 3
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", cap)
    with pytest.raises(LedgerError, match="full"):
        for _ in range(20):
            book.note("n" * 300)
    assert path.stat().st_size <= cap
    report = witness(path, copy_path)
    assert (report.oversized, report.broken) == (False, False)
    assert copy_path.read_bytes() == path.read_bytes()


def test_a_ledger_past_the_cap_is_disclosed_and_stays_disclosed(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review M1: past the cap nothing more is witnessed, so the count is frozen -- and that is
    disclosed like tampering, from then on, with when it happened and what was witnessed by then."""

    _begin(book, "alpha")
    cap = len(path.read_bytes()) * 3
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", cap)
    witness(path, copy_path)
    _begin(book, "beta")
    with path.open("ab") as handle:  # a writer that bypasses the kit pushes past the cap
        handle.write(b"x" * cap)

    report = witness(path, copy_path)
    assert (report.oversized, report.broken, report.tampered) == (True, True, False)
    assert report.copied == 1, "the record inside the cap is still witnessed"
    assert report.oversized_since == report.at
    assert "larger than" in report.detail

    path.write_bytes(copy_path.read_bytes())  # the excess was never witnessed; cutting it is not
    later = witness(path, copy_path)
    assert (later.oversized, later.broken, later.tampered) == (True, False, False)
    assert later.oversized_since == report.at
    assert "size cap earlier" in later.detail


def test_evaluations_is_every_begin_and_has_no_second_name(book: Ledger) -> None:
    """Review I3: the brief names one count, so it must be the safe one -- every begin, the
    deflated Sharpe's trial count. A second name would be a second number to pick wrongly."""

    _end(book, _begin(book, "alpha"))
    _begin(book, "beta")  # never ends
    summary = book.verify()
    assert (summary.evaluations, summary.completed, summary.orphaned) == (2, 1, 1)
    assert not hasattr(summary, "trials")
    with pytest.raises(ValueError, match="completed"):
        LedgerSummary(1, 2, 1, False, "inconsistent", completed=1, orphaned=0)
    with pytest.raises(ValueError, match="non-negative"):
        LedgerSummary(1, -1, 1, False, "negative", completed=0, orphaned=-1)


def test_an_end_holds_a_bounded_number_of_short_metric_names(path: Path, book: Ledger) -> None:
    """Review M2: the number of metrics and the length of each name are bounded."""

    ticket = _begin(book)
    before = path.read_bytes()
    too_many = {f"m{index}": 0.0 for index in range(ledger.MAX_METRICS + 1)}
    with pytest.raises(LedgerError, match="at most"):
        book.end(ticket, status="ok", metrics=too_many)
    with pytest.raises(LedgerError, match="metric names"):
        book.end(ticket, status="ok", metrics={"m" * (ledger.MAX_METRIC_NAME_CHARS + 1): 0.0})
    assert path.read_bytes() == before
    width = ledger.MAX_METRIC_NAME_CHARS
    at_the_bounds = {f"{index:0{width}d}": float(index) for index in range(ledger.MAX_METRICS)}
    book.end(ticket, status="ok", metrics=at_the_bounds)
    assert book.read()[1].body["metrics"] == at_the_bounds


def test_the_largest_records_the_rules_allow_still_fit_a_line(path: Path, book: Ledger) -> None:
    """Every record within the field bounds stays under MAX_RECORD_BYTES -- even with every text
    field full of characters that escape to twelve bytes each."""

    astral = "\U0001f600" * ledger.MAX_TEXT_CHARS
    ticket = book.begin(
        candidate_sha=_sha("alpha"),
        strategy_relpath=astral,
        window=astral,
        kit_sha=KIT_SHA,
        policy_sha=POLICY_SHA,
        mount_id=astral,
        label=astral,
    )
    stem = "\U0001f600" * (ledger.MAX_METRIC_NAME_CHARS - 4)
    metrics = {
        f"{stem}{index:04d}": -1.2345678901234567e-300 for index in range(ledger.MAX_METRICS)
    }
    book.end(ticket, status=astral, metrics=metrics)
    book.note(astral)
    longest = max(len(line) for line in path.read_bytes().splitlines())
    assert longest <= ledger.MAX_RECORD_BYTES
    assert [record.kind for record in book.read()] == ["begin", "end", "note"]


def test_nothing_is_written_that_a_read_would_refuse(
    path: Path, book: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each record goes through the reader before it is written, so a record the line bound would
    make unreadable -- were the bounds ever loosened out of step -- is refused, not written."""

    _begin(book, "alpha")
    before = path.read_bytes()
    monkeypatch.setattr(ledger, "MAX_RECORD_BYTES", len(before) + 50)
    with pytest.raises(LedgerError, match="longer than"):
        _begin(book, "beta", label="x" * 400)
    assert path.read_bytes() == before
    monkeypatch.undo()
    assert book.verify().broken is False


def test_a_line_past_the_record_bound_is_refused_unread(path: Path, copy_path: Path) -> None:
    """A line longer than any record can be is refused before it is decoded or parsed -- and the
    witness never even searches it for its end."""

    _valid_first(path)
    witness(path, copy_path)
    with path.open("ab") as handle:
        handle.write(b'{"pad":"' + b"x" * ledger.MAX_RECORD_BYTES + b'"}\n')

    summary = Ledger(path).verify()
    assert (summary.broken, summary.records) == (True, 1)
    assert "longer than" in summary.detail
    report = witness(path, copy_path)
    assert (report.broken, report.tampered, report.copied) == (True, False, 0)
    assert "longer than" in report.detail


def test_check_says_whether_a_ticket_names_an_open_begin(
    tmp_path: Path, path: Path, book: Ledger
) -> None:
    """Review M3: the engine's check against the file. True proves only that an open begin is in
    the team's file now -- the witness is the guarantee -- but every forgery that names no open
    begin is refused, and a ticket minted around its constructor proves nothing."""

    assert book.check(object()) is False
    ticket = _begin(book, "alpha")
    assert book.check(ticket) is True
    assert book.check(copy.copy(ticket)) is True
    assert book.check(object.__new__(LedgerTicket)) is False  # no fields at all
    minting = ledger._MINTING.set(True)
    try:
        stranger = LedgerTicket(sequence=9, begin_digest=_sha("x"))
    finally:
        ledger._MINTING.reset(minting)
    assert book.check(stranger) is False
    with pytest.raises(LedgerError, match="not a begin this ledger holds"):
        book.end(stranger, status="ok", metrics={})
    assert Ledger(tmp_path / "absent.jsonl").check(ticket) is False
    _end(book, ticket)
    assert book.check(ticket) is False, "an ended begin is not open"
    second = _begin(book, "beta")
    assert book.check(second) is True
    with path.open("ab") as handle:  # the ledger breaks *after* the ticket's begin verified
        handle.write(b"not a record\n")
    assert book.check(second) is False, "a ledger that does not verify vouches for nothing"


def test_evidence_keeps_only_the_first_and_the_latest_tampered_snapshot(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review M4: a team churning a tampered file cannot fill the organizer's disk."""

    _begin(book)
    witness(path, copy_path)
    snapshots = [f"tampered {index}\n".encode() for index in range(5)]
    for content in snapshots:
        path.write_bytes(content)
        assert witness(path, copy_path).tampered is True
    kept = ledger.evidence_dir(copy_path)
    assert sorted(item.name for item in kept.iterdir()) == [
        ledger.EVIDENCE_FIRST,
        ledger.EVIDENCE_LATEST,
    ]
    assert (kept / ledger.EVIDENCE_FIRST).read_bytes() == snapshots[0]
    assert (kept / ledger.EVIDENCE_LATEST).read_bytes() == snapshots[-1]

    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", 4096)
    path.write_bytes(b"z" * 100_000)
    witness(path, copy_path)
    assert (kept / ledger.EVIDENCE_LATEST).stat().st_size == 4096, "each snapshot is capped"


def test_new_witness_directories_and_the_findings_file_are_synced(
    tmp_path: Path, path: Path, book: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review M5: the sticky flags live in the findings file, so its creation -- and that of the
    team's witness directory -- must survive a crash."""

    out = tmp_path / "private" / "witness"
    copy_path = out / "team-01" / "ledger.jsonl"
    _begin(book)
    synced = _spy_on_fsync(monkeypatch)
    witness(path, copy_path)
    assert (out.resolve(), None) in synced, "<out>/team-01 was created but <out> not synced"
    synced.clear()
    path.unlink()  # tampering that leaves no evidence: only the findings file is created
    witness(path, copy_path)
    monkeypatch.undo()
    log = ledger.findings_path(copy_path).resolve()
    row = next(index for index, (target, _) in enumerate(synced) if target == log)
    # Synced right after the row: the state file's own sync of that directory comes later.
    assert synced[row + 1] == (copy_path.parent.resolve(), None), "the findings file was not synced"


def test_the_kit_ledger_is_the_jail_path_and_never_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review M6(a): one environment variable must not send the unmodified kit's evaluations to a
    file no witness reads."""

    monkeypatch.setenv("T8_LANE", str(tmp_path))
    assert Ledger().path == ledger.JAIL_LEDGER == Path("/work/official-trials.jsonl")
    assert not ledger.JAIL_LEDGER.is_relative_to(jail.JAIL_LANE)
    reads = [
        node.attr
        for node in ast.walk(ast.parse(Path(ledger.__file__).read_text()))
        if isinstance(node, ast.Attribute) and node.attr in ("environ", "environb", "getenv")
    ]
    assert reads == [], "the ledger module must not read the environment"


_DIES_AFTER_BEGIN = """
import os, sys
from pathlib import Path
from crypto_trade.tournament.v8 import ledger

ledger.Ledger(Path(sys.argv[1])).begin(
    candidate_sha="1" * 64,
    strategy_relpath="strategy/strategy.py",
    window="is",
    kit_sha="2" * 64,
    policy_sha="3" * 64,
    mount_id="is-fixture",
    label=None,
)
os.close(os.open("/dev/null", os.O_RDONLY))  # the data opens
os._exit(9)  # and the evaluation dies before its end
"""


def test_an_evaluation_that_dies_after_begin_is_still_counted(path: Path, copy_path: Path) -> None:
    """Review probe 2: a crash between begin and end leaves an orphan, counted on both sides."""

    child = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _DIES_AFTER_BEGIN, str(path)], capture_output=True, timeout=60
    )
    assert child.returncode == 9, child.stderr.decode()
    summary = Ledger(path).verify()
    assert (summary.evaluations, summary.completed, summary.orphaned) == (1, 0, 1)
    assert witness(path, copy_path).summary.evaluations == 1


def _swap(rows: list[dict], first: int, second: int) -> list[dict]:
    swapped = list(rows)
    swapped[first], swapped[second] = swapped[second], swapped[first]
    return swapped


def _relabel_third(rows: list[dict]) -> list[dict]:
    third = {**rows[2], "body": {**rows[2]["body"], "label": "renamed"}}
    return [*rows[:2], third, *rows[3:]]


PREFIX_REWRITES = {
    "truncate-at-a-record-boundary": lambda path: _write_rows(path, _rows(path)[:-2]),
    "truncate-mid-record": lambda path: path.write_bytes(path.read_bytes()[:-25]),
    "rewrite-middle": lambda path: _write_rows(path, _relabel_third(_rows(path))),
    "rewrite-middle-rechained": lambda path: _write_rows(
        path, _rechain(_relabel_third(_rows(path)))
    ),
    "duplicate-middle": lambda path: _write_rows(path, [*_rows(path)[:3], *_rows(path)[2:]]),
    "duplicate-middle-rechained": lambda path: _write_rows(
        path, _rechain([*_rows(path)[:3], *_rows(path)[2:]])
    ),
    "reorder": lambda path: _write_rows(path, _swap(_rows(path), 2, 4)),
    "reorder-rechained": lambda path: _write_rows(
        path, _rechain([_rows(path)[index] for index in (2, 3, 0, 1, 4, 5)])
    ),
    "drop-a-trial-rechained": lambda path: _write_rows(
        path, _rechain([*_rows(path)[:2], *_rows(path)[4:]])
    ),
}


@pytest.mark.parametrize("name", sorted(PREFIX_REWRITES))
def test_every_rewrite_of_the_witnessed_prefix_is_tampering(
    path: Path, book: Ledger, copy_path: Path, name: str
) -> None:
    """Review probe 3: whatever the team does to what was witnessed, the count stands."""

    for candidate in ("alpha", "beta", "gamma"):
        _end(book, _begin(book, candidate))
    witness(path, copy_path)
    PREFIX_REWRITES[name](path)

    report = witness(path, copy_path)
    assert report.tampered is True, report.detail
    assert report.summary.evaluations == 3


@pytest.mark.parametrize("depth", [100, 5_000, 100_000])
def test_a_deeply_nested_line_over_the_prefix_is_tampering_not_a_crash(
    path: Path, book: Ledger, copy_path: Path, depth: int
) -> None:
    """Review probe 5: describing a team's line never trusts it -- not even to be shallow."""

    _begin(book)
    witness(path, copy_path)
    path.write_bytes(b'{"sequence":1,"digest":' + b"[" * depth + b"]" * depth + b"}\n")
    assert witness(path, copy_path).tampered is True


# -- follow-up: bounded findings, the witness's memory, the checkpoint --------------------------


def test_a_team_literal_in_a_finding_is_clipped(path: Path, book: Ledger, copy_path: Path) -> None:
    """Re-review N2: a refusal can quote the team's own bytes -- here a 200 KiB number -- and the
    quote is clipped, so the team cannot grow the organizer's log or status with it."""

    _begin(book)
    witness(path, copy_path)
    literal = "1" + "0" * 200_000 + ".0e999"
    with path.open("ab") as handle:
        handle.write(b'{"sequence":[' + literal.encode() + b"]}\n")

    report = witness(path, copy_path)
    assert report.broken is True
    assert "more characters]" in report.detail
    assert len(report.detail) < 2 * ledger.MAX_LITERAL_CHARS
    rows = ledger.findings_path(copy_path).read_text().splitlines()
    assert max(len(row) for row in rows) < 4 * ledger.MAX_LITERAL_CHARS
    assert len(json.dumps(report.as_dict())) < 4 * ledger.MAX_LITERAL_CHARS


def test_the_findings_log_is_never_reread_while_the_state_file_agrees(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review N2: the sticky memory lives in a small state file; the log is append-only evidence,
    replayed only when the state file is missing or disagrees with it."""

    _begin(book)
    witness(path, copy_path)
    _empty(path)
    witness(path, copy_path)  # tampered: one row, and the memory of it
    path.write_bytes(copy_path.read_bytes())
    replays: list[Path] = []
    real_replay = ledger._replay_findings

    def counted(log: Path) -> ledger._Sticky:
        replays.append(log)
        return real_replay(log)

    monkeypatch.setattr(ledger, "_replay_findings", counted)
    for _ in range(3):
        assert witness(path, copy_path).tampered is True
    assert replays == [], "the log was re-read on the hot path"

    ledger.state_path(copy_path).unlink()  # the memory is gone: the log rebuilds it
    later = witness(path, copy_path)
    assert replays == [ledger.findings_path(copy_path)]
    assert later.tampered is True
    assert later.tampered_since is not None and "earlier" in later.detail


def _chained_notes(count: int) -> bytes:
    """``count`` valid, chained notes, written by hand -- the fastest way to a ledger near a cap."""

    lines, previous = [], GENESIS
    for sequence in range(1, count + 1):
        row = {
            "schema": SCHEMA,
            "sequence": sequence,
            "kind": "note",
            "body": {"text": f"note {sequence}", "noted_at": NOTED},
            "previous": previous,
        }
        row["digest"] = previous = _digest(row)
        lines.append(_canonical(row) + "\n")
    return "".join(lines).encode()


def test_a_checkpointed_copy_is_not_reverified_on_every_pass(
    path: Path, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review, on the 2-CPU host: a copy at the cap is verified once; a later pass verifies only
    what it copies -- unless asked to, or unless the copy is not the file the checkpoint was taken
    from."""

    data = _chained_notes(3000)
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", len(data))
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    parsed: list[int] = []
    real_parse = ledger._parse

    def counted(number: int, line: bytes) -> ledger.LedgerRecord:
        parsed.append(number)
        return real_parse(number, line)

    monkeypatch.setattr(ledger, "_parse", counted)

    def pass_cost(**options: bool) -> int:
        parsed.clear()
        witness(path, copy_path, **options)
        return len(parsed)

    assert pass_cost() == 3000, "the first pass verifies what it copies"
    assert pass_cost() == 0, "a copy at the cap costs nothing to re-witness"
    assert pass_cost(reverify=True) == 3000
    os.utime(copy_path)  # the copy's times move: it is no longer provably the checkpointed file
    assert pass_cost() == 3000
    assert pass_cost() == 0


def test_a_copy_changed_behind_the_checkpoint_is_still_caught(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    """A same-length edit of the organizer's copy moves its ctime, so the checkpoint is not trusted
    and the full verification refuses the damaged copy."""

    _end(book, _begin(book))
    witness(path, copy_path)
    data = copy_path.read_bytes()
    copy_path.write_bytes(data.replace(b'"window":"is"', b'"window":"IS"'))
    with pytest.raises(LedgerError, match="witness copy"):
        witness(path, copy_path)


def test_a_state_file_that_does_not_parse_falls_back_to_the_slow_path(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    _begin(book)
    witness(path, copy_path)
    _empty(path)
    witness(path, copy_path)
    ledger.state_path(copy_path).write_text("{not json")
    report = witness(path, copy_path)
    assert report.tampered is True
    assert report.summary.evaluations == 1


def _state_of(copy_path: Path) -> dict:
    return json.loads(ledger.state_path(copy_path).read_text())


def _lie(copy_path: Path, change) -> None:  # type: ignore[no-untyped-def]
    """Rewrite the state file's checkpoint, not the copy: the copy's signature still holds."""

    state = _state_of(copy_path)
    change(state["chain"])
    ledger.state_path(copy_path).write_text(json.dumps(state))


@pytest.mark.parametrize(
    "lie",
    [
        pytest.param(lambda chain: chain.update(head=_sha("elsewhere")), id="head"),
        pytest.param(lambda chain: chain.update(ended=[chain["open"][0][0]]), id="open-and-ended"),
        pytest.param(
            lambda chain: chain.update(open=[[str(chain["open"][0][0]), chain["open"][0][1]]]),
            id="sequence-as-text",
        ),
        pytest.param(lambda chain: chain.update(head="z" * 64), id="head-not-a-digest"),
    ],
)
def test_a_checkpoint_that_does_not_describe_the_copy_is_not_trusted(
    path: Path, book: Ledger, copy_path: Path, lie
) -> None:
    """The state file is the witness's own, but a checkpoint is trusted only when it describes the
    copy exactly: otherwise the copy is re-verified, and the witness goes on correctly."""

    ticket = _begin(book)
    witness(path, copy_path)
    _lie(copy_path, lie)
    _end(book, ticket)
    report = witness(path, copy_path)
    assert (report.copied, report.broken, report.tampered) == (1, False, False), report.detail
    assert report.summary.completed == 1


def test_an_empty_copy_checkpointed_with_a_head_is_not_trusted(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    witness(path, copy_path)  # the copy exists, empty
    state = _state_of(copy_path)
    state["chain"]["head"] = _sha("elsewhere")
    ledger.state_path(copy_path).write_text(json.dumps(state))
    _begin(book)
    report = witness(path, copy_path)
    assert (report.copied, report.broken) == (1, False), report.detail


def test_a_steady_pass_writes_nothing(path: Path, book: Ledger, copy_path: Path) -> None:
    _begin(book)
    witness(path, copy_path)
    state = ledger.state_path(copy_path).stat()
    witness(path, copy_path)
    after = ledger.state_path(copy_path).stat()
    assert (after.st_ino, after.st_mtime_ns) == (state.st_ino, state.st_mtime_ns)


def test_a_log_longer_than_the_state_file_remembers_is_replayed(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    """A pass that died between appending a finding and saving the state file leaves the two
    disagreeing; the log, the evidence, wins."""

    _begin(book)
    witness(path, copy_path)
    row = {
        "at": "2026-10-04T12:00:00.000000Z",
        "tampered": True,
        "broken": False,
        "oversized": False,
        "detail": "witnessed sequence 1 was edited",
        "team_sha256": None,
        "team_bytes": None,
        "witnessed": 1,
        "evidence": None,
    }
    with ledger.findings_path(copy_path).open("a") as handle:
        handle.write(json.dumps(row) + "\n")
    report = witness(path, copy_path)
    assert report.tampered is True
    assert report.tampered_since == row["at"]


def test_a_findings_detail_is_bounded_whatever_its_parts(
    path: Path, book: Ledger, copy_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _begin(book)
    witness(path, copy_path)
    monkeypatch.setattr(ledger, "MAX_DETAIL_CHARS", 40)
    _empty(path)
    report = witness(path, copy_path)
    assert "more characters]" in report.detail
    row = json.loads(ledger.findings_path(copy_path).read_text().splitlines()[-1])
    assert row["detail"].startswith(report.detail[:40])
    assert len(row["detail"]) < 100


def test_a_stale_evidence_snapshot_is_removed(path: Path, book: Ledger, copy_path: Path) -> None:
    """A pass killed mid-stream leaves its snapshot; with a new pid every timer pass, nothing else
    would ever reclaim it."""

    _begin(book)
    witness(path, copy_path)
    stale = ledger.evidence_dir(copy_path) / ".incoming.4242.part"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"x" * 1024)
    witness(path, copy_path)
    assert not stale.exists()


def test_an_edit_that_keeps_the_digest_field_says_so(
    path: Path, book: Ledger, copy_path: Path
) -> None:
    _begin(book)
    witness(path, copy_path)
    rows = _rows(path)
    rows[0]["body"]["window"] = "is-edited"  # the digest field left as it was
    _write_rows(path, rows)
    assert "digest field kept" in witness(path, copy_path).detail


# -- the witness script ---------------------------------------------------------------------------


def _cli():
    script = Path(__file__).resolve().parents[2] / "scripts" / "top40v8_ledger_witness.py"
    spec = importlib.util.spec_from_file_location("top40v8_ledger_witness_under_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stage(tmp_path: Path, mapping: dict[str, str]) -> tuple[Path, Path]:
    """Production host layout: private stage, required empty host ledger, separate lane."""

    stage_root = tmp_path / "stage"
    for token in mapping:
        stage = stage_root / token
        (stage / "lane").mkdir(parents=True)
        stage.chmod(0o700)
        (stage / "lane").chmod(0o700)
        (stage / ledger.OFFICIAL_LEDGER).touch(mode=0o600)
    stage_map = tmp_path / "private" / "stage-map.json"
    stage_map.parent.mkdir(parents=True, exist_ok=True)
    stage_map.write_text(json.dumps(mapping))
    return stage_root, stage_map


def _host_ledger(stage_root: Path, token: str) -> Ledger:
    return Ledger(stage_root / token / ledger.OFFICIAL_LEDGER)


def _run(stage_root: Path, stage_map: Path, out: Path, *extra: str) -> int:
    return _cli().main(
        ["--stage-map", str(stage_map), "--out", str(out), "--stage-root", str(stage_root), *extra]
    )


def test_cli_once_witnesses_every_team_in_the_stage_map(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01", "tok-c3d4": "team-02"})
    team_01 = _host_ledger(stage_root, "tok-a1b2")
    _end(team_01, _begin(team_01, "alpha"))
    _begin(team_01, "beta")
    out = tmp_path / "witness"

    assert _run(stage_root, stage_map, out, "--once") == 0

    copy_01 = out / "team-01" / "ledger.jsonl"
    assert copy_01.read_bytes() == team_01.path.read_bytes()
    assert (out / "team-02" / "ledger.jsonl").read_bytes() == b""
    status = json.loads((out / "status.json").read_text())
    assert status["teams"]["team-01"]["summary"]["evaluations"] == 2
    assert status["teams"]["team-01"]["copied"] == 3
    assert status["teams"]["team-02"]["summary"]["evaluations"] == 0
    assert "tok-a1b2" not in (out / "status.json").read_text(), "tokens stay in the private map"


def test_cli_host_divergence_is_an_organizer_error_preserving_other_teams(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01", "tok-c3d4": "team-02"})
    team_01 = _host_ledger(stage_root, "tok-a1b2")
    _begin(team_01)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0

    team_01.path.write_bytes(b"")
    assert _run(stage_root, stage_map, out, "--once") == 1
    status = json.loads((out / "status.json").read_text())
    assert "team-01" in status["errors"] and "team-01" not in status["teams"]
    assert status["tampered"] == []
    assert status["teams"]["team-02"]["tampered"] is False
    assert Ledger(out / "team-01" / "ledger.jsonl").verify().evaluations == 1


def test_cli_broken_host_chain_is_an_organizer_error(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    team_01 = _host_ledger(stage_root, "tok-a1b2")
    _begin(team_01)
    with team_01.path.open("ab") as handle:
        handle.write(b"not a record\n")
    assert _run(stage_root, stage_map, tmp_path / "witness", "--once") == 1


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("{not json", id="not-json"),
        pytest.param('["tok-a1b2", "team-01"]', id="not-an-object"),
        pytest.param('{"../escape": "team-01"}', id="unsafe-token"),
        pytest.param('{"tok-a1b2": "../team-01"}', id="unsafe-team"),
        pytest.param('{"tok-a1b2": 1}', id="team-not-a-string"),
        pytest.param('{"tok-a1b2": "team-01", "tok-c3d4": "team-01"}', id="duplicate-team"),
    ],
)
def test_cli_refuses_a_malformed_stage_map(tmp_path: Path, content: str) -> None:
    stage_root, stage_map = _stage(tmp_path, {})
    stage_map.write_text(content)
    # Every lane the map names exists and can be entered, so only the map's own rules refuse it.
    try:
        named = json.loads(content)
    except ValueError:
        named = {}
    for token in named if isinstance(named, dict) else ():
        (stage_root / token / "lane").mkdir(parents=True, exist_ok=True)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 1
    assert not (out / "status.json").exists()
    assert not (tmp_path / "team-01").exists(), "nothing was witnessed outside --out"


def test_cli_refuses_a_missing_stage_map(tmp_path: Path) -> None:
    stage_root = tmp_path / "stage"
    stage_root.mkdir()
    assert _run(stage_root, tmp_path / "absent.json", tmp_path / "witness", "--once") == 1


@pytest.mark.parametrize(
    "arguments",
    # --cycles beside the negative interval, so a missing check fails fast instead of looping.
    [("--cycles", "0"), ("--interval", "-1", "--cycles", "2"), ("--once", "--cycles", "2")],
    ids=["no-cycles", "negative-interval", "once-and-cycles"],
)
def test_cli_refuses_meaningless_modes(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    with pytest.raises(SystemExit) as refused:
        _run(stage_root, stage_map, tmp_path / "witness", *arguments)
    assert refused.value.code == 2
    assert not (tmp_path / "witness").exists()


def test_cli_keeps_witnessing_the_other_teams_when_one_copy_is_broken(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01", "tok-c3d4": "team-02"})
    for token in ("tok-a1b2", "tok-c3d4"):
        _begin(_host_ledger(stage_root, token))
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0
    (out / "team-01" / "ledger.jsonl").write_bytes(b"corrupted\n")
    _begin(_host_ledger(stage_root, "tok-c3d4"), "beta")

    assert _run(stage_root, stage_map, out, "--once") == 1
    status = json.loads((out / "status.json").read_text())
    assert "witness copy" in status["errors"]["team-01"]
    assert status["teams"]["team-02"]["copied"] == 1


def test_cli_loops_for_the_requested_cycles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    _begin(_host_ledger(stage_root, "tok-a1b2"))
    out = tmp_path / "witness"

    assert _run(stage_root, stage_map, out, "--cycles", "3", "--interval", "0") == 0
    printed = capsys.readouterr().out
    assert len(re.findall(r"cycle \d+", printed)) == 3
    assert (
        json.loads((out / "status.json").read_text())["teams"]["team-01"]["summary"]["evaluations"]
        == 1
    )


def test_cli_host_alias_and_divergence_both_remain_organizer_errors(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01", "tok-c3d4": "team-02"})
    books = [_host_ledger(stage_root, token) for token in ("tok-a1b2", "tok-c3d4")]
    for book in books:
        _begin(book)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0
    preserved = [(out / team / "ledger.jsonl").read_bytes() for team in ("team-01", "team-02")]
    books[0].path.unlink()
    books[0].path.symlink_to(out / "team-01" / "ledger.jsonl")
    books[1].path.write_bytes(b"")
    assert _run(stage_root, stage_map, out, "--once") == 1
    status = json.loads((out / "status.json").read_text())
    assert set(status["errors"]) == {"team-01", "team-02"}
    assert status["teams"] == {} and status["tampered"] == []
    assert [
        (out / team / "ledger.jsonl").read_bytes() for team in ("team-01", "team-02")
    ] == preserved


def test_cli_reports_copy_damage_and_host_damage_together(tmp_path: Path) -> None:
    """Review I2: an organizer error and a team's tampering in one pass are both in the code."""

    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01", "tok-c3d4": "team-02"})
    for token in ("tok-a1b2", "tok-c3d4"):
        _begin(_host_ledger(stage_root, token))
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0
    (out / "team-01" / "ledger.jsonl").write_bytes(b"corrupted\n")  # organizer-side damage
    _host_ledger(stage_root, "tok-c3d4").path.write_bytes(b"")  # and a team's tampering
    assert _run(stage_root, stage_map, out, "--once") == 1


def test_cli_host_size_overflow_remains_an_organizer_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    team_01 = _host_ledger(stage_root, "tok-a1b2")
    _begin(team_01)
    original = team_01.path.read_bytes()
    monkeypatch.setattr(ledger, "MAX_TEAM_LEDGER_BYTES", len(original) * 3)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0
    with team_01.path.open("ab") as handle:
        handle.write(b"x" * len(original) * 3)
    assert _run(stage_root, stage_map, out, "--once") == 1
    team_01.path.write_bytes(original)
    assert _run(stage_root, stage_map, out, "--once") == 1
    assert "team-01" in json.loads((out / "status.json").read_text())["errors"]


@pytest.mark.parametrize("layout", ["out-inside-stage", "stage-inside-out", "the-same"])
def test_cli_refuses_a_witness_root_that_overlaps_the_stage_root(
    tmp_path: Path, layout: str
) -> None:
    """Review I2: checked once, at startup -- the witness's copies and evidence must be out of
    every team's reach."""

    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    _begin(_host_ledger(stage_root, "tok-a1b2"))
    out = {
        "out-inside-stage": stage_root / "witness",
        "stage-inside-out": tmp_path,
        "the-same": stage_root,
    }[layout]
    before = sorted(str(item) for item in tmp_path.rglob("*"))
    assert _run(stage_root, stage_map, out, "--once") == 1
    assert sorted(str(item) for item in tmp_path.rglob("*")) == before, "nothing is written"


def test_cli_keeps_the_team_bits_when_the_status_file_cannot_be_written(tmp_path: Path) -> None:
    """Re-review N1: an organizer error adds its bit; it never replaces a team's."""

    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    team_01 = _host_ledger(stage_root, "tok-a1b2")
    _begin(team_01)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0
    (out / "status.json").unlink()
    (out / "status.json").mkdir()  # the status file cannot be replaced
    team_01.path.write_bytes(b"")
    assert _run(stage_root, stage_map, out, "--once") == 1
    assert list(out.glob(".status.json.*.part")) == [], "the temporary was not left behind"


@pytest.mark.parametrize("all_lanes", [False, True])
def test_cli_untraversable_lanes_cannot_suppress_official_witnessing(
    tmp_path: Path, all_lanes: bool
) -> None:
    tokens = {"tok-a1b2": "team-01", "tok-c3d4": "team-02"}
    stage_root, stage_map = _stage(tmp_path, tokens)
    for token in tokens:
        _begin(_host_ledger(stage_root, token))
    lanes = [stage_root / token / "lane" for token in tokens]
    selected = lanes if all_lanes else lanes[:1]
    for lane in selected:
        lane.chmod(0)
    try:
        out = tmp_path / "witness"
        assert _run(stage_root, stage_map, out, "--once") == 0
    finally:
        for lane in selected:
            lane.chmod(0o700)
    status = json.loads((out / "status.json").read_text())
    assert status["tampered"] == [] and status["errors"] == {}
    assert all(v["summary"]["evaluations"] == 1 for v in status["teams"].values())


@pytest.mark.parametrize("slip", ["missing", "directory", "symlink", "fifo", "hardlink", "public"])
def test_cli_invalid_host_source_is_an_error_and_never_uses_a_valid_lane_decoy(
    tmp_path: Path, slip: str
) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01", "tok-c3d4": "team-02"})
    _begin(_host_ledger(stage_root, "tok-a1b2"))
    stage = stage_root / "tok-c3d4"
    decoy = Ledger(stage / "lane" / ledger.LANE_LEDGER)
    _end(decoy, _begin(decoy, "forged"))
    host = stage / ledger.OFFICIAL_LEDGER
    host.unlink()
    if slip == "directory":
        host.mkdir()
    elif slip == "symlink":
        host.symlink_to(decoy.path)
    elif slip == "fifo":
        os.mkfifo(host, 0o600)
    elif slip == "hardlink":
        os.link(decoy.path, host)
    elif slip == "public":
        host.touch(mode=0o644)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 1
    status = json.loads((out / "status.json").read_text())
    assert "team-02" in status["errors"] and status["tampered"] == []
    assert "team-02" not in status["teams"] and not (out / "team-02").exists()
    assert status["teams"]["team-01"]["copied"] == 1


@pytest.mark.parametrize(
    "slip, says",
    [
        ("stage-root-missing", "the stage root cannot be reached"),
        ("stage-root-untraversable", "the stage root is not a directory the witness can traverse"),
        ("out-is-a-file", "--out cannot be created"),
        ("out-unwritable", "--out is not a directory the witness can write"),
    ],
)
def test_cli_refuses_a_pass_the_organizers_side_cannot_carry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], slip: str, says: str
) -> None:
    """The organizer's side -- stage root, ``--out`` -- refuses the whole pass, and says which."""

    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    _begin(_host_ledger(stage_root, "tok-a1b2"))
    out = tmp_path / "witness"
    root = tmp_path / "no-such-stage" if slip == "stage-root-missing" else stage_root
    if slip == "stage-root-untraversable":
        stage_root.chmod(0o600)
    elif slip == "out-is-a-file":
        out.write_text("")
    elif slip == "out-unwritable":
        out.mkdir()
        out.chmod(0o500)
    try:
        assert _run(root, stage_map, out, "--once") == 1
    finally:
        stage_root.chmod(0o700)
        if out.is_dir():
            out.chmod(0o700)
    assert says in capsys.readouterr().out
    assert not (out.is_dir() and (out / "status.json").exists()), "nothing was witnessed"


def test_cli_files_a_late_team_without_a_host_ledger_as_an_error(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    _begin(_host_ledger(stage_root, "tok-a1b2"))
    out = tmp_path / "witness"
    late = stage_root / "tok-c3d4"
    late.mkdir()  # provisioned without its lane, then mapped while the witness loops
    calls: list[int] = []
    cli = _cli()
    real_run_pass = cli.run_pass

    def map_late(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(1)
        if len(calls) == 2:
            stage_map.write_text(json.dumps({"tok-a1b2": "team-01", "tok-c3d4": "team-02"}))
        return real_run_pass(*args, **kwargs)

    cli.run_pass = map_late
    try:
        code = cli.main(
            [
                "--stage-map",
                str(stage_map),
                "--out",
                str(out),
                "--stage-root",
                str(stage_root),
                "--cycles",
                "3",
                "--interval",
                "0",
            ]
        )
    finally:
        cli.run_pass = real_run_pass
    status = json.loads((out / "status.json").read_text())
    assert code == 1
    assert "team-02" in status["errors"] and "team-02" not in status["teams"]
    assert status["tampered"] == []
    assert not (out / "team-02").exists()


def test_cli_removes_status_temporaries_of_dead_processes_only(tmp_path: Path) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    out = tmp_path / "witness"
    out.mkdir()
    dead = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],  # noqa: S603
        capture_output=True,
        text=True,
        check=True,
    )
    stale = out / f".status.json.{dead.stdout.strip()}.part"
    live = out / f".status.json.{os.getppid()}.part"
    stale.write_text("{}")
    live.write_text("{}")
    assert _run(stage_root, stage_map, out, "--once") == 0
    assert not stale.exists()
    assert live.exists(), "a running process's temporary is not ours to remove"


def test_cli_reverifies_on_request_and_on_a_loops_first_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    team_01 = _host_ledger(stage_root, "tok-a1b2")
    for candidate in ("alpha", "beta", "gamma"):
        _begin(team_01, candidate)
    out = tmp_path / "witness"
    assert _run(stage_root, stage_map, out, "--once") == 0
    parsed: list[int] = []
    real_parse = ledger._parse

    def counted(number: int, line: bytes) -> ledger.LedgerRecord:
        parsed.append(number)
        return real_parse(number, line)

    monkeypatch.setattr(ledger, "_parse", counted)
    costs = []
    for options in (("--once",), ("--once", "--reverify"), ("--cycles", "2", "--interval", "0")):
        parsed.clear()
        assert _run(stage_root, stage_map, out, *options) == 0
        costs.append(len(parsed))
    assert costs == [0, 3, 3], "--once trusts the checkpoint; --reverify and a loop's start do not"


def test_real_witness_cli_authenticates_only_host_tickets_and_counts_every_host_begin(
    tmp_path: Path,
) -> None:
    from crypto_trade.tournament.v8 import evaluate, kit
    from crypto_trade.tournament.v8 import round as rounds

    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    host = _host_ledger(stage_root, "tok-a1b2")
    decoy = Ledger(stage_root / "tok-a1b2" / "lane" / ledger.LANE_LEDGER)

    def trial(book: Ledger, name: str):
        ticket = book.begin(
            candidate_sha=_sha(name),
            strategy_relpath="strategy.py",
            window=kit.FULL_WINDOW,
            kit_sha=KIT_SHA,
            policy_sha=POLICY_SHA,
            mount_id="fixture-mount",
            label=None,
        )
        end = book.end(ticket, status="ok", metrics={})
        return {
            "candidate_sha": _sha(name),
            "ledger_begin": {"sequence": ticket.sequence, "digest": ticket.begin_digest},
            "ledger_end": {"sequence": end.sequence, "digest": end.digest},
            "expected": {
                "kit_sha256": KIT_SHA,
                "policy_sha256": POLICY_SHA,
                "mount_id": "fixture-mount",
            },
        }

    genuine = trial(host, "genuine")
    _begin(host, "orphan")
    trial(host, "second-genuine")
    forged = trial(decoy, "forged")
    assert decoy.verify().completed == 1, "the decoy must itself be cryptographically valid"
    out = tmp_path / "witness"
    witness_cli = rounds.CliWitness(stage_map, out, stage_root=stage_root)
    assert rounds.judge_receipt(genuine, "team-01", witness_out=out, complete=set()) is None
    assert witness_cli(reverify=True) == 0
    status, _ = rounds.witness_status(out)
    assert status is not None
    complete = rounds.fully_witnessed(0, status)
    copied = rounds.witness_copy(out, "team-01")
    assert copied.read_bytes() == host.path.read_bytes() != decoy.path.read_bytes()
    assert rounds.judge_receipt(genuine, "team-01", witness_out=out, complete=complete)[:2] == (
        True,
        True,
    )
    assert rounds.judge_receipt(forged, "team-01", witness_out=out, complete=complete)[:2] == (
        False,
        False,
    )
    assert evaluate.witnessed_trials(out, "team-01") == 3
    preserved = copied.read_bytes()
    host.path.unlink()
    assert witness_cli() == 1
    status, _ = rounds.witness_status(out)
    assert status["tampered"] == [] and "team-01" in status["errors"]
    assert copied.read_bytes() == preserved
    assert (
        rounds.judge_receipt(
            forged, "team-01", witness_out=out, complete=rounds.fully_witnessed(1, status)
        )
        is None
    )


@pytest.mark.parametrize("kind", ["fifo", "locked"])
def test_real_witness_cli_never_opens_or_waits_for_lane_ledger(tmp_path: Path, kind: str) -> None:
    from crypto_trade.tournament.v8 import round as rounds

    stage_root, stage_map = _stage(tmp_path, {"tok-a1b2": "team-01"})
    host = _host_ledger(stage_root, "tok-a1b2")
    _begin(host)
    decoy = stage_root / "tok-a1b2" / "lane" / ledger.LANE_LEDGER
    fd = None
    if kind == "fifo":
        os.mkfifo(decoy, 0o600)
    else:
        _begin(Ledger(decoy))
        fd = os.open(decoy, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        out = tmp_path / "witness"
        started = time.monotonic()
        assert rounds.CliWitness(stage_map, out, stage_root=stage_root, timeout=4)() == 0
        assert time.monotonic() - started < ledger.WITNESS_LOCK_TIMEOUT_SECONDS
        assert rounds.witness_copy(out, "team-01").read_bytes() == host.path.read_bytes()
    finally:
        if fd is not None:
            os.close(fd)


def test_required_host_source_vanishing_after_preflight_is_not_a_healthy_empty_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    stage_root, _ = _stage(tmp_path, {"tok-a1b2": "team-01"})
    host = _host_ledger(stage_root, "tok-a1b2")
    cli = _cli()
    preflight = cli.preflight({"tok-a1b2": "team-01"}, stage_root)
    host.path.unlink()
    code, status = cli.run_pass(
        {"tok-a1b2": "team-01"}, stage_root=stage_root, out=tmp_path / "witness", sources=preflight
    )
    assert code == 1 and "team-01" in status["errors"]
    assert status["teams"] == {} and status["tampered"] == []
