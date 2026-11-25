import pytest

from crypto_trade.tournament.v9.budgets import BudgetExceeded, ResearchLedger
from crypto_trade.tournament.v9.policy import POLICY


def ledger(tmp_path):
    clock = [1000.0]
    store = ResearchLedger(tmp_path / "ledger.sqlite", now=lambda: clock[0])
    store.preregister(
        "team-01",
        dict(hypothesis="test", falsifier="test", robustness=[{}] * 4, ablations=[{}] * 2),
    )
    store.approve_preregistration("team-01", "synthetic organizer controls review")
    store.start("team-01")
    return store, clock


def test_token_reservations_include_cached_input_and_survive_reopen(tmp_path):
    store, clock = ledger(tmp_path)
    store.reserve_inference("team-01", "req1", input_bound=200000, maximum_output=40000)
    with pytest.raises(BudgetExceeded):
        store.reserve_inference("team-01", "req2", input_bound=1, maximum_output=1)
    store = ResearchLedger(store.path, now=lambda: clock[0])
    store.reconcile_inference("req1", input_tokens=200000, output_tokens=40000)
    store.reconcile_inference("req1", input_tokens=200000, output_tokens=40000)
    assert store.status("team-01")["tokens_used"] == 240000
    with pytest.raises(BudgetExceeded):
        store.reserve_inference(
            "team-01",
            "req2",
            input_bound=POLICY.evidence.input_output_tokens - 240000,
            maximum_output=1,
        )


def test_roles_share_one_clock_and_credits_never_restore_tokens(tmp_path):
    store, clock = ledger(tmp_path)
    clock[0] += 3600
    with pytest.raises(BudgetExceeded):
        store.begin_configuration("team-01", "main", "main")
    store.credit_incident("team-01", "outage", 60, "verified upstream outage")
    assert store.status("team-01")["active_seconds"] == 3540
    store.credit_incident("team-01", "outage", 60, "verified upstream outage")
    assert store.status("team-01")["active_seconds"] == 3540


def test_tickets_immutable_main_and_reserved_postfreeze_checks(tmp_path):
    store, clock = ledger(tmp_path)
    for i in range(5):
        store.begin_configuration("team-01", str(i), "main")
        store.finish_configuration("team-01", str(i), {"value": i})
    with pytest.raises(BudgetExceeded):
        store.begin_configuration("team-01", "sixth", "main")
    with pytest.raises(BudgetExceeded):
        store.begin_configuration("team-01", "r0", "robustness")
    store.freeze("team-01", "4")
    clock[0] += 99999
    for i in range(4):
        store.begin_configuration("team-01", "r" + str(i), "robustness")
    for i in range(2):
        store.begin_configuration("team-01", "a" + str(i), "ablation")
    with pytest.raises(BudgetExceeded):
        store.freeze("team-01", "3")
    with pytest.raises(BudgetExceeded):
        store.reserve_inference("team-01", "extra", input_bound=1, maximum_output=1)
    assert sum(store.status("team-01")["configurations"].values()) == 11


def test_orphaned_begin_does_not_mint_another_ticket(tmp_path):
    store, _ = ledger(tmp_path)
    for _ in range(3):
        store.begin_configuration("team-01", "same", "main")
    assert store.status("team-01")["configurations"]["main"] == 1
    store.finish_configuration("team-01", "same", {"score": 0})
    with pytest.raises(ValueError):
        store.finish_configuration("team-01", "same", {"score": 1})


def test_clock_must_run_and_slots_are_bounded(tmp_path):
    store, _ = ledger(tmp_path)
    store.start("team-02")
    with pytest.raises(BudgetExceeded):
        store.start("team-03")
    store.stop("team-01")
    with pytest.raises(BudgetExceeded):
        store.reserve_inference("team-01", "req", input_bound=1, maximum_output=1)


def test_diagnostics_cannot_reuse_already_observed_main(tmp_path):
    store, _ = ledger(tmp_path)
    store.begin_configuration("team-01", "main", "main")
    store.finish_configuration("team-01", "main", {"value": 1})
    store.freeze("team-01", "main")
    with pytest.raises(BudgetExceeded):
        store.begin_configuration("team-01", "main", "robustness")


