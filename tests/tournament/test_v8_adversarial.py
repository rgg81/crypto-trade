"""Regressions for the independent V8 adversarial review's concrete failure cases."""

from __future__ import annotations

import copy
import dataclasses
import math

import pandas as pd
import pytest
from tests.tournament.test_v8_codex import THREAD, TOOLS, Wire
from tests.tournament.test_v8_engine import _flat, _mkt, _week

from crypto_trade.tournament.v8 import metrics, streams
from crypto_trade.tournament.v8.desk import paper
from crypto_trade.tournament.v8.engine import EngineConfig, due_books, simulate
from crypto_trade.tournament.v8.model_relay import (
    RelayError,
    StreamProof,
    request_inventory,
    scoped_request,
    validate_request,
    validate_response,
)
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.windows import utc


def test_every_lite_history_inventory_is_checked_and_interactive_tools_are_removed():
    body = {
        "model": POLICY.agents.model,
        "reasoning": {"effort": "max"},
        "store": False,
        "input": [{"type": "additional_tools", "role": "developer", "tools": TOOLS}],
    }
    scoped = scoped_request(body, expected_tools_sha=POLICY.agents.tool_inventory_sha256)
    offered, lite = request_inventory(scoped)
    assert lite and [t["name"] for t in offered[0]["tools"]] == ["exec", "wait"]
    assert validate_request(scoped, model=POLICY.agents.model, effort="max")
    conflicting = copy.deepcopy(body)
    conflicting["input"].append(
        {"type": "additional_tools", "role": "developer", "tools": [{"type": "web_search"}]}
    )
    with pytest.raises(RelayError, match="conflicting"):
        scoped_request(conflicting, expected_tools_sha=POLICY.agents.tool_inventory_sha256)
    changed = copy.deepcopy(body)
    changed["input"][0]["tools"][0]["tools"][0]["description"] += " hidden capability"
    with pytest.raises(RelayError, match="qualified inventory"):
        scoped_request(changed, expected_tools_sha=POLICY.agents.tool_inventory_sha256)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda r: r.update(model="another-model"),
        lambda r: r.update(status="incomplete"),
        lambda r: r.update(output=[{"type": "web_search_call"}]),
        lambda r: r.update(
            output=[
                {"type": "function_call", "name": "request_user_input", "namespace": "functions"}
            ]
        ),
        lambda r: r.update(usage={"input_tokens": True, "output_tokens": 0, "total_tokens": 1}),
    ],
)
def test_provider_identity_and_tool_outputs_must_attest_before_release(mutation):
    body = scoped_request({"tools": TOOLS}, expected_tools_sha=POLICY.agents.tool_inventory_sha256)
    offered, _ = request_inventory(body)
    result = {
        "model": POLICY.agents.model,
        "status": "completed",
        "output": [],
        "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
    }
    mutation(result)
    with pytest.raises(RelayError):
        validate_response(result, model=POLICY.agents.model, allow_tools=True, tools=offered)


def test_unrelated_turn_completion_cannot_finish_a_segment():
    wire = Wire()
    wire.bootstrap()
    wire.reply("turn/start", {"turn": {"id": "actual"}})
    events = wire.rpc.feed(
        {
            "method": "turn/completed",
            "params": {"threadId": THREAD, "turn": {"id": "foreign", "status": "completed"}},
        }
    )
    assert events[0]["is_error"] and "another" in events[0]["result"]


def test_retry_credit_stops_at_first_observed_reasoning_delta():
    wire = Wire()
    wire.bootstrap()
    wire.reply("turn/start", {"turn": {"id": "actual"}})
    stall = streams.StallTracker()
    for event in wire.rpc.feed({"method": "error", "params": {"willRetry": True}}):
        stall.feed(event, 0)
    for event in wire.rpc.feed(
        {
            "method": "item/reasoning/textDelta",
            "params": {"threadId": THREAD, "turnId": "actual", "delta": "thinking"},
        }
    ):
        stall.feed(event, 10)
    stall.close(100)
    assert stall.stalled_seconds == 10


