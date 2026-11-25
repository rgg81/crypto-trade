"""The broker and its worker: causal data by construction, one book stream everywhere (Task 16).

A team strategy runs in a worker subprocess, ``python -B -s -m t8sdk.worker --strategy <path>``,
started in the parent directory of a verbatim copy of the SDK named ``t8sdk`` (as the kit ships
it). The worker holds no data: its context asks the broker, which answers from the causal store at
the current decision time, through a ``StoreContext``. So look-ahead is impossible by
construction, and the same strategy gives the same book stream in-process, in a plain worker
(team side) and in a worker sealed by ``bwrap --unshare-all`` + ``taskset`` (organizer side).

Covered here: the wire protocol and its codecs; a worker-side ``RemoteContext`` against the
broker's own reply path; and whole runs -- parity, determinism, errors, dead workers, CPU and wall
limits, prints, invalid books, unexposed symbols, protocol garbage, and the sandbox's walls.
"""

from __future__ import annotations

import dataclasses
import inspect
import io
import json
import math
import os
import py_compile
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from tests.tournament.v8_fixtures import fixture_facts, make_fixture_store

from crypto_trade.tournament.v8 import broker as broker_module
from crypto_trade.tournament.v8 import sdk as sdk_package
from crypto_trade.tournament.v8 import windows
from crypto_trade.tournament.v8.books import BookStream, load_strategy, run_in_process
from crypto_trade.tournament.v8.broker import (
    SKIPPED_DETAIL,
    DecisionStats,
    LauncherError,
    SubmissionError,
    WorkerSpec,
    bwrap_argv,
    decide_message,
    reply_to_get,
    run_strategy,
    worker_command,
    worker_env,
)
from crypto_trade.tournament.v8.broker import (
    lost_cause as broker_lost_cause,
)
from crypto_trade.tournament.v8.context import LeakError, StoreContext
from crypto_trade.tournament.v8.engine import WeekBook
from crypto_trade.tournament.v8.policy import POLICY, StrategyRuntime
from crypto_trade.tournament.v8.sdk import Book, BookLimits, Member, Position
from crypto_trade.tournament.v8.sdk.landlock import abi as landlock_abi
from crypto_trade.tournament.v8.sdk.remote import Channel, remote_context
from crypto_trade.tournament.v8.sdk.rpc import (
    ARROW_FRAME,
    HEADER,
    JSON_FRAME,
    MAX_MALFORMED,
    MAX_WORKER_FRAME_BYTES,
    DataRequestError,
    FrameReader,
    ProtocolError,
    book_from_rows,
    book_rows,
    decode_answer,
    decode_limits,
    decode_members,
    dump_json,
    encode_answer,
    encode_limits,
    encode_members,
    encode_result,
    frame,
    json_frame,
    load_json,
    read_frame,
    request_args,
)
from crypto_trade.tournament.v8.sdk.worker import EXIT_MEMORY, is_memory_error
from crypto_trade.tournament.v8.sdk.worker import load_strategy as worker_load_strategy
from crypto_trade.tournament.v8.store import CausalStore
from crypto_trade.tournament.v8.windows import decision_index

ROOT = Path(__file__).resolve().parents[2]
# The SDK this process imports: the repository's, or an isolated copy under mutation.
SDK_DIR = Path(sdk_package.__file__).resolve().parent
FIXTURES = ROOT / "tests" / "fixtures" / "top40v8" / "strategies"
VENV = Path(sys.prefix)
PYTHON = VENV / "bin" / "python"
LIMITS = BookLimits()
SEED = POLICY.runtime.run_seed
RUNTIME = StrategyRuntime(cpu_seconds_per_decision=60.0, wall_seconds_per_decision=120.0)
CPU_2S = StrategyRuntime(cpu_seconds_per_decision=2.0, wall_seconds_per_decision=30.0)
WALL_2S = StrategyRuntime(cpu_seconds_per_decision=30.0, wall_seconds_per_decision=2.0)
WALL_3S = StrategyRuntime(cpu_seconds_per_decision=30.0, wall_seconds_per_decision=3.0)
# R-WORKER-MEMORY test caps: 512 MiB holds the SDK worker (it needs about 300 MiB of address
# space); scipy alone needs about 510 MiB, so the BLAS case runs under 1 GiB.
MEMORY_512 = StrategyRuntime(
    cpu_seconds_per_decision=60.0, wall_seconds_per_decision=120.0, max_memory_mb=512
)
SPIN_1024 = StrategyRuntime(
    cpu_seconds_per_decision=2.0, wall_seconds_per_decision=60.0, max_memory_mb=1024
)
MIB = 2**20
EPSILON = 1e-6  # float rounding of clock-tick sums (59 ticks can read as 0.5899999999999999 s)
CPU_1S = StrategyRuntime(cpu_seconds_per_decision=1.0, wall_seconds_per_decision=30.0)
MAX_HOURS = POLICY.runtime.max_lookback_hours  # R-FIXED-LOOKBACK
MAX_DAYS = POLICY.runtime.max_lookback_days
MAX_WEEKS = POLICY.runtime.max_lookback_weeks
PIN = min(os.sched_getaffinity(0))  # a CPU this process may already use: never widen the set
PARITY = slice(3, 9)
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")
LANDLOCK = landlock_abi()  # this kernel's Landlock ABI, or why it is unavailable here
needs_landlock_net = pytest.mark.skipif(
    not (isinstance(LANDLOCK, int) and LANDLOCK >= 4),
    reason=f"Landlock TCP rules need ABI 4 or later; here: {LANDLOCK}",
)
SANDBOX_ROOT = ["bin", "dev", "home", "lib", "lib64", "proc", "sdk", "strategy", "tmp", "usr"]


@pytest.fixture(scope="module")
def store(tmp_path_factory) -> CausalStore:
    return CausalStore.open(make_fixture_store(tmp_path_factory.mktemp("broker")))


@pytest.fixture(scope="module")
def weeks(store) -> list[pd.Timestamp]:
    return list(store.weeks)


@pytest.fixture(scope="module")
def kit(tmp_path_factory) -> Path:
    """The SDK copied verbatim as the package ``t8sdk``, exactly as the team kit ships it."""

    parent = tmp_path_factory.mktemp("kit")
    shutil.copytree(SDK_DIR, parent / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    return parent


@pytest.fixture(scope="module")
def reference(store, weeks) -> BookStream:
    """The stateless fixture's stream, run in-process: the parity reference."""

    strategy = load_strategy(FIXTURES / "stateless.py")
    return run_in_process(strategy, store, weeks[PARITY], limits=LIMITS, run_seed=SEED)


def worker(kit: Path, mode: str) -> WorkerSpec:
    return plain(kit) if mode == "plain" else sealed(kit)


BOTH = ["plain", pytest.param("bwrap", marks=needs_bwrap)]


def plain(kit: Path) -> WorkerSpec:
    return WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="plain")


def sealed(kit: Path) -> WorkerSpec:
    return WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="bwrap", cpus=(PIN,), venv=VENV)


def run(path: Path, store, mondays, worker: WorkerSpec, runtime=RUNTIME, **kwargs) -> BookStream:
    """Run a strategy: a staged ``strategy.py`` as it is, any other file (a fixture) staged
    first into a submission directory of its own for the length of the run."""

    if Path(path).name == "strategy.py":
        return run_strategy(
            path, store, mondays, limits=LIMITS, runtime=runtime, worker=worker, **kwargs
        )
    with tempfile.TemporaryDirectory(prefix="t8-submission-") as directory:
        return run_strategy(
            submit(path, Path(directory)),
            store,
            mondays,
            limits=LIMITS,
            runtime=runtime,
            worker=worker,
            **kwargs,
        )


def submit(fixture: Path, directory: Path, params: dict | None = None) -> Path:
    """A submission directory holding only ``strategy.py``: the fixture's source, with its
    ``PARAMS`` line filled in when ``params`` is given."""

    source = Path(fixture).read_text()
    if params is not None:
        line = "PARAMS: dict = {}  # filled in by the test\n"
        assert source.count(line) == 1, f"{fixture.name} has no PARAMS line"
        source = source.replace(line, f"PARAMS: dict = {params!r}\n")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "strategy.py"
    target.write_text(source)
    return target


def statuses(stream: BookStream) -> list[str]:
    return [week.status for week in stream.weeks]


def assert_identical(served: pd.DataFrame | pd.Series, direct: pd.DataFrame | pd.Series) -> None:
    """Equal values bit for bit, equal dtypes, equal labels and names."""

    assert type(served) is type(direct)
    if isinstance(direct, pd.Series):
        pd.testing.assert_series_equal(served, direct, check_exact=True)
        assert served.name == direct.name
        floats = [(served, direct)] if direct.dtype == np.float64 else []
    else:
        pd.testing.assert_frame_equal(served, direct, check_exact=True)
        assert served.columns.dtype == direct.columns.dtype
        assert served.columns.name == direct.columns.name
        assert [str(t) for t in served.dtypes] == [str(t) for t in direct.dtypes]
        floats = [
            (served.iloc[:, j], direct.iloc[:, j])
            for j in range(direct.shape[1])
            if direct.dtypes.iloc[j] == np.float64
        ]
    assert type(served.index) is type(direct.index)
    assert served.index.name == direct.index.name
    assert str(served.index.dtype) == str(direct.index.dtype)
    for a, b in floats:  # NaN payloads and the sign of zero included
        assert np.array_equal(a.to_numpy().view(np.int64), b.to_numpy().view(np.int64))


# --------------------------------------------------------------------------------------------------
# frames and messages


