"""Book streams, the store context and the in-process strategy pass (spec §4, §6; plan Task 16).

A ``StoreContext`` is a ``WeekContext`` over a ``CausalStore`` at one decision time ``t0``: the
in-process path for references, probes and tests, and the layer the broker serves a worker from.
It asks the store with ``t0`` fixed and then checks every answer again before serving it:

- symbols: only those exposed at ``t0`` (the universe, past members, noticed names, benchmarks);
- times: bars opened before ``t0``, OI buckets available before ``t0``, funding before ``t0``,
  notices announced before ``t0``, membership of weeks up to ``t0``;
- size: at most ``max_rows_per_request`` rows (hours x symbols for a wide frame).

The second check is what the "leaky store" tests pin: a store that serves one row too many, or a
symbol it should not, is caught by the context, not passed to the strategy.

A ``BookStream`` is one strategy pass: a ``WeekBook`` per Monday. Its sha256 covers each week's
decision time, status and sorted ``(symbol, weight.hex(), stop.hex())``; equal hashes are the
parity criterion between in-process, plain-worker and sandboxed runs (``test_v8_broker.py``).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import fixture_facts, make_fixture_store

from crypto_trade.tournament.v8 import context as context_module
from crypto_trade.tournament.v8 import store as store_module
from crypto_trade.tournament.v8.books import (
    LEGACY_FRAME_COLUMNS,
    BookStream,
    judge,
    load_strategy,
    run_in_process,
)
from crypto_trade.tournament.v8.context import LeakError, StoreContext
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.invariance import pseudonym_mapping
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.sdk import Book, BookLimits, Member, Position, WeekContext
from crypto_trade.tournament.v8.sdk.rpc import (
    DataRequestError,
    ProtocolError,
    encode_result,
    rng_vector,
    week_rng,
)
from crypto_trade.tournament.v8.store import CausalStore, StoreTransform
from crypto_trade.tournament.v8.windows import decision_index

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "top40v8" / "strategies"
LIMITS = BookLimits()
SEED = POLICY.runtime.run_seed
HOUR = pd.Timedelta(hours=1)
WEEK = pd.Timedelta(weeks=1)
LAG = pd.Timedelta(minutes=POLICY.lifecycle.oi_available_lag_minutes)
DAY = pd.Timedelta(days=1)
MAX_HOURS = POLICY.runtime.max_lookback_hours  # R-FIXED-LOOKBACK
MAX_DAYS = POLICY.runtime.max_lookback_days
MAX_WEEKS = POLICY.runtime.max_lookback_weeks


@pytest.fixture(scope="module")
def store(tmp_path_factory) -> CausalStore:
    return CausalStore.open(make_fixture_store(tmp_path_factory.mktemp("books")))


@pytest.fixture(scope="module")
def weeks(store) -> list[pd.Timestamp]:
    return list(store.weeks)


def context(store, t0, *, previous_book=None, max_rows=None) -> StoreContext:
    kwargs = {} if max_rows is None else {"max_rows": max_rows}
    return StoreContext(
        store, t0, previous_book=previous_book, limits=LIMITS, run_seed=SEED, **kwargs
    )


def book(*rows: tuple[str, float, float]) -> Book:
    return Book(tuple(Position(symbol, weight, stop) for symbol, weight, stop in rows))


def refusal(call) -> DataRequestError:
    with pytest.raises(DataRequestError) as caught:
        call()
    return caught.value


# --------------------------------------------------------------------------------------------------
# the stream


def sample_stream() -> BookStream:
    t = pd.Timestamp("2021-03-01", tz="UTC")
    valid = book(("BBBUSDT", -0.4, 0.05), ("AAAUSDT", 0.6, 0.1))
    invalid = book(("CCCUSDT", math.nan, 0.5), ("CCCUSDT", 0.25, 0.02))
    return BookStream(
        (
            WeekBook(t, "valid", valid),
            WeekBook(t + WEEK, "invalid", invalid, "invalid book: GROSS: ..."),
            WeekBook(t + 2 * WEEK, "invalid", None, "invalid book: NOT_A_BOOK: a dict"),
            WeekBook(t + 3 * WEEK, "invalid", Book(()), "invalid book: TOO_FEW: 0 symbols"),
            WeekBook(t + 4 * WEEK, "error", None, "Traceback ...\nValueError: boom ✗"),
            WeekBook(
                t + 5 * WEEK,
                "timeout",
                None,
                "the CPU limit of 120.0 s was exceeded",
                True,
                "timeout",
            ),
        )
    )


def test_stream_sha256_is_the_canonical_json_lines():
    stream = sample_stream()
    lines = []
    for week in stream.weeks:
        if week.status == "valid":
            rows = sorted([p.symbol, p.weight.hex(), p.stop.hex()] for p in week.book.positions)
            line = [week.decision_time.isoformat(), "valid", rows]
        else:  # every other status is a cash week, whatever its book or detail
            line = [week.decision_time.isoformat(), "cash", []]
        lines.append(json.dumps(line, separators=(",", ":")) + "\n")
    assert stream.sha256() == hashlib.sha256("".join(lines).encode()).hexdigest()
    assert stream.weeks[0].decision_time.isoformat() == "2021-03-01T00:00:00+00:00"


def test_stream_sha256_sees_every_bit_of_a_valid_book():
    stream = sample_stream()
    first = stream.weeks[0]
    reordered = WeekBook(first.decision_time, "valid", Book(first.book.positions[::-1]))
    same = BookStream((reordered, *stream.weeks[1:]))
    assert same.sha256() == stream.sha256()  # position order is not hashed
    nudged = book(("BBBUSDT", math.nextafter(-0.4, 0.0), 0.05), ("AAAUSDT", 0.6, 0.1))
    other = BookStream((WeekBook(first.decision_time, "valid", nudged), *stream.weeks[1:]))
    assert other.sha256() != stream.sha256()
    restopped = book(("BBBUSDT", -0.4, math.nextafter(0.05, 1.0)), ("AAAUSDT", 0.6, 0.1))
    stops = BookStream((WeekBook(first.decision_time, "valid", restopped), *stream.weeks[1:]))
    assert stops.sha256() != stream.sha256()
    cashed = BookStream((WeekBook(first.decision_time, "error", None), *stream.weeks[1:]))
    assert cashed.sha256() != stream.sha256()  # a valid week turned cash


def test_every_cash_week_hashes_alike():
    """R-STREAM-HASH-CASH: whether a week is an error, a timeout, a memory failure or an
    invalid book can depend on the sandbox (a strategy closing its own pipes is an error in plain
    and a timeout under bwrap); all of them are cash weeks to the engine, so all hash alike."""

    t = pd.Timestamp("2021-03-01", tz="UTC")
    cash_weeks = [
        WeekBook(t, "error", None, "Traceback ..."),
        WeekBook(t, "error", None, "memory"),
        WeekBook(t, "timeout", None, "the wall limit of 600.0 s was exceeded", True, "timeout"),
        WeekBook(t, "invalid", None, "invalid book: NOT_A_BOOK: a dict"),
        WeekBook(t, "invalid", book(("AAAUSDT", 0.6, 0.5)), "invalid book: TOO_FEW"),
        WeekBook(t, "invalid", Book(()), "invalid book: TOO_FEW: 0 symbols"),
    ]
    hashes = {BookStream((week,)).sha256() for week in cash_weeks}
    assert len(hashes) == 1
    valid = BookStream((WeekBook(t, "valid", book(("AAAUSDT", 1.0, 0.1))),))
    assert valid.sha256() not in hashes
    later = BookStream((WeekBook(t + WEEK, "error", None),))
    assert later.sha256() not in hashes  # the decision time is still hashed


def test_stream_frame_round_trips_exactly():
    stream = sample_stream()
    frame = stream.to_frame()
    assert list(frame.columns) == [
        "week",
        "decision_time",
        "status",
        "detail",
        "has_book",
        "symbol",
        "weight",
        "stop",
        "lost",
        "lost_cause",
    ]
    assert str(frame["decision_time"].dtype) == "datetime64[us, UTC]"
    assert frame["weight"].dtype == np.float64 and frame["has_book"].dtype == np.bool_
    assert [str(frame[c].dtype) for c in ("status", "detail", "symbol")] == ["str"] * 3
    assert str(frame["lost"].dtype) == "boolean" and str(frame["lost_cause"].dtype) == "str"
    back = BookStream.from_frame(frame)
    assert back.sha256() == stream.sha256()
    pd.testing.assert_frame_equal(back.to_frame(), frame)
    # NaN != NaN, so the week holding a NaN weight is compared through its frame rows above.
    assert [w for i, w in enumerate(back.weeks) if i != 1] == [
        w for i, w in enumerate(stream.weeks) if i != 1
    ]
    assert math.isnan(back.weeks[1].book.positions[0].weight)
    assert back.weeks[3].book == Book(()) and back.weeks[2].book is None


def test_stream_frame_survives_parquet(tmp_path):
    stream = sample_stream()
    stream.to_frame().to_parquet(tmp_path / "books.parquet", index=False)
    back = BookStream.from_frame(pd.read_parquet(tmp_path / "books.parquet"))
    assert back.sha256() == stream.sha256()
    pd.testing.assert_frame_equal(back.to_frame(), stream.to_frame())


def test_the_lost_record_round_trips_and_an_old_frame_carries_none(tmp_path):
    """R-LOST-EXPLICIT: a week's lost record survives the frame and parquet, outside the hash; a
    frame written before the record existed reads with ``lost=None`` (no record) on every week."""

    t = pd.Timestamp("2021-03-01", tz="UTC")
    stream = BookStream(
        (
            WeekBook(t, "valid", book(("AAAUSDT", 1.0, 0.1))),
            WeekBook(t + WEEK, "timeout", None, "the CPU limit", True, "timeout"),
            WeekBook(t + 2 * WEEK, "error", None, "catch-up failed", True, "catch-up"),
        )
    )
    stream.to_frame().to_parquet(tmp_path / "books.parquet", index=False)
    back = BookStream.from_frame(pd.read_parquet(tmp_path / "books.parquet"))
    assert back == stream
    assert [(w.lost, w.lost_cause) for w in back.weeks] == [
        (False, ""),
        (True, "timeout"),
        (True, "catch-up"),
    ]
    legacy = BookStream.from_frame(stream.to_frame()[list(LEGACY_FRAME_COLUMNS)])
    assert [w.lost for w in legacy.weeks] == [None, None, None]
    assert legacy.sha256() == stream.sha256()
    with pytest.raises(ValueError, match="cause"):
        WeekBook(t, "valid", book(("AAAUSDT", 1.0, 0.1)), "", True, "death")
    with pytest.raises(ValueError, match="cause"):
        WeekBook(t, "error", None, "", True, "a guess")
    with pytest.raises(ValueError, match="not lost"):
        WeekBook(t, "error", None, "", False, "death")


def test_a_timeout_week_is_always_lost(tmp_path):
    """Task 34 polish: a timeout week's decide() never returned, so it carries the lost record;
    one marked returned (``lost=False``) is refused, built or read from a forged frame. A frame
    with no record (``None``) still reads, for the deploy to refuse."""

    t = pd.Timestamp("2021-03-01", tz="UTC")
    with pytest.raises(ValueError, match="timeout week .* is not marked lost"):
        WeekBook(t, "timeout", None, "the CPU limit")
    assert WeekBook(t, "timeout", None, "the CPU limit", None).lost is None  # no record at all
    stream = BookStream((WeekBook(t, "timeout", None, "the CPU limit", True, "timeout"),))
    frame = stream.to_frame()
    frame["lost"] = False
    frame["lost_cause"] = ""
    frame.to_parquet(tmp_path / "forged.parquet", index=False)
    with pytest.raises(ValueError, match="not marked lost"):
        BookStream.from_frame(pd.read_parquet(tmp_path / "forged.parquet"))


def test_stream_refuses_weeks_out_of_order_and_non_weeks():
    t = pd.Timestamp("2021-03-01", tz="UTC")
    with pytest.raises(ValueError, match="increasing"):
        BookStream((WeekBook(t, "error", None), WeekBook(t, "error", None)))
    with pytest.raises(TypeError):
        BookStream(("not a week",))
    with pytest.raises(TypeError):
        BookStream([WeekBook(t, "error", None)])


def test_from_frame_refuses_a_malformed_frame():
    frame = sample_stream().to_frame()
    with pytest.raises(ValueError, match="columns"):
        BookStream.from_frame(frame.drop(columns=["stop"]))
    mixed = frame.copy()
    mixed.loc[mixed.index[0], "status"] = "error"
    with pytest.raises(ValueError, match="week 0"):
        BookStream.from_frame(mixed)
    gap = frame[frame["week"] != 2]
    with pytest.raises(ValueError, match="weeks"):
        BookStream.from_frame(gap)


# --------------------------------------------------------------------------------------------------
# judging a decision


def test_judge_turns_messages_into_week_books():
    t = pd.Timestamp("2021-03-01", tz="UTC")
    universe = [f"S{i:02d}USDT" for i in range(12)]
    rows = [(s, 0.1, 0.05) for s in universe[:10]]
    good = judge(t, encode_result(book(*rows)), universe, LIMITS)
    assert good.status == "valid" and good.book == book(*rows) and good.detail == ""

    bad = judge(t, encode_result(book(*rows[:3])), universe, LIMITS)
    assert bad.status == "invalid" and bad.book == book(*rows[:3])
    assert "TOO_FEW" in bad.detail and "GROSS" in bad.detail

    malformed = judge(t, encode_result({"weights": {}}), universe, LIMITS)
    assert malformed.status == "invalid" and malformed.book is None
    assert malformed.detail.startswith("invalid book: NOT_A_BOOK: expected a Book, got a dict")

    failed = judge(t, {"op": "failed", "error": "Traceback\nValueError: x"}, universe, LIMITS)
    assert (failed.status, failed.book, failed.detail) == (
        "error",
        None,
        "Traceback\nValueError: x",
    )

    for message in (
        {"op": "nope"},
        {"op": "failed", "error": 3},
        {"op": "book", "positions": [["S00USDT", 0.1, "0x1p-4"]]},
        {"op": "book", "positions": None, "malformed": "a string"},
    ):
        with pytest.raises(ProtocolError):
            judge(t, message, universe, LIMITS)


def test_judge_records_a_memory_failure_as_memory():
    t = pd.Timestamp("2021-03-01", tz="UTC")
    universe = [f"S{i:02d}USDT" for i in range(12)]
    failed = {"op": "failed", "error": "Traceback ...\nMemoryError", "memory": True}
    week = judge(t, failed, universe, LIMITS)
    assert (week.status, week.book, week.detail) == ("error", None, "memory")
    other = judge(t, {"op": "failed", "error": "ValueError: x", "memory": False}, universe, LIMITS)
    assert (other.status, other.detail) == ("error", "ValueError: x")
    for flag in ("yes", 1, None):
        with pytest.raises(ProtocolError):
            judge(t, {"op": "failed", "error": "x", "memory": flag}, universe, LIMITS)


def test_judge_keeps_numpy_and_python_numbers_alike():
    t = pd.Timestamp("2021-03-01", tz="UTC")
    universe = [f"S{i:02d}USDT" for i in range(12)]
    numpy_book = Book(tuple(Position(s, np.float32(0.1), np.float64(0.05)) for s in universe[:10]))
    week = judge(t, encode_result(numpy_book), universe, LIMITS)
    assert week.status == "invalid"  # float32(0.1) is not 0.1: the gross misses 1 by more than 1e-9
    assert {type(p.weight) for p in week.book.positions} == {float}
    big = judge(t, encode_result(book(("S00USDT", 10**400, 0.05))), universe, LIMITS)
    assert big.book.positions[0].weight == math.inf and "WEIGHT_NONFINITE" in big.detail


# --------------------------------------------------------------------------------------------------
# the store context


def test_store_context_is_a_week_context(store, weeks):
    t0 = weeks[10]
    previous = book(("AAAUSDT", 1.0, 0.1))
    ctx = context(store, t0, previous_book=previous)
    assert isinstance(ctx, WeekContext)
    assert ctx.decision_time == t0 and ctx.decision_time.unit == "us"
    assert not hasattr(ctx, "decision_index")  # R-NO-DECISION-INDEX: no week number to read
    assert not any("index" in name for name in vars(ctx))  # nor one held privately
    assert ctx.universe == store.membership(t0) and len(ctx.universe) == 40
    assert all(isinstance(m, Member) for m in ctx.universe)
    assert ctx.previous_book is previous and ctx.limits == LIMITS


def test_store_context_answers_are_the_stores_exactly(store, weeks):
    t0 = weeks[-1]
    ctx = context(store, t0)
    names = [m.symbol for m in ctx.universe][:7]
    pairs = [
        (ctx.bars("close", hours=50, symbols=names), store.bars("close", t0, 50, names)),
        (
            ctx.bars("trades", hours=7),
            store.bars("trades", t0, 7, [m.symbol for m in ctx.universe]),
        ),
        (
            ctx.open_interest("oi", hours=30, symbols=names),
            store.open_interest("oi", t0, 30, names),
        ),
        (ctx.funding(days=3, symbols=names), store.funding(t0, 3, names)),
        (ctx.membership_history(weeks=3), store.membership_history(t0, 3)),
        (ctx.notices(), store.notices(t0)),
    ]
    for served, direct in pairs:
        pd.testing.assert_frame_equal(served, direct, check_exact=True)
        assert served.columns.dtype == direct.columns.dtype
        assert served.columns.name == direct.columns.name
        assert served.index.name == direct.index.name and type(served.index) is type(direct.index)
    assert len(ctx.notices()) >= 1
    served = ctx.benchmark("ETH", "high", hours=40)
    pd.testing.assert_series_equal(served, store.benchmark("ETH", "high", t0, 40), check_exact=True)
    assert served.name == "ETH"


def test_default_symbols_are_the_universe_in_rank_order(store, weeks):
    ctx = context(store, weeks[12])
    ranked = [m.symbol for m in ctx.universe]
    assert ranked != sorted(ranked)  # the fixture's names are not in volume order
    assert list(ctx.bars("close", hours=3).columns) == ranked
    assert list(ctx.open_interest("oi_value", hours=3).columns) == ranked
    # long answers are ordered by time, then by the order the symbols were named
    pd.testing.assert_frame_equal(ctx.funding(days=1), store.funding(weeks[12], 1, ranked))


def test_requesting_bars_returns_no_row_at_or_after_t0(store, weeks):
    for t0 in weeks[1:]:
        ctx = context(store, t0)
        bars = ctx.bars("close", hours=48)
        assert bars.index.max() == t0 - HOUR and bool((bars.index < t0).all())
        btc = ctx.benchmark("BTC", "close", hours=48)
        assert btc.index.max() == t0 - HOUR
        oi = ctx.open_interest("oi", hours=48)
        assert bool((oi.index + HOUR + LAG < t0).all()) and oi.index.max() == t0 - 2 * HOUR
        funding = ctx.funding(days=2)
        assert bool((funding["funding_time"] < t0).all())
        assert bool((ctx.notices()["announced_at"] < t0).all())
        history = ctx.membership_history(weeks=2)
        assert history["week"].max() == t0


def test_symbols_not_exposed_at_t0_are_refused(store, weeks):
    facts = fixture_facts()
    late, listed = min(facts.listings.items(), key=lambda item: item[1])
    before = next(t for t in weeks[1:] if late not in store.exposed_symbols(t))
    after = next(t for t in weeks if late in store.exposed_symbols(t))
    assert before < listed <= after
    ctx = context(store, before)
    named = [ctx.universe[0].symbol, late]
    for call in (
        lambda: ctx.bars("close", hours=24, symbols=named),
        lambda: ctx.open_interest("oi", hours=24, symbols=named),
        lambda: ctx.funding(days=1, symbols=named),
    ):
        error = refusal(call)
        assert error.kind == "CausalityError" and repr(late) in error.message
        for when in (listed, after):  # says nothing about when it will exist
            assert str(when.date()) not in error.message
    assert list(context(store, after).bars("close", hours=1, symbols=[late]).columns) == [late]
    never = sorted(set(store.symbols) - store.exposed_symbols(weeks[-1]))
    assert never, "the fixture has a symbol that is never exposed"
    assert refusal(lambda: context(store, weeks[-1]).bars("open", hours=1, symbols=never)).kind == (
        "CausalityError"
    )
    assert refusal(lambda: ctx.bars("open", hours=1, symbols=["NOSUCHUSDT"])).kind == (
        "CausalityError"
    )


def test_bad_arguments_are_refused_with_a_kind(store, weeks):
    ctx = context(store, weeks[10])
    cases = {
        "TypeError": [
            lambda: ctx.bars("close", hours="24"),
            lambda: ctx.bars("close", hours=True),
            lambda: ctx.bars("close", hours=24.0),
            lambda: ctx.bars("close", hours=24, symbols="BTCUSDT"),
            lambda: ctx.bars("close", hours=24, symbols=[1, 2]),
            lambda: ctx.funding(days=None),
        ],
        "ValueError": [
            lambda: ctx.bars("close", hours=0),
            lambda: ctx.bars("vwap", hours=24),
            lambda: ctx.open_interest("close", hours=24),
            lambda: ctx.bars("close", hours=24, symbols=["BTCUSDT", "BTCUSDT"]),
            lambda: ctx.benchmark("SOL", "close", hours=24),
            lambda: ctx.membership_history(weeks=-1),
            lambda: ctx.bars("close", hours=2**63),
        ],
    }
    for kind, calls in cases.items():
        for call in calls:
            assert refusal(call).kind == kind
    served = ctx.bars("close", hours=np.int64(3), symbols=np.array(["BTCUSDT", "ETHUSDT"]))
    assert served.shape == (3, 2) and list(served.columns) == ["BTCUSDT", "ETHUSDT"]


def test_answers_over_the_row_cap_are_refused(store, weeks):
    ctx = context(store, weeks[10], max_rows=100)
    assert ctx.bars("close", hours=2).shape == (2, 40)  # 80 rows
    error = refusal(lambda: ctx.bars("close", hours=3))  # 120 rows
    assert error.kind == "RowLimitError" and "120" in error.message
    assert ctx.fault is None  # a refusal, not an organizer fault
    assert ctx.bars("close", hours=1000, symbols=[]).shape[1] == 0  # no symbols, no rows
    assert refusal(lambda: ctx.funding(days=30)).kind == "RowLimitError"
    assert len(ctx.funding(days=1, symbols=["BTCUSDT"])) == 3
    assert StoreContext(store, weeks[10], previous_book=None, limits=LIMITS, run_seed=SEED).bars(
        "close", hours=1000
    ).shape == (1000, 40)


def test_a_closed_context_refuses_every_request(store, weeks):
    ctx = context(store, weeks[10])
    generator = ctx.rng()
    ctx.close()
    for call in (
        lambda: ctx.bars("close", hours=1),
        ctx.notices,
        lambda: ctx.answer("notices", {}),
    ):
        assert refusal(call).kind == "ContextClosed"
    assert ctx.rng() is generator and len(ctx.universe) == 40


def test_rng_is_the_weeks_one_generator(store, weeks):
    first, again = context(store, weeks[10]), context(store, weeks[10])
    assert first.rng() is first.rng()
    draws = first.rng().random(4)
    assert np.array_equal(draws, again.rng().random(4))
    assert np.array_equal(draws, week_rng(SEED, store.membership(weeks[10])).random(4))
    assert not np.array_equal(draws, context(store, weeks[11]).rng().random(4))
    other_seed = StoreContext(
        store, weeks[10], previous_book=None, limits=LIMITS, run_seed=SEED + 1
    )
    assert not np.array_equal(draws, other_seed.rng().random(4))


def test_a_calendar_shift_keeps_the_draws_and_shows_no_week_number(store, weeks):
    for days in (7, 364):
        shift = pd.Timedelta(days=days)
        shifted = store.with_transform(StoreTransform(shift=shift))
        moved = context(shifted, weeks[10] + shift)
        assert not hasattr(moved, "decision_index")
        assert np.array_equal(moved.rng().random(3), context(store, weeks[10]).rng().random(3))
        assert moved.bars("close", hours=2).index.max() == weeks[10] + shift - HOUR


def invariance_cases(store, weeks) -> list[tuple[str, CausalStore, list, pd.Timedelta]]:
    """Every invariance transform as the Task 19 suite builds it: (name, transformed store, base
    weeks it serves, shift). The cut serves only the weeks before it."""

    policy = POLICY.invariance
    window = weeks[4:16]
    mapping = pseudonym_mapping(sorted(store.names), policy.pseudonym_seed)
    zero = pd.Timedelta(0)
    factor = policy.magnitude_factor
    cases = [
        ("pseudonymise", StoreTransform(rename=mapping), window, zero),
        ("magnitude", StoreTransform(price_scale=factor, volume_scale=1 / factor), window, zero),
        (
            "perturbation",
            StoreTransform(perturb_sigma=policy.perturb_sigma, perturb_seed=policy.perturb_seed),
            window,
            zero,
        ),
        (
            "cut",
            StoreTransform(corrupt_after=window[8], corrupt_seed=policy.corrupt_seed),
            window[:8],
            zero,
        ),
    ]
    for days in policy.calendar_shift_days:
        shift = pd.Timedelta(days=days)
        cases.append((f"shift+{days}d", StoreTransform(shift=shift), window, shift))
    return [(name, store.with_transform(t), served, shift) for name, t, served, shift in cases]


def test_rng_draws_hold_under_every_invariance_transform(store, weeks):
    """R-RNG-FROM-DATA: the seed is the run's seed and the week's (rank, volume) vector, which no
    transform touches -- while names, dates and prices all move."""

    for name, transformed, served, shift in invariance_cases(store, weeks):
        for t0 in served:
            base, other = context(store, t0), context(transformed, t0 + shift)
            assert rng_vector(other.universe) == rng_vector(base.universe), name
            assert np.array_equal(other.rng().random(5), base.rng().random(5)), (name, t0)
        if name == "pseudonymise":
            assert [m.symbol for m in other.universe] != [m.symbol for m in base.universe]
        if name == "magnitude":
            assert not other.bars("close", hours=4).equals(base.bars("close", hours=4))


def test_rng_draws_differ_from_week_to_week(store, weeks):
    firsts = [context(store, t0).rng().random() for t0 in weeks if store.membership(t0)]
    assert len(firsts) == len(set(firsts)) > 50  # every week with members draws its own
    universe = store.membership(weeks[10])
    assert rng_vector(universe) == sorted(
        [m.rank, float(m.median_quote_volume).hex()] for m in universe
    )
    nudged = list(universe)
    nudged[5] = Member(
        nudged[5].symbol, nudged[5].rank, np.nextafter(nudged[5].median_quote_volume, 0)
    )
    assert week_rng(SEED, nudged).random() != week_rng(SEED, universe).random()  # one ulp moves it


def test_a_windowed_answer_has_the_shape_of_its_request_at_every_week(store, weeks):
    """R-FIXED-LOOKBACK: an answer's length is its request's, never the data's, so it cannot
    count the hours since the data began; before the data starts, an hourly frame is NaN."""

    early, late = context(store, weeks[1]), context(store, weeks[-1])
    for call in (
        lambda c: c.bars("close", hours=MAX_HOURS),
        lambda c: c.bars("volume", hours=MAX_HOURS, symbols=["BTCUSDT"]),
        lambda c: c.open_interest("oi", hours=MAX_HOURS),
        lambda c: c.benchmark("BTC", "close", hours=MAX_HOURS),
    ):
        assert len(call(early)) == len(call(late)) == MAX_HOURS
    first = store.start  # the fixture's data begins at its first Monday, a week before weeks[1]
    assert first == weeks[0] == weeks[1] - WEEK
    bars = early.bars("close", hours=24 * 14)
    assert bars.index[0] == weeks[1] - 24 * 14 * HOUR and bars.index[-1] == weeks[1] - HOUR
    assert (bars.index < first).sum() == 24 * 7 and bars[bars.index < first].isna().all().all()
    assert bars[bars.index >= first].notna().any().any()
    oi = early.open_interest("oi", hours=24 * 14)
    assert len(oi) == 24 * 14 and oi.index[-1] == weeks[1] - 2 * HOUR
    assert oi[oi.index < first].isna().all().all()
    # funding, membership history and notices: the window is fixed; their rows are data
    funding = early.funding(days=MAX_DAYS)
    assert len(funding) and (funding["funding_time"] >= weeks[1] - MAX_DAYS * DAY).all()
    history = early.membership_history(weeks=MAX_WEEKS)
    assert set(history["week"]) <= {weeks[0], weeks[1]}
    with_members = {week for week in weeks if store.membership(week)}  # all but the first
    assert set(late.membership_history(weeks=MAX_WEEKS)["week"]) == with_members


# V8 domain-separated RNG golden over every fixture week and its first three draws.
# The namespace intentionally differs from earlier editions; worker/local parity is tested too.
RNG_PIN = "7f96bd03c8e25080e652ec9ebd49c400a4a7dffca3d9dc0beb26e5d16fd20ef0"


def test_the_fixed_lookback_leaves_the_rng_vectors_and_draws_alone(store, weeks):
    rows = []
    for t0 in weeks:
        ctx = context(store, t0)
        rows.append([rng_vector(ctx.universe), ctx.rng().random(3).tolist()])
    assert hashlib.sha256(json.dumps(rows).encode()).hexdigest() == RNG_PIN


def test_a_window_past_its_lookback_cap_is_refused(store, weeks):
    ctx = context(store, weeks[-1])
    for call in (
        lambda: ctx.bars("close", hours=MAX_HOURS + 1),
        lambda: ctx.bars("close", hours=10**7),
        lambda: ctx.open_interest("oi", hours=MAX_HOURS + 1),
        lambda: ctx.benchmark("ETH", "close", hours=MAX_HOURS + 1),
        lambda: ctx.funding(days=MAX_DAYS + 1),
        lambda: ctx.membership_history(weeks=MAX_WEEKS + 1),
    ):
        refused = refusal(call)
        assert refused.kind == "LookbackLimitError" and "lookback cap" in refused.message
    assert refusal(lambda: ctx.bars("close", hours=0)).kind == "ValueError"  # as before
    assert refusal(lambda: ctx.membership_history(weeks=-1)).kind == "ValueError"
    assert ctx.fault is None  # a refusal, never an organizer fault
    assert len(ctx.funding(days=MAX_DAYS)) and len(ctx.membership_history(weeks=MAX_WEEKS))


def test_notices_cover_only_their_window(store, weeks, monkeypatch):
    t0 = weeks[-1]
    notices = context(store, t0).notices()
    window = POLICY.runtime.notices_window_weeks
    assert len(notices) and (notices["announced_at"] >= t0 - window * WEEK).all()
    announced = notices["announced_at"].min()
    narrow = dataclasses.replace(
        POLICY, runtime=dataclasses.replace(POLICY.runtime, notices_window_weeks=4)
    )
    for module in (store_module, context_module):
        monkeypatch.setattr(module, "POLICY", narrow)
    assert t0 - announced > 4 * WEEK
    assert context(store, t0).notices().empty  # announced long before the last 4 weeks
    soon = next(week for week in weeks if week > announced)
    assert announced in set(context(store, soon).notices()["announced_at"])


def test_store_context_refuses_a_bad_construction(store, weeks):
    with pytest.raises(ValueError, match="Monday"):
        context(store, weeks[10] + HOUR)
    with pytest.raises(TypeError):
        context(store, weeks[10], previous_book="AAAUSDT")
    with pytest.raises(ValueError):
        StoreContext(store, weeks[10], previous_book=None, limits=LIMITS, run_seed=-1)
    with pytest.raises(TypeError):
        StoreContext(store, weeks[10], previous_book=None, limits=POLICY.limits, run_seed=SEED)


# --------------------------------------------------------------------------------------------------
# leaky stores: the context re-checks what the store answers


class Leaky:
    """A store that answers through the real one except where a subclass plants a leak."""

    def __init__(self, store: CausalStore) -> None:
        self._store = store

    def __getattr__(self, name: str):
        return getattr(self._store, name)


def _one_more_row(frame: pd.DataFrame, when: pd.Timestamp) -> pd.DataFrame:
    extra = frame.iloc[[-1]].copy()
    extra.index = pd.DatetimeIndex([when], name=frame.index.name).as_unit("us")
    return pd.concat([frame, extra])


class BarAtT0(Leaky):
    def bars(self, field, t0, hours, symbols):
        return _one_more_row(self._store.bars(field, t0, hours, symbols), t0)


class BenchmarkAtT0(Leaky):
    def benchmark(self, role, field, t0, hours):
        series = self._store.benchmark(role, field, t0, hours)
        extra = pd.Series([series.iloc[-1]], index=pd.DatetimeIndex([t0], name=series.index.name))
        return pd.concat([series, extra.rename(series.name)])


class BucketNotYetAvailable(Leaky):
    def open_interest(self, field, t0, hours, symbols):
        return _one_more_row(self._store.open_interest(field, t0, hours, symbols), t0 - HOUR)


class FundingAtT0(Leaky):
    def funding(self, t0, days, symbols):
        frame = self._store.funding(t0, days, symbols)
        extra = frame.iloc[[-1]].copy()
        extra["funding_time"] = pd.DatetimeIndex([t0]).as_unit("us")
        return pd.concat([frame, extra], ignore_index=True)


class NoticeAtT0(Leaky):
    def notices(self, t0):
        frame = self._store.notices(pd.Timestamp("2022-02-21", tz="UTC"))
        frame["announced_at"] = pd.DatetimeIndex([t0] * len(frame)).as_unit("us")
        return frame


class NextWeeksMembership(Leaky):
    def membership_history(self, t0, weeks):
        frame = self._store.membership_history(t0, weeks)
        extra = frame.tail(1).copy()
        extra["week"] = extra["week"] + WEEK
        return pd.concat([frame, extra], ignore_index=True)


class ServesAnySymbol(Leaky):
    """Skips the exposure rule: an unexposed symbol comes back as a column of NaN."""

    def bars(self, field, t0, hours, symbols):
        exposed = self._store.exposed_symbols(t0)
        frame = self._store.bars(field, t0, hours, [s for s in symbols if s in exposed])
        return frame.reindex(columns=pd.Index(symbols, dtype="str", name="symbol"))


class ExtraColumn(Leaky):
    def bars(self, field, t0, hours, symbols):
        frame = self._store.bars(field, t0, hours, symbols)
        hidden = sorted(set(self._store.symbols) - self._store.exposed_symbols(t0))[0]
        frame[hidden] = 1.0
        return frame


class ShortBars(Leaky):
    """Clips its window to fewer hours than asked: a length that could count the data's age."""

    def bars(self, field, t0, hours, symbols):
        return self._store.bars(field, t0, hours, symbols).iloc[1:]


