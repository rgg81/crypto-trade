"""Canonical organizer events, rate stalls and receipts.

Actual app-server startup gates are tested independently.
"""

import dataclasses
import json
import math
from pathlib import Path

import pytest

from crypto_trade.tournament.v8 import streams
from crypto_trade.tournament.v8.policy import POLICY

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "top40v8" / "streams"


def _lines(name: str) -> list[str]:
    return (FIXTURES / name).read_text(encoding="utf-8").splitlines()


def _events(name: str) -> list[dict]:
    events = [streams.parse_line(line) for line in _lines(name)]
    assert all(event is not None for event in events)
    return events  # type: ignore[return-value]


def _init(**changes) -> streams.InitInfo:
    good = streams.InitInfo.from_event(_events("happy.jsonl")[0])
    return dataclasses.replace(good, **changes)


def test_parse_line_accepts_objects_and_rejects_everything_else():
    assert streams.parse_line('{"type": "assistant"}\n') == {"type": "assistant"}
    assert streams.parse_line("") is None
    assert streams.parse_line("   \n") is None
    assert streams.parse_line("not json at all") is None
    assert streams.parse_line("[1, 2, 3]") is None
    assert streams.parse_line('"a string"') is None
    assert streams.parse_line('{"no_type": 1}') is None
    assert streams.parse_line('{"type": 7}') is None


def test_event_kind_names_system_subtypes():
    events = _events("rate_limited.jsonl")
    kinds = [streams.event_kind(event) for event in events]
    assert kinds[0] == "system/init"
    assert "rate_limit_event" in kinds
    assert "system/api_retry" in kinds
    assert kinds[-1] == "result"