def test_frames_round_trip_through_a_stream():
    blob = bytes(range(256)) * 10
    frames = [frame(JSON_FRAME, b'{"op":"x"}'), frame(ARROW_FRAME, blob), json_frame({"op": "bye"})]
    stream = io.BytesIO(b"".join(frames))
    assert read_frame(stream) == (b"J", b'{"op":"x"}')
    assert read_frame(stream) == (b"A", blob)
    assert load_json(read_frame(stream)[1]) == {"op": "bye"}
    with pytest.raises(EOFError):
        read_frame(stream)
    for cut in (frames[1][:-1], frames[0][:2]):
        with pytest.raises(ProtocolError):
            read_frame(io.BytesIO(cut))


def test_a_frame_reader_assembles_frames_from_any_pieces():
    data = b"".join(json_frame({"op": "get", "n": i}) for i in range(5))
    reader = FrameReader()
    got = []
    for byte in data:
        reader.feed(bytes([byte]))
        while (popped := reader.pop()) is not None:
            got.append(load_json(popped[1]))
    assert got == [{"op": "get", "n": i} for i in range(5)] and reader.pending == 0


def test_oversized_empty_and_unknown_frames_are_refused_from_the_header():
    reader = FrameReader(limit=MAX_WORKER_FRAME_BYTES)
    reader.feed(HEADER.pack(MAX_WORKER_FRAME_BYTES + 1))  # no body has arrived yet
    with pytest.raises(ProtocolError, match="cap"):
        reader.pop()
    for bad in (HEADER.pack(0), HEADER.pack(3) + b"Xab"):
        reader = FrameReader()
        reader.feed(bad)
        with pytest.raises(ProtocolError):
            reader.pop()
    with pytest.raises(ValueError):
        frame(b"X", b"")


def test_json_messages_are_strict():
    with pytest.raises(ValueError):
        dump_json({"x": math.nan})
    assert dump_json({"s": "é"}) == b'{"s":"\\u00e9"}'
    for body in (b'{"x": NaN}', b'{"x": -Infinity}', b'{"a": 1, "a": 2}', b"[1]", b"\xff", b"{"):
        with pytest.raises(ProtocolError):
            load_json(body)


# --------------------------------------------------------------------------------------------------
# codecs


def test_every_store_answer_crosses_the_wire_exactly(store, weeks):
    t0 = weeks[-1]
    names = [m.symbol for m in store.membership(t0)]
    answers = [
        store.bars("close", t0, 100, names),
        store.bars("trades", t0, 10, names),
        store.open_interest("oi", t0, 100, names),
        store.benchmark("BTC", "volume", t0, 30),
        store.funding(t0, 5, names),
        store.membership_history(t0, 3),
        store.notices(t0),
    ]
    assert len(answers[-1]) >= 1
    for answer in answers:
        assert_identical(decode_answer(encode_answer(answer)), answer)


def test_edge_answers_cross_the_wire_exactly():
    stamps = pd.DatetimeIndex(["2021-01-04", "2021-01-04 01:00"], tz="UTC").as_unit("us")
    labels = pd.Index(["AUSDT", "BUSDT"], dtype="str", name="symbol")
    wide = pd.DataFrame(
        [[math.nan, -0.0], [5e-324, math.inf]], index=stamps.rename("open_time"), columns=labels
    )
    long = pd.DataFrame(
        {
            "t": pd.DatetimeIndex([stamps[0], pd.NaT]).as_unit("us"),
            "s": pd.array(["X", None], dtype="str"),
            "n": np.array([1, -2], dtype=np.int64),
            "b": np.array([True, False]),
            "v": np.array([math.nan, 1.5]),
        }
    )
    for answer in (
        wide,
        wide.iloc[:0],
        wide[[]],
        long,
        long.iloc[:0].reset_index(drop=True),
        pd.Series([1.0, math.nan], name="BTC"),
        pd.Series([2.5], index=stamps[:1].rename("open_time"), name=None),
    ):
        assert_identical(decode_answer(encode_answer(answer)), answer)
    back = decode_answer(encode_answer(wide))
    assert math.copysign(1.0, back.iloc[0, 1]) == -1.0 and back.iloc[1, 0] == 5e-324
    with pytest.raises(TypeError):
        encode_answer(pd.DataFrame({"x": [object()]}))
    with pytest.raises(TypeError):
        encode_answer(wide.set_axis(pd.Index([0, 1]), axis=0))
    with pytest.raises(ProtocolError):
        decode_answer(b"not an arrow stream")


def test_books_members_and_limits_cross_exactly():
    awkward = [0.1, -0.0, 5e-324, math.nan, math.inf, 1 / 3]
    book = Book(tuple(Position(f"S{i}USDT", w, abs(w)) for i, w in enumerate(awkward)))
    back = book_from_rows(json.loads(json.dumps(book_rows(book))))
    assert [p.weight.hex() for p in back.positions] == [w.hex() for w in awkward]
    assert [p.stop.hex() for p in back.positions] == [abs(w).hex() for w in awkward]
    assert [p.symbol for p in back.positions] == [p.symbol for p in book.positions]

    members = (Member("BTCUSDT", 1, 1.5e10 / 3), Member("ETHUSDT", 2, 5e-324))
    assert decode_members(json.loads(json.dumps(encode_members(members)))) == members
    assert decode_limits(json.loads(json.dumps(encode_limits(LIMITS)))) == LIMITS

    good = encode_limits(LIMITS)
    for bad in ({**good, "gross": "1"}, {**good, "min_positions": 10.0}, {"gross": 1.0}, [1]):
        with pytest.raises(ProtocolError):
            decode_limits(bad)
    for bad in ([["A", 1]], [["A", True, "0x1p+0"]], [[1, 1, "0x1p+0"]], "x", [["A", 1, 1.5]]):
        with pytest.raises(ProtocolError):
            decode_members(bad)
    for bad in ([["A", "0x1p+0"]], [["A", 0.5, "0x1p+0"]], [["A", "half", "0x1p+0"]], {}):
        with pytest.raises(ProtocolError):
            book_from_rows(bad)


def test_results_that_are_not_books_travel_as_their_problems():
    assert encode_result({"a": 1}) == {
        "op": "book",
        "positions": None,
        "malformed": ["expected a Book, got a dict"],
    }
    many = encode_result(Book(tuple(range(150))))
    assert len(many["malformed"]) == MAX_MALFORMED + 1
    assert many["malformed"][-1] == "... and 50 more"
    huge = encode_result(Book((Position("AUSDT", 10**400, np.float32(0.1)),)))
    assert huge["positions"] == [["AUSDT", "inf", float(np.float32(0.1)).hex()]]


def test_request_arguments_are_normalised_for_both_contexts():
    args = {"field": "close", "hours": np.int64(5), "symbols": ("AUSDT", np.str_("BUSDT"))}
    normal = request_args("bars", args)
    assert normal == {"field": "close", "hours": 5, "symbols": ["AUSDT", "BUSDT"]}
    assert type(normal["hours"]) is int and {type(s) for s in normal["symbols"]} == {str}
    assert request_args("notices", {}) == {}
    assert request_args("benchmark", {"role": "ETH", "field": "low", "hours": 2})["role"] == "ETH"
    for kind, bad in (
        ("nope", {}),
        (3, {}),
        ("bars", {"field": "close"}),
        ("bars", [("field", "close")]),
        ("notices", {"x": 1}),
        ("membership", {"weeks": 1, "extra": 2}),
    ):
        with pytest.raises(DataRequestError):
            request_args(kind, bad)


# --------------------------------------------------------------------------------------------------
# a remote context against the broker's own reply path


class Wire:
    """A worker's pipe pair, answered in-process by the broker's get handler: what the worker
    writes is parsed as frames, and each request is answered with exactly the bytes the broker
    would send."""

    def __init__(self, ctx: StoreContext) -> None:
        self.ctx = ctx
        self.inbox = bytearray()
        self.frames = FrameReader()

    def write(self, data: bytes) -> int:
        self.frames.feed(bytes(data))
        return len(data)

    def flush(self) -> None:
        while (got := self.frames.pop()) is not None:
            self.inbox += reply_to_get(self.ctx, load_json(got[1]))

    def read(self, count: int) -> bytes:
        chunk = bytes(self.inbox[:count])
        del self.inbox[:count]
        return chunk


@needs_bwrap
def test_capped_windows_hash_alike_in_every_mode(store, weeks, kit):
    """R-FIXED-LOOKBACK through the workers: two-year windows, NaN-padded before the data starts
    at the early weeks, give the same book stream in-process, plain and sealed."""

    mondays = weeks[1:4]
    fixture = FIXTURES / "lookback.py"
    in_process = run_in_process(
        load_strategy(fixture), store, mondays, limits=LIMITS, run_seed=SEED
    )
    assert statuses(in_process) == ["valid"] * len(mondays)
    for mode in ("plain", "bwrap"):
        assert run(fixture, store, mondays, worker(kit, mode)).sha256() == in_process.sha256()