class ShortBuckets(Leaky):
    def open_interest(self, field, t0, hours, symbols):
        return self._store.open_interest(field, t0, hours, symbols).iloc[1:]


class ShortBenchmark(Leaky):
    def benchmark(self, role, field, t0, hours):
        return self._store.benchmark(role, field, t0, hours).iloc[1:]


class FundingPastItsWindow(Leaky):
    def funding(self, t0, days, symbols):
        return self._store.funding(t0, days + 7, symbols)


class MembershipPastItsWindow(Leaky):
    def membership_history(self, t0, weeks):
        return self._store.membership_history(t0, weeks + 1)


class NoticePastItsWindow(Leaky):
    def notices(self, t0):
        frame = self._store.notices(pd.Timestamp("2022-02-21", tz="UTC"))
        old = t0 - WEEK * POLICY.runtime.notices_window_weeks - HOUR
        frame["announced_at"] = pd.DatetimeIndex([old] * len(frame)).as_unit("us")
        return frame


LEAKS = {
    BarAtT0: lambda ctx: ctx.bars("close", hours=5),
    ShortBars: lambda ctx: ctx.bars("close", hours=5),
    ShortBuckets: lambda ctx: ctx.open_interest("oi", hours=5),
    ShortBenchmark: lambda ctx: ctx.benchmark("ETH", "close", hours=5),
    FundingPastItsWindow: lambda ctx: ctx.funding(days=2),
    MembershipPastItsWindow: lambda ctx: ctx.membership_history(weeks=2),
    NoticePastItsWindow: lambda ctx: ctx.notices(),
    BenchmarkAtT0: lambda ctx: ctx.benchmark("BTC", "close", hours=5),
    BucketNotYetAvailable: lambda ctx: ctx.open_interest("oi", hours=5),
    FundingAtT0: lambda ctx: ctx.funding(days=2),
    NoticeAtT0: lambda ctx: ctx.notices(),
    NextWeeksMembership: lambda ctx: ctx.membership_history(weeks=2),
    ExtraColumn: lambda ctx: ctx.bars("close", hours=5),
}