def test_three_hour_execution_delay_preserves_non_cash_metrics_and_old_stop_ownership():
    bars = [list(x) for x in _flat(180)]
    # The first book stops two hours after the next cutoff, before its delayed replacement.
    bars[2][170] = 89
    market = _mkt(*bars)
    books = [_week("2021-04-05", ("AAA", 1.0, 0.10)), _week("2021-04-12", ("AAA", 1.0, 0.10))]
    config = dataclasses.replace(EngineConfig.from_policy(), participation=math.inf)
    result = simulate(
        books,
        market,
        start=market.hours[0],
        end=market.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=0,
        config=config,
    )
    assert result.fills.iloc[0]["time"] == utc("2021-04-05 03:00")
    stops = metrics.stop_statistics(result, books, market=market)
    assert stops["stopped"] == 1 and stops["mean_hours_to_stop"] == 167
    assert stops["cash_drag"] == pytest.approx(4 / 180)
    assert result.exposures["time"].min() == utc("2021-04-05 04:00")


def test_late_missed_weeks_have_one_explicit_latest_execution():
    eligible = utc("2021-04-19 03:00")
    books = [
        dataclasses.replace(_week(day, ("AAA", 1.0, 0.10)), execution_time=eligible)
        for day in ("2021-04-05", "2021-04-12")
    ]
    config = dataclasses.replace(EngineConfig.from_policy(), participation=math.inf)
    due = due_books(books, config)
    assert list(due) == [eligible]
    assert due[eligible].decision_time == utc("2021-04-12")
    assert due[eligible].superseded == (utc("2021-04-05"),)
    market = _mkt(*_flat(8), start="2021-04-19")
    result = simulate(
        books,
        market,
        start=market.hours[0],
        end=market.hours[-1] + pd.Timedelta(hours=1),
        cost_multiplier=0,
        config=config,
    )
    assert result.events["kind"].tolist() == ["decision_superseded"]
    assert result.execution_schedule == {utc("2021-04-05"): None, utc("2021-04-12"): eligible}
    assert metrics.stop_statistics(result, books, market=market)["cash_drag"] == pytest.approx(
        3 / 8
    )


def test_book_committed_after_an_hour_boundary_cannot_buy_that_open(tmp_path):
    week = dataclasses.replace(_week("2021-04-05", ("AAA", 1.0, 0.10)), lost=False)
    rows = paper.book_rows("reference", [week], 0, utc("2021-04-05 02:59:59"))
    with pytest.raises(ValueError, match="publication"):
        paper.member_weeks(rows, "reference", live_from=utc("2021-04-05"))
    paper.publish_books(
        tmp_path,
        rows,
        live_from=utc("2021-04-05"),
        completed_at=utc("2021-04-05 03:00:01"),
        checkpoint_sha="a" * 64,
    )
    schedule = paper.publication_schedule(tmp_path, rows)
    assert schedule == {utc("2021-04-05"): utc("2021-04-05 04:00")}
    paper.publish_books(
        tmp_path,
        rows,
        live_from=utc("2021-04-05"),
        completed_at=utc("2021-04-05 05:00"),
        checkpoint_sha="b" * 64,
    )
    assert paper.publication_schedule(tmp_path, rows) == schedule
    assert len(list((tmp_path / "book-publications").glob("*.json"))) == 1


def test_pipeline_cannot_claim_another_commands_existing_artifact(tmp_path):
    from scripts import top40v8_build as build

    from crypto_trade.tournament.v8 import build_chain

    plan = [
        {"stage": stage, "argv": [command], "inputs": [str(tmp_path)], "outputs": [str(tmp_path)]}
        for stage, command in zip(
            build_chain.STAGES,
            (
                "bars",
                "lifecycle",
                "bars",
                "lifecycle",
                "funding",
                "lives",
                "universe",
                "events",
                "oi",
                "lives",
                "snapshot",
            ),
        )
    ]
    with pytest.raises(ValueError, match="artifacts come from argv"):
        build.pipeline_steps(plan, tmp_path / "old-generation")