@pytest.mark.parametrize("which", [-1, 1], ids=["late", "early"])
def test_a_remote_context_sees_exactly_what_a_store_context_sees(store, weeks, which):
    t0 = weeks[which]  # early: windows reach back past the data start (R-FIXED-LOOKBACK)
    previous = Book((Position("ETHUSDT", -0.5, 0.1), Position("BTCUSDT", 0.5, 1 / 30)))
    local = StoreContext(store, t0, previous_book=previous, limits=LIMITS, run_seed=SEED)
    serving = StoreContext(store, t0, previous_book=previous, limits=LIMITS, run_seed=SEED)
    wire = Wire(serving)
    message = load_json(dump_json(decide_message(serving)))
    limits = decode_limits(load_json(dump_json(encode_limits(LIMITS))))
    remote = remote_context(Channel(wire, wire), message, limits=limits, seed=SEED)

    for name in ("decision_time", "universe", "previous_book", "limits"):
        assert getattr(remote, name) == getattr(local, name), name
    assert set(message) == {"op", "decision_time", "universe", "previous_book"}  # no week index
    assert not hasattr(remote, "decision_index")
    assert remote.decision_time.unit == "us" and remote.decision_time.tz == local.decision_time.tz
    assert np.array_equal(remote.rng().random(5), local.rng().random(5))

    names = [m.symbol for m in local.universe][:6]
    for call in (
        lambda c: c.bars("close", hours=200),
        lambda c: c.bars("taker_buy_volume", hours=30, symbols=names),
        lambda c: c.open_interest("oi_value", hours=100, symbols=names),
        lambda c: c.funding(days=10),
        lambda c: c.benchmark("ETH", "low", hours=60),
        lambda c: c.membership_history(weeks=5),
        lambda c: c.notices(),
        lambda c: c.bars("close", hours=MAX_HOURS),  # the caps: fixed shapes, NaN-padded early
        lambda c: c.open_interest("oi", hours=MAX_HOURS, symbols=names),
        lambda c: c.benchmark("BTC", "open", hours=MAX_HOURS),
        lambda c: c.funding(days=MAX_DAYS),
        lambda c: c.membership_history(weeks=MAX_WEEKS),
    ):
        assert_identical(call(remote), call(local))

    hidden = sorted(set(store.symbols) - store.exposed_symbols(t0))[0]
    for call in (
        lambda c: c.bars("close", hours=5, symbols=[names[0], hidden]),
        lambda c: c.bars("close", hours=0),
        lambda c: c.funding(days=2, symbols="BTCUSDT"),
        lambda c: c.benchmark("DOGE", "close", hours=3),
        lambda c: c.bars("close", hours=MAX_HOURS + 1),
        lambda c: c.membership_history(weeks=MAX_WEEKS + 1),
    ):
        with pytest.raises(DataRequestError) as remote_refusal:
            call(remote)
        with pytest.raises(DataRequestError) as local_refusal:
            call(local)
        assert str(remote_refusal.value) == str(local_refusal.value)
        assert remote_refusal.value.kind == local_refusal.value.kind
    remote.close()
    with pytest.raises(DataRequestError, match="ContextClosed"):
        remote.notices()


def test_the_broker_answers_a_bad_request_with_an_error_frame(store, weeks):
    ctx = StoreContext(store, weeks[10], previous_book=None, limits=LIMITS, run_seed=SEED)
    for message in (
        {"op": "get", "kind": "bars", "args": {"field": "close", "hours": -3, "symbols": None}},
        {"op": "get", "kind": "everything", "args": {}},
        {"op": "get", "kind": "bars", "args": "all of it"},
    ):
        reply = io.BytesIO(reply_to_get(ctx, message))
        answer = load_json(read_frame(reply)[1])
        assert answer["op"] == "error" and answer["kind"] in ("TypeError", "ValueError")
        assert reply.read() == b""
    with pytest.raises(ProtocolError):
        reply_to_get(ctx, {"op": "get", "kind": "notices", "args": {}, "sneaky": 1})


# --------------------------------------------------------------------------------------------------
# whole runs


def test_a_plain_worker_gives_the_in_process_stream(store, weeks, kit, reference):
    assert set(statuses(reference)) == {"valid"}
    stream = run(FIXTURES / "stateless.py", store, weeks[PARITY], plain(kit))
    assert stream.sha256() == reference.sha256()
    assert stream == reference


@needs_bwrap
def test_a_sealed_worker_gives_the_in_process_stream(store, weeks, kit, reference):
    stream = run(FIXTURES / "stateless.py", store, weeks[PARITY], sealed(kit))
    assert stream.sha256() == reference.sha256()
    assert stream == reference


@pytest.mark.parametrize(("name", "span"), [("stateful", slice(2, 12)), ("rng", slice(3, 9))])
def test_stateful_and_random_streams_repeat_exactly(store, weeks, kit, name, span):
    mondays = weeks[span]
    first = run(FIXTURES / f"{name}.py", store, mondays, plain(kit))
    second = run(FIXTURES / f"{name}.py", store, mondays, plain(kit))
    local = run_in_process(
        load_strategy(FIXTURES / f"{name}.py"), store, mondays, limits=LIMITS, run_seed=SEED
    )
    assert first.sha256() == second.sha256() == local.sha256()
    assert set(statuses(first)) <= {"valid", "invalid"} and "valid" in statuses(first)
    if name == "stateful":  # the deliberate invalid weeks, and nothing else
        assert statuses(first) == [
            "invalid" if decision_index(t) % 5 == 3 else "valid" for t in mondays
        ]


def test_a_raise_is_an_error_week_and_a_dead_worker_is_replaced(store, weeks, kit):
    mondays = weeks[4:8]
    assert [decision_index(t) % 4 for t in mondays] == [0, 1, 2, 3]
    seen = []
    stream = run(FIXTURES / "crashes.py", store, mondays, plain(kit), on_week=seen.append)
    assert statuses(stream) == ["valid", "error", "error", "valid"]
    assert tuple(seen) == stream.weeks
    raised = stream.weeks[1].detail
    assert (
        raised.startswith("Traceback")
        and f"ValueError: boom at decision {decision_index(mondays[1])}" in raised
    )
    assert len(raised.splitlines()) <= 20
    assert "exited" in stream.weeks[2].detail and "7" in stream.weeks[2].detail


def test_the_cpu_limit_times_out_and_the_next_week_recovers(store, weeks, kit):
    mondays = [weeks[4], weeks[5], weeks[7]]
    assert [decision_index(t) % 4 for t in mondays] == [0, 1, 3]
    started = time.monotonic()
    stream = run(FIXTURES / "slow.py", store, mondays, plain(kit), runtime=CPU_2S)
    assert statuses(stream) == ["valid", "timeout", "valid"]
    assert "CPU" in stream.weeks[1].detail and stream.weeks[1].book is None
    assert time.monotonic() - started < 25


def test_a_restart_rebuilds_the_strategy_state_and_a_skip_replays_it(store, weeks, kit, tmp_path):
    """R-TIMEOUT-SKIP: a stateful strategy (desk_momentum) times out at one Monday; the restarted
    worker replays the earlier Mondays before it takes the next one, so the run is exactly a
    replay that skips the timed-out Monday without calling ``decide()`` -- and not a strategy that
    forgot everything at the restart."""

    mondays = weeks[4:12]
    stuck = mondays[3]
    hang = submit(FIXTURES / "desk_momentum.py", tmp_path / "hang", {"hang": stuck.isoformat()})
    started: list = []
    live = run(hang, store, mondays, plain(kit), runtime=CPU_2S, on_up=started.append)
    assert statuses(live)[3] == "timeout" and "CPU" in live.weeks[3].detail
    assert len(started) == 2  # one restart
    assert all(w.status == "valid" for i, w in enumerate(live.weeks) if i != 3)
    clean = submit(FIXTURES / "desk_momentum.py", tmp_path / "clean")
    called: list = []
    replay = run(
        clean,
        store,
        mondays,
        plain(kit),
        runtime=CPU_2S,
        skip=[stuck],
        on_decision=lambda t, stats: called.append(t),
    )
    assert replay.weeks[3].status == "timeout" and replay.weeks[3].detail == SKIPPED_DETAIL
    assert called == [t for t in mondays if t != stuck]  # decide() never called for it
    assert replay.sha256() == live.sha256()
    assert [w.book for w in replay.weeks] == [w.book for w in live.weeks]
    forgot = run(clean, store, mondays[4:], plain(kit))  # a strategy built afresh at the restart
    assert forgot.sha256() != BookStream(live.weeks[4:]).sha256()
    with pytest.raises(ValueError, match="outside the run"):
        run(clean, store, mondays[:2], plain(kit), skip=[mondays[5]])


def test_a_lost_week_is_reported_with_its_cause_and_a_returned_one_is_not(store, weeks, kit):
    """R-WORKER-LOST: a strategy exception returned (its worker lives on) -- not lost; a worker
    that exits is lost (``death``), a CPU overrun too (``timeout``); ``lost_cause`` reads the same
    causes back from the stream, and a memory week reads as ``memory``."""

    mondays = weeks[4:8]
    lost: list = []
    stream = run(
        FIXTURES / "crashes.py", store, mondays, plain(kit), on_lost=lambda *a: lost.append(a)
    )
    assert statuses(stream) == ["valid", "error", "error", "valid"]
    assert lost == [(mondays[2], "death")]
    assert [broker_lost_cause(w) for w in stream.weeks] == [None, None, "death", None]
    slow: list = []
    timed = run(
        FIXTURES / "slow.py",
        store,
        [weeks[4], weeks[5]],
        plain(kit),
        runtime=CPU_2S,
        on_lost=lambda *a: slow.append(a),
    )
    assert slow == [(weeks[5], "timeout")] and broker_lost_cause(timed.weeks[1]) == "timeout"
    # R-LOST-EXPLICIT: only the record is read, never the wording
    memory = WeekBook(weeks[4], "error", None, "memory", True, "memory")
    assert broker_lost_cause(memory) == "memory"
    assert broker_lost_cause(WeekBook(weeks[4], "error", None, "memory")) is None  # it returned
    assert broker_lost_cause(WeekBook(weeks[4], "invalid", None, "TOO_FEW")) is None
    with pytest.raises(ValueError, match="re-run the catch-up"):
        broker_lost_cause(WeekBook(weeks[4], "error", None, "memory", None))