@pytest.mark.parametrize("leak", list(LEAKS), ids=lambda leak: leak.__name__)
def test_a_leaky_store_answer_is_an_organizer_fault(store, weeks, leak):
    t0 = weeks[20]
    call = LEAKS[leak]
    call(context(store, t0))  # the honest store's answer is served
    leaky = context(leak(store), t0)
    with pytest.raises(LeakError):  # R-LEAK-IS-FAULT: never a refusal the strategy sees
        call(leaky)
    assert isinstance(leaky.fault, LeakError)


def test_run_in_process_stops_on_a_store_leak_the_strategy_swallowed(store, weeks):
    class Swallows:
        def decide(self, ctx):
            try:
                ctx.bars("close", hours=5)
            except Exception:  # noqa: BLE001 - the strategy hides the leak on purpose
                pass
            return Book(())

    seen = []
    with pytest.raises(LeakError, match="at or after"):
        run_in_process(
            Swallows(),
            BarAtT0(store),
            weeks[20:22],
            limits=LIMITS,
            run_seed=SEED,
            on_week=seen.append,
        )
    assert seen == []


def test_the_context_checks_exposure_itself(store, weeks):
    t0 = weeks[20]
    hidden = sorted(set(store.symbols) - store.exposed_symbols(t0))[0]
    leaky = context(ServesAnySymbol(store), t0)
    assert leaky.bars("close", hours=2, symbols=["BTCUSDT"]).shape == (2, 1)
    error = refusal(lambda: leaky.bars("close", hours=2, symbols=["BTCUSDT", hidden]))
    assert error.kind == "CausalityError" and repr(hidden) in error.message