def _event(kind: str, **extra) -> dict:
    if kind == "rejected":
        return {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}
    if kind == "warning":
        return {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning"}}
    if kind == "retry":
        return {"type": "system", "subtype": "api_retry", "attempt": 1, "error_status": 429}
    if kind == "assistant":
        return {"type": "assistant", "message": {"model": "gpt-6.1-sol", "content": []}}
    if kind == "user":
        return {"type": "user", "message": {"content": []}}
    if kind == "result":
        return {"type": "result", "subtype": "success", **extra}
    raise AssertionError(kind)


def test_stall_tracker_counts_rate_limit_to_assistant_gaps():
    tracker = streams.StallTracker()
    tracker.feed(_event("assistant"), 0.0)
    tracker.feed(_event("rejected"), 10.0)
    tracker.feed(_event("assistant"), 70.0)
    assert tracker.stalled_seconds == pytest.approx(60.0)
    assert tracker.stalls == 1
    assert not tracker.stalled


def test_stall_tracker_ignores_informational_rate_limit_events():
    tracker = streams.StallTracker()
    tracker.feed(_event("warning"), 10.0)
    tracker.feed(_event("assistant"), 200.0)
    tracker.feed({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}, 210.0)
    tracker.feed(_event("assistant"), 400.0)
    assert tracker.stalled_seconds == 0.0
    assert tracker.stalls == 0


def test_stall_tracker_treats_an_unknown_rate_limit_status_as_a_stall():
    tracker = streams.StallTracker()
    tracker.feed({"type": "rate_limit_event", "rate_limit_info": {}}, 5.0)
    tracker.feed(_event("assistant"), 25.0)
    assert tracker.stalled_seconds == pytest.approx(20.0)


def test_repeated_retries_extend_one_stall_until_the_next_message():
    tracker = streams.StallTracker()
    tracker.feed(_event("retry"), 100.0)
    tracker.feed(_event("retry"), 130.0)
    tracker.feed(_event("rejected"), 140.0)
    assert tracker.stalled and tracker.open_seconds(150.0) == pytest.approx(50.0)
    tracker.feed(_event("user"), 160.0)
    assert tracker.stalled_seconds == pytest.approx(60.0)
    assert tracker.stalls == 1


def test_a_result_ends_the_stall_and_close_ends_an_open_one():
    tracker = streams.StallTracker()
    tracker.feed(_event("rejected"), 0.0)
    tracker.feed(_event("result"), 30.0)
    assert tracker.stalled_seconds == pytest.approx(30.0)
    tracker.feed(_event("retry"), 40.0)
    assert tracker.close(55.0) == pytest.approx(45.0)
    assert not tracker.stalled
    assert tracker.close(99.0) == pytest.approx(45.0)  # idempotent


def test_a_clock_that_runs_backwards_never_credits_negative_time():
    tracker = streams.StallTracker()
    tracker.feed(_event("rejected"), 50.0)
    tracker.feed(_event("assistant"), 40.0)
    assert tracker.stalled_seconds == 0.0


def _receipt(
    name: str,
    times: list[float],
    *,
    exit_code: int = 0,
    ended: float | None = None,
    **monitor_kwargs,
) -> streams.SessionReceipt:
    monitor = streams.SessionMonitor(POLICY, **monitor_kwargs)
    events = _events(name)
    assert len(events) == len(times)
    for event, now in zip(events, times, strict=True):
        monitor.feed(event, now)
    return monitor.receipt(
        exit_code=exit_code, started=0.0, ended=times[-1] if ended is None else ended
    )


def test_receipt_from_the_happy_fixture():
    receipt = _receipt("happy.jsonl", [float(i) for i in range(11)])
    assert receipt.exit_code == 0
    assert receipt.subtype == "success"
    assert receipt.init_ok is True
    assert receipt.init_failures == ()
    assert receipt.models_seen == ("gpt-6.1-sol",)
    assert receipt.tool_names == ("apply_patch", "exec_command")
    assert receipt.subagent_types == ()
    assert receipt.cost_usd == pytest.approx(3.25)
    assert receipt.stall_seconds == 0.0
    assert receipt.started == 0.0 and receipt.ended == 10.0
    assert streams.audit_receipt(receipt, POLICY) == []


def test_receipt_from_the_rate_limited_fixture_credits_only_real_stalls():
    times = [0.0, 5.0, 6.0, 10.0, 12.0, 20.0, 25.0, 85.0, 140.0, 150.0, 180.0, 190.0]
    receipt = _receipt("rate_limited.jsonl", times)
    # rejected at 20 -> next assistant at 140 (120 s); 529 retry at 150 -> assistant at 180 (30 s).
    # The allowed_warning at 10 is informational and credits nothing.
    assert receipt.stall_seconds == pytest.approx(150.0)
    assert receipt.stalls == 2
    assert receipt.cost_usd == pytest.approx(1.5)
    assert receipt.subtype == "success"


def test_a_crash_without_result_closes_the_open_stall_at_exit():
    receipt = _receipt("crash.jsonl", [0.0, 3.0, 10.0], exit_code=1, ended=40.0)
    assert receipt.subtype == streams.NO_RESULT
    assert receipt.exit_code == 1
    assert receipt.stall_seconds == pytest.approx(30.0)
    assert receipt.init_ok is True
    assert receipt.cost_usd == 0.0


def test_a_wrong_init_is_recorded_on_the_receipt():
    receipt = _receipt("wrong_init.jsonl", [0.0, 1.0], exit_code=1)
    assert receipt.init_ok is False
    assert any("model" in failure for failure in receipt.init_failures)
    assert receipt.subtype == "error_during_execution"


def test_a_session_without_init_is_never_init_ok():
    monitor = streams.SessionMonitor(POLICY)
    for event in _events("happy.jsonl")[1:]:
        monitor.feed(event, 1.0)
    receipt = monitor.receipt(exit_code=0, started=0.0, ended=2.0)
    assert receipt.init_ok is False
    assert any("no system/init" in failure for failure in receipt.init_failures)


def test_model_audit_covers_subagents_and_ignores_synthetic_messages():
    receipt = _receipt("foreign_model.jsonl", [float(i) for i in range(9)])
    assert receipt.models_seen == ("<synthetic>", "codex-haiku-4-5", "gpt-6.1-sol")
    assert streams.model_violations(receipt, POLICY) == ["codex-haiku-4-5"]
    assert receipt.subagent_types == ("engineer", "general-purpose")
    assert receipt.denials == ("Agent",)
    audit = " | ".join(streams.audit_receipt(receipt, POLICY))
    assert "codex-haiku-4-5" in audit
    assert "general-purpose" in audit


def test_result_model_usage_alone_is_enough_to_flag_a_model():
    monitor = streams.SessionMonitor(POLICY)
    monitor.feed(_events("happy.jsonl")[0], 0.0)
    monitor.feed(
        {
            "type": "result",
            "subtype": "success",
            "total_cost_usd": 0.1,
            "modelUsage": {"codex-haiku-4-5": {"costUSD": 0.1}},
        },
        1.0,
    )
    receipt = monitor.receipt(exit_code=0, started=0.0, ended=1.0)
    assert streams.model_violations(receipt, POLICY) == ["codex-haiku-4-5"]


def test_receipt_as_dict_is_strict_json():
    receipt = _receipt("happy.jsonl", [float(i) for i in range(11)])
    payload = receipt.as_dict()
    text = json.dumps(payload, allow_nan=False)
    assert json.loads(text)["models_seen"] == ["gpt-6.1-sol"]
    monitor = streams.SessionMonitor(POLICY)
    monitor.feed({"type": "result", "subtype": "success", "total_cost_usd": float("nan")}, 1.0)
    receipt = monitor.receipt(exit_code=0, started=0.0, ended=1.0)
    assert receipt.cost_usd == 0.0 and not math.isnan(receipt.cost_usd)
    json.dumps(receipt.as_dict(), allow_nan=False)


@pytest.mark.parametrize(("flag", "expected"), [(True, True), (False, False), ("yes", False)])
def test_receipt_records_the_results_is_error_flag(flag, expected):
    monitor = streams.SessionMonitor(POLICY)
    monitor.feed({"type": "result", "subtype": "success", "is_error": flag}, 1.0)
    receipt = monitor.receipt(exit_code=0, started=0.0, ended=1.0)
    assert receipt.is_error is expected and receipt.as_dict()["is_error"] is expected
    assert (
        streams.SessionMonitor(POLICY).receipt(exit_code=0, started=0.0, ended=1.0).is_error
        is False
    )


def test_nested_init_events_are_counted_not_gated():
    monitor = streams.SessionMonitor(POLICY)
    monitor.feed(_events("happy.jsonl")[0], 0.0)
    nested = dict(_events("wrong_init.jsonl")[0], parent_tool_use_id="toolu_02")
    monitor.feed(nested, 1.0)
    receipt = monitor.receipt(exit_code=0, started=0.0, ended=2.0)
    assert receipt.init_ok is True
    assert monitor.nested_inits == 1