def _lost_run(store, mondays, kit, tmp_path, mode):
    """desk_momentum hangs at ``mondays[4]`` (a CPU timeout); while a marker file exists, its
    restarted worker's catch-up of ``mondays[2]`` fails (``exit9`` a death, ``exit3`` memory,
    ``garbage`` a protocol violation) or its build raises (``build``). The test arms the marker
    from ``on_week`` -- after ``mondays[2]`` (or the hang) was decided -- and removes it once the
    failed Monday is booked: the first worker succeeded where the restarted one failed."""

    hang_at, marker_at = mondays[4], mondays[2]
    directory = tmp_path / mode
    marker = directory / "marker"
    params = {
        "hang": hang_at.isoformat(),
        "marker": str(marker),
        "marker_mode": mode,
        "marker_at": marker_at.isoformat(),
    }
    source = submit(FIXTURES / "desk_momentum.py", directory, params)
    arm_at = hang_at if mode == "build" else marker_at

    def on_week(week):
        if week.decision_time == arm_at:
            marker.write_text("armed")
        if week.decision_time == mondays[5]:
            marker.unlink(missing_ok=True)

    reported: list = []
    stream = run(
        source,
        store,
        mondays,
        plain(kit),
        runtime=CPU_2S,
        on_week=on_week,
        on_lost=lambda *a: reported.append(a),
    )
    return stream, reported


@pytest.mark.parametrize(
    ("mode", "cause", "said"),
    [
        ("exit9", "catch-up", "(death)"),
        ("exit3", "catch-up", "(memory)"),
        ("garbage", "catch-up", "(protocol)"),
        ("build", "start", "cannot be built"),
    ],
)
def test_a_failed_catch_up_or_start_is_recorded_lost(
    store, weeks, kit, tmp_path, mode, cause, said
):
    """R-LOST-EXPLICIT (the re-review's L1): a restarted worker whose catch-up fails -- a death,
    a memory death, a protocol violation -- or whose build raises is recorded lost on the Monday
    it was started for, with its cause, in the stream itself; a replay that skips the recorded
    lost weeks books the same stream."""

    mondays = weeks[4:12]
    stream, reported = _lost_run(store, mondays, kit, tmp_path, mode)
    hang, failed = mondays[4], mondays[5]
    recorded = [(w.decision_time, w.lost_cause) for w in stream.weeks if w.lost]
    assert recorded == [(hang, "timeout"), (failed, cause)] == reported
    assert all(w.lost is False for w in stream.weeks if w.decision_time not in (hang, failed))
    assert broker_lost_cause(stream.weeks[5]) == cause and said in stream.weeks[5].detail
    if mode != "build":
        assert str(mondays[2].date()) in stream.weeks[5].detail  # the Monday it replayed
    clean = submit(FIXTURES / "desk_momentum.py", tmp_path / f"{mode}-clean")
    skip = {w.decision_time: (w.status, w.lost_cause) for w in stream.weeks if w.lost}
    replay = run(clean, store, mondays, plain(kit), skip=skip)
    assert replay.sha256() == stream.sha256()
    assert [(w.decision_time, w.lost_cause) for w in replay.weeks if w.lost] == recorded


def test_the_lost_record_stays_outside_the_stream_hash(store, kit):
    """R-LOST-EXPLICIT: streams that never lost a worker hash exactly as before the record existed
    (pinned: the shas the re-review measured on the broker before it), every week of them recorded
    not lost; and a week's record never moves a hash."""

    decisions = list(windows.mondays(store.start + pd.Timedelta(days=2), store.end))[:30]
    for fixture, pinned in (
        ("desk_momentum.py", "71963fb14dc2c830"),
        ("honest_rank.py", "9571e5f3951d6fd5"),
    ):
        stream = run(FIXTURES / fixture, store, decisions, plain(kit))
        assert stream.sha256()[:16] == pinned, fixture
        assert all(week.lost is False and week.lost_cause == "" for week in stream.weeks)
    t = decisions[0]
    kept = BookStream((WeekBook(t, "error", None, "x"),))
    lost = BookStream((WeekBook(t, "error", None, "x", True, "death"),))
    unknown = BookStream((WeekBook(t, "error", None, "x", None),))
    assert kept.sha256() == lost.sha256() == unknown.sha256()


def test_a_failed_catch_up_fails_the_monday_being_started(store, weeks, monkeypatch):
    """A catch-up decision that fails (a deterministic strategy only fails one on a noisy timing)
    kills the restarted worker and fails the Monday being started, naming the week it replayed;
    the lost Mondays are not replayed and each replayed one gets the ``previous_book`` it had."""

    from crypto_trade.tournament.v8 import broker

    book = Book((Position("BTCUSDT", 0.1, 0.05),))
    history = [
        WeekBook(weeks[4], "valid", book),
        WeekBook(weeks[5], "timeout", None, "CPU", True, "timeout"),
        WeekBook(weeks[6], "valid", book),
    ]
    seen: list = []

    def decide(session, ctx, limits, runtime):
        seen.append((ctx.decision_time, ctx.previous_book))
        if ctx.decision_time == weeks[6]:
            return (
                WeekBook(weeks[6], "timeout", None, "the CPU limit", True, "timeout"),
                "timeout",
                None,
            )
        return WeekBook(ctx.decision_time, "valid", book), None, None

    class Session:
        killed = False

        def kill(self):
            Session.killed = True

    monkeypatch.setattr(broker, "_decide", decide)
    session, failure = broker._catch_up(Session(), store, history, {weeks[5]}, LIMITS, RUNTIME)
    assert session is None and Session.killed
    assert failure[0] == "timeout" and str(weeks[6].date()) in failure[1]
    assert seen == [(weeks[4], None), (weeks[6], book)]


def test_the_wall_limit_times_out_and_the_next_week_recovers(store, weeks, kit):
    mondays = [weeks[6], weeks[7]]
    assert [decision_index(t) % 4 for t in mondays] == [2, 3]
    stream = run(FIXTURES / "slow.py", store, mondays, plain(kit), runtime=WALL_2S)
    assert statuses(stream) == ["timeout", "valid"]
    assert "wall" in stream.weeks[0].detail
    # the broker records the lost worker on the timeout week itself (Task 34 polish)
    assert [(w.lost, w.lost_cause) for w in stream.weeks] == [(True, "timeout"), (False, "")]


@needs_bwrap
def test_the_cpu_limit_reaches_into_the_sandbox(store, weeks, kit):
    mondays = [weeks[5], weeks[7]]
    stream = run(FIXTURES / "slow.py", store, mondays, sealed(kit), runtime=CPU_2S)
    assert statuses(stream) == ["timeout", "valid"]
    assert "CPU" in stream.weeks[0].detail


def test_prints_never_reach_the_protocol(store, weeks, kit, reference, tmp_path):
    log = tmp_path / "worker.log"
    stream = run(FIXTURES / "prints.py", store, weeks[PARITY], plain(kit), stderr=log)
    assert stream.sha256() == reference.sha256()
    text = log.read_text()
    for needle in ("building", "deciding", "via sys.__stdout__", "to stderr", '{"op":"bye"}'):
        assert needle in text


def test_invalid_books_are_invalid_weeks_with_their_violations(store, weeks, kit):
    mondays = weeks[4:6]
    stream = run(FIXTURES / "invalid.py", store, mondays, plain(kit))
    assert statuses(stream) == ["invalid", "invalid"]
    for code in ("TOO_FEW", "NOT_IN_UNIVERSE", "GROSS", "STOP_RANGE"):
        assert code in stream.weeks[0].detail
    assert [p.symbol for p in stream.weeks[0].book.positions][-1] == "NOTLISTEDUSDT"
    assert stream.weeks[1].book is None
    assert stream.weeks[1].detail == "invalid book: NOT_A_BOOK: expected a Book, got a dict"
    local = run_in_process(
        load_strategy(FIXTURES / "invalid.py"), store, mondays, limits=LIMITS, run_seed=SEED
    )
    assert local.sha256() == stream.sha256()
    assert [w.detail for w in local.weeks] == [w.detail for w in stream.weeks]


def test_an_unexposed_symbol_is_a_strategy_error(store, weeks, kit, tmp_path):
    late = min(fixture_facts().listings.items(), key=lambda item: item[1])[0]
    before = next(t for t in weeks[1:] if late not in store.exposed_symbols(t))
    after = next(t for t in weeks if late in store.exposed_symbols(t))
    path = submit(FIXTURES / "unexposed.py", tmp_path / "submission", {"symbol": late})
    stream = run(path, store, [before, after], plain(kit))
    assert statuses(stream) == ["error", "valid"]
    assert "DataRequestError: CausalityError" in stream.weeks[0].detail
    assert repr(late) in stream.weeks[0].detail


def test_garbage_on_the_protocol_is_an_error_week_and_a_fresh_worker(store, weeks, kit):
    mondays = weeks[4:8]
    assert [decision_index(t) % 3 for t in mondays] == [2, 0, 1, 2]
    stream = run(FIXTURES / "corrupts.py", store, mondays, plain(kit))
    assert statuses(stream) == ["valid", "valid", "error", "valid"]
    assert "protocol" in stream.weeks[2].detail