# --------------------------------------------------------------------------------------------------
# the in-process pass


def test_load_strategy_resolves_t8sdk_to_this_sdk():
    strategy = load_strategy(FIXTURES / "rng.py")
    module = __import__(type(strategy).__module__)
    assert module.t8sdk.Book is Book
    assert load_strategy(FIXTURES / "rng.py") is not strategy  # each load builds afresh


def test_run_in_process_hands_back_the_last_valid_book(store, weeks):
    mondays = weeks[2:12]
    stream = run_in_process(
        load_strategy(FIXTURES / "stateful.py"), store, mondays, limits=LIMITS, run_seed=SEED
    )
    statuses = [w.status for w in stream.weeks]
    expected = ["invalid" if decision_index(t) % 5 == 3 else "valid" for t in mondays]
    assert statuses == expected and "invalid" in statuses
    assert [w.decision_time for w in stream.weeks] == mondays
    again = run_in_process(
        load_strategy(FIXTURES / "stateful.py"), store, mondays, limits=LIMITS, run_seed=SEED
    )
    assert again.sha256() == stream.sha256()


def test_run_in_process_records_invalid_books_and_errors(store, weeks):
    mondays = weeks[4:8]
    stream = run_in_process(
        load_strategy(FIXTURES / "invalid.py"), store, mondays, limits=LIMITS, run_seed=SEED
    )
    for week in stream.weeks:
        assert week.status == "invalid"
        if decision_index(week.decision_time) % 2 == 0:
            for code in ("TOO_FEW", "NOT_IN_UNIVERSE", "GROSS", "STOP_RANGE"):
                assert code in week.detail
            assert len(week.book.positions) == 4
        else:
            assert week.book is None and "NOT_A_BOOK" in week.detail

    class Raises:
        def decide(self, ctx):
            raise KeyError("missing piece")

    errors = run_in_process(Raises(), store, mondays, limits=LIMITS, run_seed=SEED)
    assert {w.status for w in errors.weeks} == {"error"}
    assert "KeyError: 'missing piece'" in errors.weeks[0].detail
    assert errors.weeks[0].detail.count("\n") < 20