def test_begun_main_cannot_restart_after_freeze(tmp_path):
    store, _ = ledger(tmp_path)
    store.begin_configuration("team-01", "done", "main")
    store.finish_configuration("team-01", "done", {})
    store.begin_configuration("team-01", "orphan", "main")
    store.freeze("team-01", "done")
    with pytest.raises(BudgetExceeded):
        store.begin_configuration("team-01", "orphan", "main")


def test_transport_rate_ledger_survives_restart(tmp_path):
    store, clock = ledger(tmp_path)
    for _ in range(8):
        store.admit_request("team-01", 100)
    reopened = ResearchLedger(store.path, now=lambda: clock[0])
    with pytest.raises(BudgetExceeded):
        reopened.admit_request("team-01", 100)
    clock[0] += 0.25
    reopened.admit_request("team-01", 100)


@pytest.mark.parametrize("stamp", [float("nan"), float("inf"), True, -1.0, 1001.0])
def test_explicit_host_segment_timestamps_cannot_be_invalid_or_future(tmp_path, stamp):
    store = ResearchLedger(tmp_path / "ledger.sqlite", now=lambda: 1000.0)
    with pytest.raises(ValueError, match="host segment timestamps"):
        store.start("team-01", started_at=stamp)
    store.start("team-01", started_at=999.0)
    with pytest.raises(ValueError, match="host segment timestamps"):
        store.stop("team-01", ended_at=stamp)
    assert store.status("team-01")["running"]


def test_explicit_host_segment_timestamps_do_not_regress_or_credit_idle_time(tmp_path):
    now = [1000.0]
    store = ResearchLedger(tmp_path / "ledger.sqlite", now=lambda: now[0])
    with pytest.raises(ValueError, match="idle or previously credited"):
        store.credit_incident("team-01", "idle", 1, "unit idle rejection")
    store.start("team-01", started_at=995.0)
    with pytest.raises(ValueError, match="cannot change its start"):
        store.start("team-01", started_at=996.0)
    store.stop("team-01", ended_at=999.0)
    assert store.status("team-01")["active_seconds"] == 4
    reopened = ResearchLedger(store.path, now=lambda: now[0])
    with pytest.raises(BudgetExceeded, match="moved backwards"):
        reopened.start("team-01", started_at=998.0)
    with pytest.raises(BudgetExceeded, match="moved backwards"):
        reopened.stop("team-01", ended_at=998.0)
    reopened.start("team-01", started_at=999.0)
    now[0] = 1001.0
    reopened.stop("team-01", ended_at=1001.0)
    assert reopened.status("team-01")["active_seconds"] == 6


def test_two_clocks_share_actual_intervals_despite_unequal_processing_overhead(tmp_path):
    import time

    from crypto_trade.tournament.v9.clock import BudgetClock

    now = [time.time()]
    ledger = ResearchLedger(tmp_path / "ledger.sqlite", now=lambda: now[0])
    clock = BudgetClock(
        tmp_path / "clock.json", team="team-01", round_id="research", budget_seconds=3600
    )
    start = now[0]
    now[0] += 9  # real host work between choosing the shared start and persisting it
    ledger.start("team-01", started_at=start)
    clock.start_segment("one", start)
    end = start + 1200
    now[0] = end + 11  # receipt handling and durable clock writes do not extend the interval
    closed = clock.end_segment(end, stall_seconds=20)
    ledger.stop("team-01", ended_at=end)
    ledger.credit_incident("team-01", "one", closed.credited_s, "unit verified stall")
    assert ledger.status("team-01")["active_seconds"] == closed.charged_s == 1180
    start = now[0]
    now[0] += 7
    ledger.start("team-01", started_at=start)
    clock.start_segment("two", start)
    now[0] = start + 2420
    with pytest.raises(BudgetExceeded):
        ledger.reserve_inference("team-01", "expired", input_bound=1, maximum_output=1)
    end = now[0]
    now[0] += 13
    clock.end_segment(end, stall_seconds=0)
    ledger.stop("team-01", ended_at=end)
    assert ledger.status("team-01")["active_seconds"] == 3600
    assert sum(segment.charged_s for segment in clock.segments) == 3600
    assert clock.peek(now[0])["remaining_seconds"] == 0
    with pytest.raises(BudgetExceeded):
        ledger.start("team-01")