@pytest.mark.parametrize("mode", BOTH)
def test_a_worker_reads_no_data_and_writes_nothing(store, weeks, kit, tmp_path, mode):
    if mode == "plain" and not isinstance(LANDLOCK, int):
        pytest.skip(f"a plain worker is walled in by Landlock, unavailable here: {LANDLOCK}")
    secret = tmp_path / "secret.txt"
    secret.write_text("organizer data")
    targets = [str(ROOT / "pyproject.toml"), str(store.root / "manifest.json"), str(secret)]
    for target in targets:
        Path(target).read_bytes()  # each one exists and is readable, here
    path = submit(FIXTURES / "snoop.py", tmp_path / "submission", {"paths": targets})
    stream = run(path, store, weeks[4:5], worker(kit, mode))
    assert statuses(stream) == ["error"]
    detail = stream.weeks[0].detail
    assert "PermissionError: sealed" in detail
    if mode == "plain":  # Landlock: outside the code paths nothing may be read or written
        refusals = [f"{target}: PermissionError" for target in targets]
        refusals.append("write beside itself: PermissionError")
    else:  # bwrap: none of it is in the sandbox, and the strategy directory is read-only
        refusals = [f"{target}: FileNotFoundError" for target in targets]
    for refusal in refusals:
        assert refusal in detail, detail
    assert not (path.parent / "written-by-the-strategy.txt").exists()


def running_from(directory: Path) -> list[int]:
    """The processes whose command line names ``directory``: a worker started for a strategy
    staged there (bwrap names the directory it binds; a plain worker, the file in it)."""

    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                cmdline = Path(f"/proc/{name}/cmdline").read_bytes()
            except OSError:
                continue
            if str(directory).encode() in cmdline:
                found.append(int(name))
    return found


@pytest.mark.parametrize("mode", BOTH)
def test_an_on_up_that_raises_stops_the_run_before_any_strategy_byte_runs(
    store, weeks, kit, tmp_path, mode
):
    """The broker hands ``on_up`` the report while the worker waits for ``load``: refusing it
    (as an official run refuses an unconfined worker) kills the worker before the strategy's
    first statement, and the exception stops the run."""

    strategy = submit(FIXTURES / "sentinel.py", tmp_path / "t8-sentinel-submission")
    log = tmp_path / "stderr.log"
    reports = []

    def refuse(report):
        reports.append(report)
        raise RuntimeError("REFUSED-BY-ON-UP")

    with pytest.raises(RuntimeError, match="REFUSED-BY-ON-UP"):
        run(strategy, store, weeks[4:6], worker(kit, mode), stderr=log, on_up=refuse)
    assert reports == [{"landlock": LANDLOCK}]  # one worker came up, and was refused
    assert "SENTINEL-STRATEGY-RAN" not in log.read_text()
    assert running_from(strategy.parent) == []  # and it is gone
    accepted = []  # the same worker, accepted, runs the file: the sentinel works
    stream = run(strategy, store, weeks[4:6], worker(kit, mode), stderr=log, on_up=accepted.append)
    assert statuses(stream) == ["valid", "valid"] and accepted == [{"landlock": LANDLOCK}]
    assert log.read_text().count("SENTINEL-STRATEGY-RAN") == 1


def hide_proc(monkeypatch) -> None:
    """The broker as a team's Claude Bash sandbox may leave it: nothing under /proc is readable
    (R-KIT-PROC-FALLBACK). The worker is a separate process, unaffected."""

    def hidden(*args, **kwargs):
        raise PermissionError(13, "Permission denied", "/proc")

    monkeypatch.setattr(broker_module, "_proc_readable", lambda pid: False)
    monkeypatch.setattr(broker_module, "_process_table", hidden)


def test_a_hidden_proc_leaves_the_wall_limit_and_the_workers_own_cpu(
    store, weeks, kit, tmp_path, monkeypatch
):
    spin = submit(FIXTURES / "spin.py", tmp_path / "spin", {"seconds": 1.5})
    with_proc = run(spin, store, weeks[4:5], plain(kit), runtime=CPU_1S)
    assert statuses(with_proc) == ["timeout"] and "CPU limit" in with_proc.weeks[0].detail
    hide_proc(monkeypatch)
    seen = []
    record = lambda t0, stats: seen.append(stats)  # noqa: E731
    stream = run(spin, store, weeks[4:5], plain(kit), runtime=CPU_1S, on_decision=record)
    assert statuses(stream) == ["valid"] and len(seen) == 1  # no CPU limit: the wall only
    for stats in seen:
        assert stats.cpu_source == "worker" and stats.peak_vsize_bytes == 0, stats
        assert 1.5 - EPSILON <= stats.cpu_seconds <= 1.9, stats  # its own process_time()

    mondays = [t for t in weeks[4:12] if decision_index(t) % 4 in (0, 2)][:2]
    assert [decision_index(t) % 4 for t in mondays] == [0, 2]  # a book, then an hour's sleep
    seen.clear()
    slow = submit(FIXTURES / "slow.py", tmp_path / "t8-sleeper-submission")
    sleeper = run(slow, store, mondays, plain(kit), runtime=WALL_2S, on_decision=record)
    assert statuses(sleeper) == ["valid", "timeout"] and len(seen) == 2
    assert running_from(slow.parent) == []  # killed through its process group, without /proc
    assert "wall limit" in sleeper.weeks[1].detail
    assert seen[1].cpu_source == "worker" and math.isnan(seen[1].cpu_seconds)  # no reply came
    assert seen[1].wall_seconds >= WALL_2S.wall_seconds_per_decision


@pytest.mark.parametrize("mode", BOTH)
def test_an_official_run_requires_proc_cpu(store, weeks, kit, tmp_path, monkeypatch, mode):
    idle = submit(FIXTURES / "spin.py", tmp_path / "idle", {"seconds": 0.0})
    seen = []
    record = lambda t0, stats: seen.append(stats)  # noqa: E731
    stream = run(
        idle, store, weeks[4:5], worker(kit, mode), require_proc_cpu=True, on_decision=record
    )
    assert statuses(stream) == ["valid"] and [s.cpu_source for s in seen] == ["proc"]
    hide_proc(monkeypatch)
    reports = []
    with pytest.raises(LauncherError, match="require_proc_cpu"):
        run(idle, store, weeks[4:5], worker(kit, mode), require_proc_cpu=True, on_up=reports.append)
    assert reports == []  # refused before the worker was even greeted


def test_each_decision_reports_what_it_cost(store, weeks, kit, tmp_path):
    mondays = weeks[4:7]
    costs = {}
    for seconds in (0.6, 0.0):
        strategy = submit(FIXTURES / "spin.py", tmp_path / f"spin-{seconds}", {"seconds": seconds})
        seen = []
        stream = run(
            strategy,
            store,
            mondays,
            plain(kit),
            on_decision=lambda t0, stats, seen=seen: seen.append((t0, stats)),
        )
        assert statuses(stream) == ["valid"] * len(mondays)
        assert [t0 for t0, _ in seen] == mondays
        assert all(isinstance(stats, DecisionStats) for _, stats in seen)
        assert stream == run(strategy, store, mondays, plain(kit))  # the stats are not the stream
        costs[seconds] = [stats for _, stats in seen]
    for stats in costs[0.6]:  # the spin (within a 10 ms clock tick) plus the decision's own work
        assert 0.59 - EPSILON <= stats.cpu_seconds <= 0.9, (
            stats
        )  # up to the end, past the last poll
        assert stats.cpu_source == "proc"
        assert stats.wall_seconds >= 0.55, stats
        assert 100 * MIB < stats.peak_vsize_bytes <= RUNTIME.max_memory_mb * MIB, stats
    for stats in costs[0.0]:
        assert 0.0 <= stats.cpu_seconds <= 0.1, stats
        assert stats.wall_seconds < 0.5 and stats.peak_vsize_bytes > 100 * MIB, stats


@pytest.mark.parametrize("mode", BOTH)
def test_the_worker_reports_its_landlock_confinement(store, weeks, kit, mode):
    reports = []
    stream = run(
        FIXTURES / "stateless.py", store, weeks[4:6], worker(kit, mode), on_up=reports.append
    )
    assert set(statuses(stream)) == {"valid"}
    assert reports == [{"landlock": LANDLOCK}]  # one worker came up, once
    restarted = []
    run(FIXTURES / "build_raises.py", store, weeks[4:6], worker(kit, mode), on_up=restarted.append)
    assert restarted == [{"landlock": LANDLOCK}] * 2  # a fresh worker each Monday