def test_publication_identity_survives_later_sleeve_rows_and_parquet_roundtrip(tmp_path):
    monday = utc("2026-01-05")
    first = pd.DataFrame([
        {"member": "m1", "seq": 0, "decision_time": monday, "status": "valid"},
        {"member": "m2", "seq": 0, "decision_time": monday, "status": "valid"},
    ])
    paper.publish_books(
        tmp_path, first, live_from=monday, completed_at=monday + pd.Timedelta(hours=2),
        checkpoint_sha="fixture",
    )
    original = paper.publication_schedule(tmp_path, first)
    later = pd.DataFrame([
        {"member": "m1", "seq": 1, "decision_time": monday + pd.Timedelta(weeks=1),
         "status": "valid"},
    ])
    combined = pd.concat([first, later], ignore_index=True).sort_values(["member", "seq"])
    combined = combined.reset_index(drop=True)
    assert list(combined[combined.decision_time == monday].index) == [0, 2]
    combined.to_parquet(tmp_path / "books.parquet", index=False)
    restored = pd.read_parquet(tmp_path / "books.parquet")
    assert paper.publication_schedule(tmp_path, restored) == original
    paper.publish_books(
        tmp_path, restored, live_from=monday,
        completed_at=monday + pd.Timedelta(weeks=1, hours=2), checkpoint_sha="next",
    )
    assert paper.publication_schedule(tmp_path, restored)[monday] == original[monday]
    assert len(list((tmp_path / "book-publications").glob("*.json"))) == 2


def test_blocked_or_changed_streamed_tools_cannot_hide_behind_a_clean_final_snapshot():
    offered, _ = request_inventory(
        scoped_request({"tools": TOOLS}, expected_tools_sha=POLICY.agents.tool_inventory_sha256)
    )
    proof = StreamProof(model=POLICY.agents.model, allow_tools=True, tools=offered)
    with pytest.raises(RelayError, match="outside the observed"):
        proof.feed(
            {
                "type": "response.output_item.added",
                "item": {
                    "type": "function_call",
                    "id": "one",
                    "call_id": "call",
                    "namespace": "functions",
                    "name": "request_user_input",
                    "arguments": "{}",
                },
            }
        )
    start = {
        "type": "custom_tool_call",
        "id": "one",
        "call_id": "call",
        "namespace": "functions",
        "name": "exec",
        "input": "",
    }
    final = {**start, "input": "text('allowed')"}
    proof = StreamProof(model=POLICY.agents.model, allow_tools=True, tools=offered)
    proof.feed({"type": "response.output_item.added", "item": start})
    proof.feed(
        {
            "type": "response.custom_tool_call_input.delta",
            "item_id": "one",
            "delta": "text('different')",
        }
    )
    proof.feed({"type": "response.output_item.done", "item": final})
    with pytest.raises(RelayError, match="input differs"):
        proof.feed(
            {
                "type": "response.completed",
                "response": {
                    "model": POLICY.agents.model,
                    "status": "completed",
                    "output": [final],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            }
        )


def test_slow_publication_io_moves_execution_past_the_crossed_hour(tmp_path, monkeypatch):
    week = dataclasses.replace(_week("2021-04-05", ("AAA", 1.0, 0.1)), lost=False)
    rows = paper.book_rows("reference", [week], 0, utc("2021-04-05 02:59:58"))
    instant = [utc("2021-04-05 02:59:59")]
    original = paper.os.link

    def delayed(*args, **kwargs):
        original(*args, **kwargs)
        instant[0] = utc("2021-04-05 03:00:01")

    monkeypatch.setattr(paper.os, "link", delayed)
    paper.publish_books(
        tmp_path,
        rows,
        live_from=utc("2021-04-05"),
        completed_at=instant[0],
        checkpoint_sha="a" * 64,
        clock=lambda: instant[0],
    )
    assert paper.publication_schedule(tmp_path, rows)[utc("2021-04-05")] == utc("2021-04-05 04:00")


def test_crash_after_link_cannot_preserve_an_elapsed_eligible_open(tmp_path, monkeypatch):
    import time

    week = dataclasses.replace(_week("2021-04-05", ("AAA", 1.0, 0.1)), lost=False)
    rows = paper.book_rows("reference", [week], 0, utc("2021-04-05 02:59:58"))
    original = paper.os.link

    def crash(*args, **kwargs):
        # The clock offset maps real inode elapsed time to this synthetic UTC boundary.
        time.sleep(0.04)
        original(*args, **kwargs)
        raise OSError("crash before the final clock fence")

    monkeypatch.setattr(paper.os, "link", crash)
    with pytest.raises(OSError, match="crash"):
        paper.publish_books(
            tmp_path,
            rows,
            live_from=utc("2021-04-05"),
            completed_at=utc("2021-04-05 02:59:59.999"),
            checkpoint_sha="a" * 64,
        )
    schedule = paper.publication_schedule(tmp_path, rows)
    assert schedule[utc("2021-04-05")] == utc("2021-04-05 04:00")