def test_run_in_process_records_a_memory_failure_as_memory(store, weeks):
    class Greedy:
        def decide(self, ctx):
            try:
                raise MemoryError("Unable to allocate 16.0 GiB")
            except MemoryError as error:
                raise RuntimeError("could not build the features") from error

    stream = run_in_process(Greedy(), store, weeks[4:6], limits=LIMITS, run_seed=SEED)
    assert [(w.status, w.detail) for w in stream.weeks] == [("error", "memory")] * 2


def test_an_answer_that_cannot_be_encoded_is_a_fault_not_a_strategy_error(store, weeks):
    class ObjectBars(Leaky):
        def bars(self, field, t0, hours, symbols):
            return self._store.bars(field, t0, hours, symbols).astype(object)

    class Reads:
        def decide(self, ctx):
            ctx.bars("close", hours=2)
            return Book(())

    ctx = context(ObjectBars(store), weeks[4])
    with pytest.raises(TypeError, match="dtype object"):
        ctx.bars("close", hours=2)
    assert isinstance(ctx.fault, TypeError)
    with pytest.raises(TypeError, match="dtype object"):
        run_in_process(Reads(), ObjectBars(store), weeks[4:6], limits=LIMITS, run_seed=SEED)


def test_run_in_process_records_system_exit_but_lets_keyboard_interrupt_through(store, weeks):
    class Exits:
        def decide(self, ctx):
            raise SystemExit(3)

    class Interrupted:
        def decide(self, ctx):
            raise KeyboardInterrupt

    stream = run_in_process(Exits(), store, weeks[4:6], limits=LIMITS, run_seed=SEED)
    assert [w.status for w in stream.weeks] == ["error", "error"]
    assert "SystemExit: 3" in stream.weeks[0].detail
    with pytest.raises(KeyboardInterrupt):
        run_in_process(Interrupted(), store, weeks[4:6], limits=LIMITS, run_seed=SEED)