@needs_landlock_net
def test_a_confined_worker_cannot_connect_over_tcp(store, weeks, kit, tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass  # this process can
        path = submit(FIXTURES / "connect.py", tmp_path / "submission", {"port": port})
        stream = run(path, store, weeks[4:5], plain(kit))
    assert statuses(stream) == ["error"]
    assert stream.weeks[0].detail.endswith("RuntimeError: CONNECT PermissionError")


def test_run_strategy_checks_its_inputs(store, weeks, kit, tmp_path):
    stateless = FIXTURES / "stateless.py"
    (tmp_path / "empty").mkdir()
    for missing in (tmp_path / "empty" / "strategy.py", tmp_path / "nowhere" / "strategy.py"):
        with pytest.raises(FileNotFoundError):  # run_strategy's own check, not a test helper's
            run_strategy(
                missing, store, weeks[4:5], limits=LIMITS, runtime=RUNTIME, worker=plain(kit)
            )
    with pytest.raises(ValueError, match="t8sdk"):
        run(stateless, store, weeks[4:5], plain(tmp_path))
    with pytest.raises(ValueError, match="Monday"):
        run(stateless, store, [weeks[4] + pd.Timedelta(hours=1)], plain(kit))
    with pytest.raises(ValueError, match="increasing"):
        run(stateless, store, [weeks[5], weeks[4]], plain(kit))
    assert run(stateless, store, [], plain(kit)) == BookStream(())


# --------------------------------------------------------------------------------------------------
# the memory cap (R-WORKER-MEMORY)


@pytest.mark.parametrize("mode", BOTH)
def test_the_worker_runs_under_the_runtimes_address_space_cap(store, weeks, kit, mode):
    test_cap = MEMORY_512.max_memory_mb * MIB
    capped = run(FIXTURES / "limits.py", store, weeks[4:5], worker(kit, mode), runtime=MEMORY_512)
    assert statuses(capped) == ["error"]
    assert capped.weeks[0].detail.endswith(f"RuntimeError: RLIMIT_AS={test_cap}:{test_cap}")
    policy_cap = POLICY.runtime.max_memory_mb * MIB
    assert POLICY.runtime.max_memory_mb == RUNTIME.max_memory_mb == 8192
    default = run(FIXTURES / "limits.py", store, weeks[4:5], worker(kit, mode))
    assert default.weeks[0].detail.endswith(f"RuntimeError: RLIMIT_AS={policy_cap}:{policy_cap}")


@pytest.mark.parametrize("mode", BOTH)
def test_running_out_of_memory_is_a_memory_week_and_a_fresh_worker(store, weeks, kit, mode):
    mondays = weeks[4:8]
    assert [decision_index(t) % 4 for t in mondays] == [0, 1, 2, 3]
    stream = run(FIXTURES / "memory.py", store, mondays, worker(kit, mode), runtime=MEMORY_512)
    assert statuses(stream) == ["valid", "error", "error", "valid"], stream
    assert [week.detail for week in stream.weeks[1:3]] == ["memory", "memory"]
    assert stream.weeks[1].book is None and stream.weeks[2].book is None


def test_a_library_that_spins_at_the_cap_is_still_a_memory_week(store, weeks, kit):
    pytest.importorskip("scipy")
    mondays = [weeks[5], weeks[7]]
    assert [decision_index(t) % 4 for t in mondays] == [1, 3]
    stream = run(FIXTURES / "blas_spin.py", store, mondays, plain(kit), runtime=SPIN_1024)
    assert statuses(stream) == ["error", "valid"], stream
    assert stream.weeks[0].detail == "memory"


@pytest.mark.parametrize("mode", BOTH)
def test_the_policy_cap_admits_every_library_a_strategy_may_use(store, weeks, kit, mode):
    for library in ("scipy", "sklearn", "statsmodels", "lightgbm"):
        pytest.importorskip(library)
    stream = run(FIXTURES / "heavy.py", store, weeks[4:6], worker(kit, mode))  # 8192 MiB
    assert statuses(stream) == ["valid", "valid"], [week.detail for week in stream.weeks]


def test_prlimit_caps_the_address_space_in_both_sandboxes(kit, tmp_path):
    strategy = FIXTURES / "rng.py"
    cap = 512 * MIB
    inner = ["prlimit", f"--as={cap}", str(PYTHON), "-B", "-s", "-m", "t8sdk.worker", "--strategy"]
    outside = worker_command(plain(kit), strategy, tmp_path, runtime=MEMORY_512)
    assert outside.argv == [*inner, str(strategy)]
    assert (outside.memory_cap, outside.memory_margin) == (cap, 64 * MIB)
    inside = worker_command(sealed(kit), strategy, tmp_path, runtime=MEMORY_512)
    assert inside.argv[inside.argv.index("--chdir") :] == [
        "--chdir",
        "/sdk",
        *inner,
        "/strategy/rng.py",
    ]
    pinned = dataclasses.replace(plain(kit), cpus=(1,))
    pinned_argv = worker_command(pinned, strategy, tmp_path, runtime=MEMORY_512).argv
    assert pinned_argv == ["taskset", "-c", "1", *outside.argv]
    assert "preexec_fn" not in Path(broker_module.__file__).read_text()  # no Python after fork
    assert POLICY.runtime.memory_margin_mb == 64
    for bad in (0, -1, 2.5, True):
        runtime = dataclasses.replace(MEMORY_512, max_memory_mb=bad)
        with pytest.raises(ValueError, match="max_memory_mb"):
            worker_command(plain(kit), strategy, tmp_path, runtime=runtime)
    for bad in (-1, 512, 2.5, True):
        runtime = dataclasses.replace(MEMORY_512, memory_margin_mb=bad)
        with pytest.raises(ValueError, match="memory_margin_mb"):
            worker_command(plain(kit), strategy, tmp_path, runtime=runtime)


def test_memory_failures_are_recognised_through_their_chain():
    def raised(make):
        try:
            make()
        except BaseException as error:  # noqa: BLE001 - the error itself is the subject
            return error
        raise AssertionError("nothing was raised")

    def chained():
        try:
            raise MemoryError("inner")
        except MemoryError as inner:
            raise RuntimeError("outer") from inner

    def contextual():
        try:
            raise MemoryError("inner")
        except MemoryError:
            raise ValueError("while handling it") from None  # suppressed, still the context

    class UnprintableError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no")

    assert is_memory_error(MemoryError())
    assert is_memory_error(raised(lambda: np.empty(2**57)))  # numpy's _ArrayMemoryError
    assert is_memory_error(raised(chained))
    assert is_memory_error(raised(contextual))
    assert is_memory_error(RuntimeError("std::bad_alloc"))  # LightGBMError's form
    assert not is_memory_error(ValueError("boom"))
    assert not is_memory_error(UnprintableError())
    loop_a, loop_b = ValueError("a"), ValueError("b")
    loop_a.__context__, loop_b.__context__ = loop_b, loop_a
    assert not is_memory_error(loop_a)
    assert EXIT_MEMORY not in (0, 1, 2)


# --------------------------------------------------------------------------------------------------
# the launcher (R-LAUNCHER-FAULT): before "up" no strategy code has run


def broken_kit(tmp_path: Path) -> Path:
    """A kit whose ``t8sdk`` cannot be imported: the interpreter fails before the worker runs."""

    parent = tmp_path / "broken-kit"
    shutil.copytree(SDK_DIR, parent / "t8sdk", ignore=shutil.ignore_patterns("__pycache__"))
    (parent / "t8sdk" / "__init__.py").write_text('raise ImportError("this kit is broken")\n')
    return parent


def test_a_launcher_that_cannot_pin_its_cpu_aborts_the_run(store, weeks, kit):
    seen = []
    spec = dataclasses.replace(plain(kit), cpus=(4095,))
    with pytest.raises(LauncherError) as caught:
        run(FIXTURES / "stateless.py", store, weeks[4:6], spec, on_week=seen.append)
    message = str(caught.value)
    assert "taskset" in message and "Invalid argument" in message, message
    assert seen == []  # not one week was scored


@needs_bwrap
def test_a_sandbox_with_a_missing_bind_source_aborts_the_run(store, weeks, kit, tmp_path):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /nonexistent/t8-python/bin\n")
    spec = WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="bwrap", venv=venv)
    with pytest.raises(LauncherError) as caught:
        run(FIXTURES / "stateless.py", store, weeks[4:6], spec)
    message = str(caught.value)
    assert "Can't find source path" in message and "/nonexistent/t8-python" in message, message


@pytest.mark.parametrize("mode", BOTH)
def test_a_broken_sdk_aborts_the_run(store, weeks, tmp_path, mode):
    spec = worker(broken_kit(tmp_path), mode)
    with pytest.raises(LauncherError) as caught:
        run(FIXTURES / "stateless.py", store, weeks[4:6], spec)
    message = str(caught.value)
    assert "ImportError: this kit is broken" in message, message


@pytest.mark.parametrize("mode", BOTH)
def test_a_build_that_raises_is_an_error_week_every_monday(store, weeks, kit, mode):
    stream = run(FIXTURES / "build_raises.py", store, weeks[4:6], worker(kit, mode))
    assert statuses(stream) == ["error", "error"]
    for week in stream.weeks:
        assert "ValueError: this strategy cannot be built" in week.detail


@pytest.mark.parametrize("mode", BOTH)
def test_a_worker_that_dies_after_it_is_up_is_an_error_week(store, weeks, kit, mode):
    stream = run(FIXTURES / "build_dies.py", store, weeks[4:6], worker(kit, mode))
    assert statuses(stream) == ["error", "error"]  # the run goes on; a fresh worker each Monday
    for week in stream.weeks:
        assert (
            week.detail
            == "while the worker started: the worker exited with code 4 before answering"
        )


def test_a_strategy_that_does_not_parse_is_an_error_week(store, weeks, kit, tmp_path):
    path = tmp_path / "strategy.py"
    path.write_text("def build_strategy(:\n    pass\n")
    stream = run(path, store, weeks[4:5], plain(kit))
    assert statuses(stream) == ["error"]
    assert "SyntaxError" in stream.weeks[0].detail


def test_a_build_that_overruns_is_a_timeout_week(store, weeks, kit):
    stream = run(FIXTURES / "build_spins.py", store, weeks[4:5], plain(kit), runtime=CPU_2S)
    assert statuses(stream) == ["timeout"]
    detail = stream.weeks[0].detail
    assert detail.startswith("while the worker started:") and "CPU" in detail


