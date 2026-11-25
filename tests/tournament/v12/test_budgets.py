import hashlib

import pytest

from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v12.budgets import ResearchLedger
from crypto_trade.tournament.v12.policy import ResearchLimits


def identity(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def ledger(tmp_path, clock):
    return ResearchLedger(
        tmp_path / "ledger",
        limits=ResearchLimits(),
        binding={"organizer_fixture": "v12"},
        synthetic=True,
        now=lambda: clock[0],
    )


def complete(book, value, *, kind="main", number=1):
    ticket = book.begin_configuration("team-01", number, identity(value), kind)
    if ticket["status"] == "begun":
        book.finish_configuration(
            "team-01",
            number,
            identity(value),
            status="complete",
            result_sha256=identity("result" + str(value)),
        )
    return ticket


def test_flexible_ticket_budget_reserves_six_diagnostics(tmp_path):
    book = ledger(tmp_path, [100.0])
    book.start("team-01", 1)
    for n in range(18):
        complete(book, n)
    with pytest.raises(BudgetExceeded, match="six"):
        complete(book, 19)
    book.checkpoint_main("team-01", 1, identity(17))
    for n in range(6):
        complete(book, "diagnostic" + str(n), kind="robustness" if n < 4 else "ablation")
    book.finish_checkpoint("team-01", 1, identity(17))
    assert book.diagnostic_main("team-01", 1) is None
    with book.transaction() as db:
        assert db.execute("SELECT count(DISTINCT identity) FROM tickets").fetchone()[0] == 24


def test_checkpoint_allows_research_after_diagnostics_and_keeps_old_results(tmp_path):
    clock = [100.0]
    book = ledger(tmp_path, clock)
    book.start("team-01", 1)
    complete(book, "first")
    book.checkpoint_main("team-01", 1, identity("first"))
    with pytest.raises(BudgetExceeded, match="checkpoint"):
        complete(book, "revision")
    complete(book, "variant", kind="robustness")
    book.finish_checkpoint("team-01", 1, identity("first"))
    clock[0] += 15
    complete(book, "revision")
    book.freeze_main("team-01", 1, identity("revision"))
    book.close_round("team-01", 1)
    book.start("team-01", 2)
    assert complete(book, "first", number=2)["status"] == "cached"
    with book.transaction() as db:
        assert db.execute("SELECT count(DISTINCT identity) FROM tickets").fetchone()[0] == 3
    assert book.snapshot("team-01")["active_seconds"] == 15


def test_two_hour_clock_and_unknown_usage_survive_reopening(tmp_path):
    clock = [100.0]
    book = ledger(tmp_path, clock)
    book.start("team-01", 1)
    for n in range(2):
        book.reserve_inference("team-01", 1, str(n), input_bound=750_000, maximum_output=10)
        book.settle_inference(str(n), input_tokens=750_000, output_tokens=5)
    with book.transaction() as db:
        assert book._resources(db, "team-01")[0] == 1_500_010
    book.reserve_inference("team-01", 1, "unknown", input_bound=10, maximum_output=10)
    clock[0] = 110
    book.mark_unknown("unknown")
    reopened = ledger(tmp_path, clock)
    with pytest.raises(BudgetExceeded):
        reopened.start("team-01", 1)
    reopened.settle_inference("unknown", input_tokens=10, output_tokens=1)
    reopened.start("team-01", 1)
    clock[0] = 3700
    with pytest.raises(BudgetExceeded):
        reopened.reserve_inference("team-01", 1, "late", input_bound=1, maximum_output=1)
    reopened.close_round("team-01", 1)
    reopened.start("team-01", 2)
    clock[0] = 7300
    with pytest.raises(BudgetExceeded):
        reopened.reserve_inference("team-01", 2, "late2", input_bound=1, maximum_output=1)