def test_the_store_context_keeps_its_store_out_of_plain_sight(store, weeks):
    ctx = context(store, weeks[4])
    assert not {"store", "_store"} & set(dir(ctx))
    holders = [name for name, value in vars(ctx).items() if value is store]
    assert holders == ["_StoreContext__store"]  # name-mangled: private by convention only


def test_run_in_process_refuses_to_blame_the_strategy_for_a_store_fault(store, weeks):
    class Broken(Leaky):
        def bars(self, field, t0, hours, symbols):
            raise OSError("the disk went away")

    class Swallows:
        def decide(self, ctx):
            try:
                ctx.bars("close", hours=2)
            except Exception:  # noqa: BLE001 - the strategy hides the fault on purpose
                pass
            return Book(())

    with pytest.raises(OSError, match="disk"):
        run_in_process(Swallows(), Broken(store), weeks[4:6], limits=LIMITS, run_seed=SEED)


def test_run_in_process_streams_each_week_and_checks_its_mondays(store, weeks):
    seen = []
    stream = run_in_process(
        load_strategy(FIXTURES / "rng.py"),
        store,
        weeks[3:6],
        limits=LIMITS,
        run_seed=SEED,
        on_week=seen.append,
    )
    assert tuple(seen) == stream.weeks and len(seen) == 3
    assert {w.status for w in stream.weeks} == {"valid"}
    strategy = load_strategy(FIXTURES / "rng.py")
    with pytest.raises(TypeError, match="decide"):
        run_in_process(object(), store, weeks[3:4], limits=LIMITS, run_seed=SEED)
    with pytest.raises(ValueError, match="Monday"):
        run_in_process(strategy, store, [weeks[3] + HOUR], limits=LIMITS, run_seed=SEED)
    with pytest.raises(ValueError, match="increasing"):
        run_in_process(strategy, store, [weeks[4], weeks[3]], limits=LIMITS, run_seed=SEED)
    assert run_in_process(strategy, store, [], limits=LIMITS, run_seed=SEED) == BookStream(())