@pytest.mark.parametrize("mode", BOTH)
def test_a_build_that_runs_out_of_memory_is_a_memory_week(store, weeks, kit, mode):
    stream = run(FIXTURES / "build_memory.py", store, weeks[4:5], worker(kit, mode), MEMORY_512)
    assert [(week.status, week.detail) for week in stream.weeks] == [("error", "memory")]


# --------------------------------------------------------------------------------------------------
# the submission (R-STRATEGY-FROM-SOURCE): exactly the reviewed source bytes run

SOURCE = (
    "class S:\n"
    "    def decide(self, ctx):\n"
    "        raise RuntimeError('RAN-{}')\n\n\n"
    "def build_strategy():\n"
    "    return S()\n"
)


def plant_unchecked_pyc(strategy: Path, scratch: Path) -> Path:
    """An unchecked-hash ``.pyc`` of other code in ``__pycache__`` beside ``strategy``, where the
    import machinery (with no pycache prefix) would take it for ``strategy`` without ever
    comparing it with the source. The path is spelled out: ``cache_from_source`` would follow
    this test process's own ``sys.pycache_prefix``."""

    other = scratch / "other-source" / strategy.name
    other.parent.mkdir(parents=True)
    other.write_text(SOURCE.format("UNREVIEWED-PYC"))
    tag = sys.implementation.cache_tag
    cache = strategy.parent / "__pycache__" / f"{strategy.stem}.{tag}.pyc"
    cache.parent.mkdir(parents=True, exist_ok=True)
    unchecked = py_compile.PycInvalidationMode.UNCHECKED_HASH
    py_compile.compile(str(other), cfile=str(cache), invalidation_mode=unchecked, doraise=True)
    return cache


@pytest.mark.parametrize("mode", BOTH)
def test_a_submission_with_a_planted_pyc_never_runs(store, weeks, kit, tmp_path, mode):
    strategy = tmp_path / "submission" / "strategy.py"
    strategy.parent.mkdir()
    strategy.write_text(SOURCE.format("REVIEWED-SOURCE"))
    plant_unchecked_pyc(strategy, tmp_path)
    reports = []
    with pytest.raises(SubmissionError, match="__pycache__"):
        run(strategy, store, weeks[4:5], worker(kit, mode), on_up=reports.append)
    assert reports == []  # refused before any worker started


def test_the_worker_loader_runs_the_source_never_a_compiled_file(tmp_path, monkeypatch):
    strategy = tmp_path / "submission" / "strategy.py"
    strategy.parent.mkdir()
    strategy.write_text(SOURCE.format("REVIEWED-SOURCE"))
    plant_unchecked_pyc(strategy, tmp_path)
    # where the import machinery would find the planted file (a prefix would hide it from it)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    built = worker_load_strategy(strategy)
    with pytest.raises(RuntimeError, match="RAN-REVIEWED-SOURCE"):
        built.decide(None)
    module = sys.modules["strategy"]
    assert module.__spec__ is None and module.__file__ == "strategy.py"  # R-STRATEGY-IDENTITY
    assert "RAN-{}" not in inspect.getsource(type(built))  # the source that ran, from linecache
    assert "RAN-REVIEWED-SOURCE" in inspect.getsource(type(built))


@needs_bwrap
def test_a_strategy_has_one_identity_in_every_mode(store, weeks, kit, tmp_path):
    """R-STRATEGY-IDENTITY: a strategy that folds ``__name__``, ``__file__``, its code's file name
    and its own source into its books draws the same books in a worker under either sandbox and
    in-process."""

    mondays = weeks[4:8]
    strategy = submit(FIXTURES / "identity.py", tmp_path / "identity")
    streams = {
        mode: run(strategy, store, mondays, worker(kit, mode)) for mode in ("plain", "bwrap")
    }
    in_process = run_in_process(
        load_strategy(strategy), store, mondays, limits=LIMITS, run_seed=SEED
    )
    streams["in-process"] = in_process
    for mode, stream in streams.items():
        assert statuses(stream) == ["valid"] * len(mondays), mode
    assert len({stream.sha256() for stream in streams.values()}) == 1


@pytest.mark.parametrize("mode", [*BOTH, "in-process"])
def test_an_error_weeks_traceback_shows_the_strategys_source_line(
    store, weeks, kit, tmp_path, mode
):
    strategy = submit(FIXTURES / "identity.py", tmp_path / "fails", {"fail": True})
    if mode == "in-process":
        built = load_strategy(strategy)
        load_strategy(
            FIXTURES / "stateless.py"
        )  # a later load takes the name; the run gives it back
        stream = run_in_process(built, store, weeks[4:5], limits=LIMITS, run_seed=SEED)
    else:
        stream = run(strategy, store, weeks[4:5], worker(kit, mode))
    detail = stream.weeks[0].detail
    source = strategy.read_text().splitlines()
    line = next(
        i for i, text in enumerate(source, 1) if 'raise RuntimeError("IDENTITY-FAILS")' in text
    )
    assert statuses(stream) == ["error"]
    shown = f'File "strategy.py", line {line}, in decide\n    {source[line - 1].strip()}\n'
    assert shown in detail, detail  # the line itself, from the source registered in linecache


def test_no_table_of_seeds_recovers_the_week_from_the_draws(store, weeks, kit, tmp_path):
    """R-RNG-FROM-DATA: a strategy that knows the run's seed and tabulates the first draw of every
    index-seeded generator for indices 0 to 1000 finds no match in any week."""

    mondays = weeks[4:10]
    strategy = submit(FIXTURES / "recover_week.py", tmp_path / "recover", {"seed": SEED})
    stream = run(strategy, store, mondays, plain(kit))
    for week in stream.weeks:
        detail = week.detail
        found = json.loads(detail[detail.rindex("RECOVER ") + len("RECOVER ") :])
        assert found["matches"] == [], week.decision_time
    # the same table does find a generator seeded from the week index, as one used to be
    table = load_strategy(strategy).table
    for t0 in mondays:
        old = np.random.default_rng(np.random.SeedSequence([SEED, decision_index(t0)])).random()
        assert ["[seed, index]", decision_index(t0)] in table[old]


TOP_LEVEL = (
    "from __future__ import annotations\n"
    "\n"
    "import dataclasses\n"
    "from typing import ClassVar\n"
    "\n"
    "\n"
    "@dataclasses.dataclass\n"
    "class Settings:\n"
    "    names: ClassVar[int] = 10  # resolved through sys.modules['strategy']\n"
    "    stop: float = 0.1\n"
    "\n"
    "\n"
    "assert [f.name for f in dataclasses.fields(Settings)] == ['stop'], 'ClassVar became a field'\n"
    "raise ValueError('TOP-LEVEL-FAILS')  # shown from the registered source\n"
)


@pytest.mark.parametrize("mode", BOTH)
def test_the_strategy_is_registered_before_its_file_runs(store, weeks, kit, tmp_path, mode):
    """``sys.modules["strategy"]`` and the ``linecache`` entry exist while the file's top level
    runs: a dataclass resolves its string ``ClassVar`` through the module, and a top-level raise
    shows its own line."""

    strategy = tmp_path / "top-level" / "strategy.py"
    strategy.parent.mkdir()
    strategy.write_text(TOP_LEVEL)
    stream = run(strategy, store, weeks[4:5], worker(kit, mode))
    assert statuses(stream) == ["error"]
    shown = (
        'File "strategy.py", line 14, in <module>\n'
        "    raise ValueError('TOP-LEVEL-FAILS')  # shown from the registered source\n"
    )
    assert shown in stream.weeks[0].detail, stream.weeks[0].detail


def test_a_submission_holds_strategy_py_and_nothing_else(store, weeks, kit, tmp_path):
    named = tmp_path / "named" / "team.py"
    named.parent.mkdir()
    named.write_text(SOURCE.format("NAMED"))
    with pytest.raises(SubmissionError, match="strategy.py"):
        run_strategy(named, store, weeks[4:5], limits=LIMITS, runtime=RUNTIME, worker=plain(kit))
    extra = submit(FIXTURES / "rng.py", tmp_path / "extra")
    (extra.parent / "notes.txt").write_text("not code")
    with pytest.raises(SubmissionError, match="notes.txt"):
        run(extra, store, weeks[4:5], plain(kit))
    (extra.parent / "notes.txt").unlink()
    assert statuses(run(extra, store, weeks[4:5], plain(kit))) == ["valid"]


# --------------------------------------------------------------------------------------------------
# the hash (R-STREAM-HASH-CASH) and the broker's resources


@needs_bwrap
def test_a_strategy_that_closes_its_protocol_hashes_alike_in_both_sandboxes(store, weeks, kit):
    mondays = weeks[4:5]
    outside = run(FIXTURES / "closes_protocol.py", store, mondays, plain(kit), runtime=WALL_3S)
    inside = run(FIXTURES / "closes_protocol.py", store, mondays, sealed(kit), runtime=WALL_3S)
    # plain sees the protocol end (error); bwrap's monitor keeps the pipe open (timeout)
    assert set(statuses(outside)) | set(statuses(inside)) <= {"error", "timeout"}
    assert outside.sha256() == inside.sha256()
    timed_out = WeekBook(mondays[0], "timeout", None, "", True, "timeout")
    assert outside.sha256() == BookStream((timed_out,)).sha256()


class LeakyBars:
    """A store that answers every bar request with one row opened at t0 -- one too many."""

    def __init__(self, store: CausalStore) -> None:
        self._store = store

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def bars(self, field, t0, hours, symbols):
        frame = self._store.bars(field, t0, hours, symbols)
        extra = frame.iloc[[-1]].copy()
        extra.index = pd.DatetimeIndex([t0], name=frame.index.name).as_unit("us")
        return pd.concat([frame, extra])


def test_a_store_leak_stops_a_worker_run_as_an_organizer_fault(store, weeks, kit):
    seen = []
    with pytest.raises(LeakError, match="at or after"):  # R-LEAK-IS-FAULT
        run(
            FIXTURES / "stateless.py", LeakyBars(store), weeks[4:6], plain(kit), on_week=seen.append
        )
    assert seen == []  # no week was scored against the strategy


def test_a_missing_launcher_binary_is_a_launcher_error(store, weeks, kit, tmp_path, monkeypatch):
    monkeypatch.setattr(broker_module, "WORKER_PATH", str(tmp_path / "no-binaries-here"))
    with pytest.raises(LauncherError) as caught:
        run(FIXTURES / "stateless.py", store, weeks[4:5], plain(kit))
    assert "prlimit" in str(caught.value) and "No such file" in str(caught.value)


def test_the_kept_stderr_is_capped_per_worker_and_never_blocks_it(store, weeks, kit, tmp_path):
    cap = 50_000
    runtime = dataclasses.replace(RUNTIME, stderr_cap_bytes=cap)
    log = tmp_path / "worker.log"
    mondays = [weeks[4], weeks[5], weeks[7]]
    assert [decision_index(t) % 4 for t in mondays] == [0, 1, 3]
    stream = run(FIXTURES / "floods.py", store, mondays, plain(kit), runtime=runtime, stderr=log)
    assert statuses(stream) == ["valid", "error", "valid"]  # 1 MiB a week, drained past the cap
    data = log.read_bytes()
    marker = f"[broker: this worker's stderr passed {cap} bytes; the rest is dropped]".encode()
    assert data.count(marker) == 2  # one per worker: the restarted worker started afresh
    assert len(data) <= 2 * (cap + len(marker) + 2)
    assert POLICY.runtime.stderr_cap_bytes == 1_048_576


# --------------------------------------------------------------------------------------------------
# what the worker has


@pytest.mark.parametrize("mode", BOTH)
def test_the_worker_cannot_reach_the_log_through_its_stderr(store, weeks, kit, tmp_path, mode):
    log = tmp_path / "worker.log"
    log.write_text("ORGANIZER-SECRET-LINE\n")
    stream = run(FIXTURES / "reopen.py", store, weeks[4:5], worker(kit, mode), stderr=log)
    assert statuses(stream) == ["error"]
    detail = stream.weeks[0].detail
    assert "RuntimeError: REOPEN" in detail and "ORGANIZER-SECRET-LINE" not in detail
    text = log.read_text()
    assert text.startswith("ORGANIZER-SECRET-LINE\n")  # neither read nor truncated
    assert "REOPENED-FOR-WRITING" in text  # what it wrote went down the pipe into the log


def test_the_worker_writes_no_bytecode_even_when_launched_without_dash_b(
    store, weeks, kit, monkeypatch
):
    """``-B`` and ``PYTHONDONTWRITEBYTECODE`` are the launcher's layers; the worker sets
    ``sys.dont_write_bytecode`` itself too, so a launcher that drops both still runs a worker
    that writes no bytecode."""

    def without_dash_b(*args, **kwargs):
        command = worker_command(*args, **kwargs)
        assert command.argv.count("-B") == 1 and command.env["PYTHONDONTWRITEBYTECODE"] == "1"
        env = {k: v for k, v in command.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        argv = [a for a in command.argv if a != "-B"]
        return dataclasses.replace(command, argv=argv, env=env)

    monkeypatch.setattr(broker_module, "worker_command", without_dash_b)
    stream = run(FIXTURES / "peek.py", store, weeks[4:5], plain(kit))
    detail = stream.weeks[0].detail
    report = json.loads(detail[detail.rindex("RuntimeError: PEEK ") + len("RuntimeError: PEEK ") :])
    assert report["bytecode"] == [True, None]


@pytest.mark.parametrize("mode", BOTH)
def test_the_worker_has_exactly_its_environment_descriptors_and_root(store, weeks, kit, mode):
    reports = []
    stream = run(FIXTURES / "peek.py", store, weeks[4:5], worker(kit, mode), on_up=reports.append)
    detail = stream.weeks[0].detail
    report = json.loads(detail[detail.rindex("RuntimeError: PEEK ") + len("RuntimeError: PEEK ") :])

    env = report["env"]
    if mode == "plain":
        home = Path(env["HOME"])
        assert home.name.startswith("t8-worker-home-") and not home.exists()  # gone after the run
        expected = {**worker_env(home), "LC_CTYPE": "C.UTF-8"}
    else:
        expected = {**worker_env("/tmp"), "LC_CTYPE": "C.UTF-8", "PWD": "/sdk"}
    assert env == expected

    fds = report["fds"]
    pipes = {target for target in fds.values() if target.startswith("pipe:")}
    assert fds["0"] == "/dev/null"
    assert fds["1"] == fds["2"] and fds["2"].startswith("pipe:")  # stderr: a pipe, nothing else
    assert len(pipes) == 3  # stderr and the two protocol pipes
    assert set(fds.values()) - pipes <= {"/dev/null", "/dev/urandom"}

    assert report["cwd"] == (str(kit.resolve()) if mode == "plain" else "/sdk")
    assert reports == [{"landlock": LANDLOCK}]
    assert report["bytecode"] == [True, None]  # writes none; libraries may use theirs
    assert report["module"] == ["strategy", True, False]  # compiled from source, no spec
    assert report["bin_sh"] is True  # /bin is a code path in both sandboxes
    assert report["decision_index"] is False  # R-NO-DECISION-INDEX, seen from the strategy
    if isinstance(LANDLOCK, int):  # confined: it may not even list the root
        assert report["root"] == "refused: PermissionError"
    elif mode == "plain":
        assert report["root"] == sorted(os.listdir("/"))
    else:
        assert report["root"] == SANDBOX_ROOT


def test_the_interpreter_home_must_be_an_install_and_never_a_home(tmp_path, monkeypatch, kit):
    user = tmp_path / "users" / "team"
    user.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user))

    def argv_for(python_home: Path) -> list[str]:
        venv = tmp_path / f"venv-{len(list(tmp_path.glob('venv-*')))}"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text(f"home = {python_home / 'bin'}\n")
        spec = WorkerSpec(
            python=venv / "bin" / "python", sdk_parent=kit, sandbox="bwrap", venv=venv
        )
        return bwrap_argv(spec, tmp_path, venv)

    install = tmp_path / "cpython"
    (install / "lib" / "python3.13").mkdir(parents=True)
    (install / "lib" / "python3.13" / "os.py").write_text("")
    assert str(install) in argv_for(install)
    local = user / ".local"  # a user site, not an interpreter: lib/python3.13 has no os.py
    (local / "lib" / "python3.13" / "site-packages").mkdir(parents=True)
    with pytest.raises(ValueError, match="not an interpreter install"):
        argv_for(local)
    for root in (user, user.parent, Path("/")):
        with pytest.raises(ValueError, match="home directory"):
            argv_for(root)
    missing = tmp_path / "gone"  # bwrap refuses it at the start: a LauncherError
    assert str(missing) in argv_for(missing)


# --------------------------------------------------------------------------------------------------
# the command


def test_bwrap_argv_seals_everything_but_the_runtime_the_sdk_and_the_strategy(tmp_path):
    venv, home = tmp_path / "venv", tmp_path / "python"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {home / 'bin'}\nversion_info = 3.13.12\n")
    worker = WorkerSpec(
        python=venv / "bin" / "python",
        sdk_parent=tmp_path / "kit",
        sandbox="bwrap",
        cpus=(0, 2),
        venv=venv,
    )
    argv = bwrap_argv(worker, tmp_path / "strategy", venv)
    assert argv == [
        "taskset", "-c", "0,2",
        "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--ro-bind", "/bin", "/bin",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--ro-bind", str(venv), str(venv),
        "--ro-bind", str(home), str(home),
        "--ro-bind", str(tmp_path / "kit"), "/sdk",
        "--ro-bind", str(tmp_path / "strategy"), "/strategy",
        "--chdir", "/sdk",
    ]  # fmt: skip
    unpinned = bwrap_argv(dataclasses.replace(worker, cpus=None), tmp_path / "strategy", venv)
    assert unpinned == argv[3:]
    (venv / "pyvenv.cfg").write_text("version_info = 3.13.12\n")
    with pytest.raises(ValueError, match="home"):
        bwrap_argv(worker, tmp_path / "strategy", venv)


def test_the_worker_environment_is_cleared_and_single_threaded():
    assert worker_env("/tmp") == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",
        "MPLCONFIGDIR": "/tmp",
        "TZ": "UTC",
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
    }


def test_a_worker_spec_refuses_nonsense(kit):
    with pytest.raises(ValueError, match="sandbox"):
        WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="docker")
    for cpus in ((), (-1,), (0, 0), (True,)):
        with pytest.raises(ValueError, match="cpus"):
            WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="plain", cpus=cpus)
    with pytest.raises(TypeError, match="cpus"):
        WorkerSpec(python=PYTHON, sdk_parent=kit, sandbox="plain", cpus=[0])
    with pytest.raises(ValueError, match="absolute"):
        WorkerSpec(python=Path("python"), sdk_parent=kit, sandbox="plain")
    with pytest.raises(ValueError, match="venv"):
        WorkerSpec(python=Path("/usr/bin/python3"), sdk_parent=kit, sandbox="bwrap")
