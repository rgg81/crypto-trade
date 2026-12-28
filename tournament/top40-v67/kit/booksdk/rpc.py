from __future__ import annotations
import dataclasses
import hashlib
import json
import math
import numbers
import struct
from collections.abc import Iterable, Mapping, Sequence
import numpy as np
import pandas as pd
import pyarrow as pa
from .api import BAR_FIELDS, Book, BookLimits, Member, Position
from .identifiers import validate_symbol
from .validate import _malformed, _to_float

HEADER = struct.Struct(">I")
JSON_FRAME = b"J"
ARROW_FRAME = b"A"
FRAME_KINDS = (JSON_FRAME, ARROW_FRAME)
MAX_FRAME_BYTES = 1 << 30
MAX_WORKER_FRAME_BYTES = 1 << 24
MAX_MALFORMED = 100
REQUEST_KINDS: Mapping[str, tuple[str, ...]] = {
    "bars": ("field", "hours", "symbols"),
    "funding": ("days", "symbols"),
    "benchmark": ("role", "field", "hours"),
    "membership": ("weeks",),
    "notices": (),
}
BENCHMARK_ROLES = ("BTC", "ETH")
_COUNT_LIMIT = 2**63 - 1
_NAT = np.iinfo(np.int64).min
_META = bytes((116, 57))  # the engine expects this label
_UTC_US = "datetime64[us, UTC]"
_TIME = pa.timestamp("us", tz="UTC")
_SHOW_CHARS = 200


class ProtocolError(RuntimeError):
    pass


class DataRequestError(RuntimeError):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(kind, message)
        self.kind = kind
        self.message = message

    def __str__(self) -> str:
        return f"{self.kind}: {self.message}"


def frame(kind: bytes, body: bytes) -> bytes:
    if kind not in FRAME_KINDS:
        raise ValueError(f"unknown frame kind {kind!r}")
    length = 1 + len(body)
    if length > MAX_FRAME_BYTES:
        raise ProtocolError(f"a {length}-byte frame is over the {MAX_FRAME_BYTES}-byte cap")
    return HEADER.pack(length) + kind + bytes(body)


def dump_json(message: Mapping) -> bytes:
    return json.dumps(message, allow_nan=False, separators=(",", ":"), ensure_ascii=True).encode()


def json_frame(message: Mapping) -> bytes:
    return frame(JSON_FRAME, dump_json(message))


def load_json(body: bytes) -> dict:
    try:
        value = json.loads(
            body.decode("utf-8"), parse_constant=_refuse_constant, object_pairs_hook=_unique_keys
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ProtocolError(f"a J frame is not strict JSON: {error}") from None
    if not isinstance(value, dict):
        raise ProtocolError(f"a J frame holds a {type(value).__name__}, not an object")
    return value


def _refuse_constant(name: str) -> object:
    raise ValueError(f"{name} is not strict JSON")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("an object repeats a key")
    return result


class FrameReader:
    def __init__(self, limit: int = MAX_FRAME_BYTES) -> None:
        self._buffer = bytearray()
        self._limit = limit

    def feed(self, data: bytes) -> None:
        self._buffer += data

    @property
    def pending(self) -> int:
        return len(self._buffer)

    def pop(self) -> tuple[bytes, bytes] | None:
        if len(self._buffer) < HEADER.size:
            return None
        (length,) = HEADER.unpack_from(self._buffer)
        _check_length(length, self._limit)
        end = HEADER.size + length
        if len(self._buffer) < end:
            return None
        kind = bytes(self._buffer[HEADER.size : HEADER.size + 1])
        body = bytes(self._buffer[HEADER.size + 1 : end])
        del self._buffer[:end]
        _check_kind(kind)
        return (kind, body)


def read_frame(stream: object, *, limit: int = MAX_FRAME_BYTES) -> tuple[bytes, bytes]:
    header = _read_exact(stream, HEADER.size)
    if not header:
        raise EOFError("the protocol stream ended")
    if len(header) < HEADER.size:
        raise ProtocolError("the protocol stream ended inside a frame header")
    (length,) = HEADER.unpack(header)
    _check_length(length, limit)
    payload = _read_exact(stream, length)
    if len(payload) < length:
        raise ProtocolError(f"the protocol stream ended {length - len(payload)} bytes into a frame")
    kind, body = (payload[:1], payload[1:])
    _check_kind(kind)
    return (kind, body)


def _read_exact(stream: object, count: int) -> bytes:
    parts, have = ([], 0)
    while have < count:
        chunk = stream.read(count - have)
        if not chunk:
            break
        parts.append(chunk)
        have += len(chunk)
    return b"".join(parts)


def _check_length(length: int, limit: int) -> None:
    if length < 1:
        raise ProtocolError("an empty frame: every frame has a kind byte")
    if length > limit:
        raise ProtocolError(f"a {length}-byte frame is over the {limit}-byte cap")


def _check_kind(kind: bytes) -> None:
    if kind not in FRAME_KINDS:
        raise ProtocolError(f"unknown frame kind {kind!r}; kinds are J and A")


def utc_us(value: object) -> pd.Timestamp:
    stamp = pd.Timestamp(value) if isinstance(value, str) else value
    if not isinstance(stamp, pd.Timestamp) or stamp is pd.NaT:
        raise TypeError(f"expected a pandas Timestamp, got {type(value).__name__}: {value!r}")
    if stamp.tzinfo is None:
        raise ValueError(f"{stamp} is naive; decision times are UTC")
    return stamp.tz_convert("UTC").as_unit("us", round_ok=False)


WEEK_RNG_TAG = "week-rng/1"


def rng_vector(universe: Sequence[Member]) -> list[list[object]]:
    members = tuple(universe)
    if not all((isinstance(member, Member) for member in members)):
        raise TypeError("universe must be a sequence of Member")
    return sorted(([int(m.rank), float(m.median_quote_volume).hex()] for m in members))


def week_rng(seed: int, universe: Sequence[Member]) -> np.random.Generator:
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError(f"seed must be a non-negative integer, got {seed!r}")
    payload = json.dumps([WEEK_RNG_TAG, seed, rng_vector(universe)], separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("ascii")).digest()
    return np.random.default_rng(np.random.SeedSequence(int.from_bytes(digest, "big")))


def unhex(value: object) -> float:
    if not isinstance(value, str):
        raise ProtocolError(f"a float travels as a float.hex() string, got {_show(value)}")
    try:
        return float.fromhex(value)
    except ValueError:
        raise ProtocolError(f"{_show(value)} is not a float.hex() string") from None


def book_rows(book: Book) -> list[list[str]]:
    return [
        [validate_symbol(p.symbol), _to_float(p.weight).hex(), _to_float(p.stop).hex()]
        for p in book.positions
    ]


def book_from_rows(rows: object) -> Book:
    if not isinstance(rows, list):
        raise ProtocolError(f"book positions travel as a list, got {_show(rows)}")
    positions = []
    for row in rows:
        if not (isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)):
            raise ProtocolError(
                f"a position travels as [symbol, weight_hex, stop_hex], got {_show(row)}"
            )
        try:
            symbol = validate_symbol(row[0])
        except ValueError as error:
            raise ProtocolError(f"invalid book symbol: {error}") from error
        positions.append(Position(symbol, unhex(row[1]), unhex(row[2])))
    return Book(tuple(positions))


def encode_result(result: object) -> dict:
    problems = _malformed(result)
    if problems:
        shown = [str(problem) for problem in problems[:MAX_MALFORMED]]
        if len(problems) > MAX_MALFORMED:
            shown.append(f"... and {len(problems) - MAX_MALFORMED} more")
        return {"op": "book", "positions": None, "malformed": shown}
    assert isinstance(result, Book)
    return {"op": "book", "positions": book_rows(result)}


def encode_members(universe: Sequence[Member]) -> list[list[object]]:
    return [
        [validate_symbol(m.symbol), int(m.rank), float(m.median_quote_volume).hex()]
        for m in universe
    ]


def decode_members(rows: object) -> tuple[Member, ...]:
    if not isinstance(rows, list):
        raise ProtocolError(f"the universe travels as a list, got {_show(rows)}")
    members = []
    for row in rows:
        if not (
            isinstance(row, list)
            and len(row) == 3
            and isinstance(row[0], str)
            and isinstance(row[1], int)
            and (not isinstance(row[1], bool))
        ):
            raise ProtocolError(f"a member travels as [symbol, rank, volume_hex], got {_show(row)}")
        try:
            symbol = validate_symbol(row[0])
        except ValueError as error:
            raise ProtocolError(f"invalid member symbol: {error}") from error
        members.append(Member(symbol, row[1], unhex(row[2])))
    return tuple(members)


def encode_limits(limits: BookLimits) -> dict[str, object]:
    result = {}
    for field in dataclasses.fields(BookLimits):
        item = getattr(limits, field.name)
        if isinstance(field.default, int):
            if type(item) is not int:
                raise ProtocolError(f"limits.{field.name} must be an int, got {item!r}")
            result[field.name] = item
        else:
            if isinstance(item, bool) or not isinstance(item, numbers.Real):
                raise ProtocolError(f"limits.{field.name} must be numeric, got {item!r}")
            try:
                encoded = float(item)
            except (OverflowError, ValueError):
                raise ProtocolError(f"limits.{field.name} is not an exact finite float") from None
            if not math.isfinite(encoded) or encoded != item:
                raise ProtocolError(f"limits.{field.name} is not an exact finite float")
            result[field.name] = encoded
    return result


def decode_limits(value: object) -> BookLimits:
    fields = {field.name: field for field in dataclasses.fields(BookLimits)}
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ProtocolError(f"limits must name exactly {sorted(fields)}, got {_show(value)}")
    for name, field in fields.items():
        wanted = int if isinstance(field.default, int) else float
        item = value[name]
        if isinstance(item, bool) or type(item) is not wanted:
            raise ProtocolError(f"limits.{name} must be a {wanted.__name__}, got {item!r}")
    return BookLimits(**value)


def request_args(kind: object, args: object) -> dict[str, object]:
    if not isinstance(kind, str) or kind not in REQUEST_KINDS:
        known = ", ".join(REQUEST_KINDS)
        raise DataRequestError("ValueError", f"unknown data request {_show(kind)}; kinds: {known}")
    if not isinstance(args, Mapping):
        raise DataRequestError("TypeError", f"{kind} arguments must be a mapping")
    names = REQUEST_KINDS[kind]
    if set(args) != set(names) or len(args) != len(names):
        raise DataRequestError(
            "TypeError", f"{kind} takes {list(names)}, got {sorted(map(str, args))}"
        )
    return {name: _ARGUMENTS[name](kind, name, args[name]) for name in names}


def _field(kind: str, name: str, value: object) -> str:
    if not isinstance(value, str) or value not in BAR_FIELDS:
        raise DataRequestError(
            "ValueError", f"unknown bar field {_show(value)}; fields: {', '.join(BAR_FIELDS)}"
        )
    return str(value)


def _count(kind: str, name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | np.integer):
        raise DataRequestError("TypeError", f"{name} must be an integer, got {_show(value)}")
    number = int(value)
    if not 0 < number <= _COUNT_LIMIT:
        raise DataRequestError(
            "ValueError", f"{name} must be positive and below 2**63, got {_show(value)}"
        )
    return number


def _symbols(kind: str, name: str, value: object) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise DataRequestError(
            "TypeError", f"symbols must be a sequence of symbol names, got {_show(value)}"
        )
    names = []
    for item in value:
        if not isinstance(item, str):
            raise DataRequestError("TypeError", f"symbols must be names (str), got {_show(item)}")
        try:
            names.append(validate_symbol(item))
        except ValueError as error:
            raise DataRequestError("ValueError", f"invalid symbol: {error}") from error
    if len(set(names)) != len(names):
        raise DataRequestError("ValueError", "symbols names a symbol twice")
    return names


def _role(kind: str, name: str, value: object) -> str:
    if not isinstance(value, str) or value not in BENCHMARK_ROLES:
        roles = ", ".join(BENCHMARK_ROLES)
        raise DataRequestError(
            "ValueError", f"unknown benchmark role {_show(value)}; roles: {roles}"
        )
    return str(value)


_ARGUMENTS = {
    "field": _field,
    "hours": _count,
    "days": _count,
    "weeks": _count,
    "symbols": _symbols,
    "role": _role,
}


def _show(value: object) -> str:
    try:
        text = repr(value)
    except Exception:
        text = f"<{type(value).__name__}>"
    return text if len(text) <= _SHOW_CHARS else text[: _SHOW_CHARS - 3] + "..."


def encode_answer(answer: pd.DataFrame | pd.Series) -> bytes:
    if isinstance(answer, pd.Series):
        shape, names, columns, labels = ("series", [answer.name], [answer], None)
    elif isinstance(answer, pd.DataFrame):
        shape = "frame"
        names = list(answer.columns)
        columns = [answer.iloc[:, j] for j in range(answer.shape[1])]
        labels = {"name": answer.columns.name, "dtype": str(answer.columns.dtype)}
        if labels["dtype"] not in ("str", "object"):
            raise TypeError(f"column labels of dtype {labels['dtype']} are not supported")
    else:
        raise TypeError(f"an answer is a DataFrame or a Series, got {type(answer).__name__}")
    arrays: list[pa.Array] = []
    fields: list[str] = []
    index = answer.index
    if isinstance(index, pd.RangeIndex):
        index_meta = {
            "kind": "range",
            "start": index.start,
            "stop": index.stop,
            "step": index.step,
            "name": index.name,
        }
    elif isinstance(index, pd.DatetimeIndex) and str(index.dtype) == _UTC_US:
        index_meta = {"kind": "time", "name": index.name}
        arrays.append(_time_array(index.asi8))
        fields.append("index")
    else:
        raise TypeError(f"an answer index of type {type(index).__name__} is not supported")
    tags = []
    for j, column in enumerate(columns):
        tag, array = _encode_values(column)
        tags.append(tag)
        arrays.append(array)
        fields.append(f"c{j}")
    meta = {"shape": shape, "index": index_meta, "names": names, "tags": tags, "labels": labels}
    table = pa.Table.from_arrays(arrays, names=fields) if arrays else pa.table({})
    table = table.replace_schema_metadata({_META: dump_json(meta)})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def decode_answer(data: bytes) -> pd.DataFrame | pd.Series:
    try:
        table = pa.ipc.open_stream(data).read_all()
    except (pa.ArrowException, OSError, ValueError) as error:
        raise ProtocolError(f"an A frame is not an Arrow IPC stream: {error}") from None
    meta_bytes = (table.schema.metadata or {}).get(_META)
    if meta_bytes is None:
        raise ProtocolError("an answer table carries no metadata")
    meta = load_json(meta_bytes)
    try:
        return _decode(table, meta)
    except (KeyError, TypeError, ValueError, IndexError, pa.ArrowException) as error:
        raise ProtocolError(f"an answer table does not match its metadata: {error}") from None


def _decode(table: pa.Table, meta: dict) -> pd.DataFrame | pd.Series:
    index_meta, names, tags = (meta["index"], meta["names"], meta["tags"])
    if index_meta["kind"] == "range":
        index: pd.Index = pd.RangeIndex(
            index_meta["start"], index_meta["stop"], index_meta["step"], name=index_meta["name"]
        )
    elif index_meta["kind"] == "time":
        index = _times(_time_values(table.column("index")), index_meta["name"])
    else:
        raise ValueError(f"unknown index kind {index_meta['kind']!r}")
    if len(names) != len(tags):
        raise ValueError("names and tags disagree")
    values = [_decode_values(tag, table.column(f"c{j}")) for j, tag in enumerate(tags)]
    if any((len(column) != len(index) for column in values)):
        raise ValueError("a column and the index differ in length")
    if meta["shape"] == "series":
        if len(values) != 1:
            raise ValueError("a series has exactly one column")
        return pd.Series(values[0], index=index, name=names[0])
    labels = pd.Index(names, dtype=meta["labels"]["dtype"], name=meta["labels"]["name"])
    if all((tag == "float64" for tag in tags)):
        block = np.empty((len(index), len(values)), dtype=np.float64)
        for j, column in enumerate(values):
            block[:, j] = column
        return pd.DataFrame(block, index=index, columns=labels)
    frame = pd.DataFrame(dict(zip(names, values, strict=True)), index=index)
    frame.columns = labels
    return frame


def _encode_values(column: pd.Series) -> tuple[str, pa.Array]:
    dtype = column.dtype
    if dtype == np.float64:
        return ("float64", pa.array(column.to_numpy(dtype=np.float64), type=pa.float64()))
    if dtype == np.int64:
        return ("int64", pa.array(column.to_numpy(dtype=np.int64), type=pa.int64()))
    if dtype == np.bool_:
        return ("bool", pa.array(column.to_numpy(dtype=np.bool_), type=pa.bool_()))
    if isinstance(dtype, pd.DatetimeTZDtype) and str(dtype) == _UTC_US:
        return ("time", _time_array(pd.DatetimeIndex(column).asi8))
    if str(dtype) == "str":
        texts = [item if isinstance(item, str) else None for item in column.tolist()]
        return ("str", pa.array(texts, type=pa.string()))
    raise TypeError(f"a column of dtype {dtype} is not supported")


def _decode_values(tag: str, column: pa.ChunkedArray) -> object:
    if tag in ("float64", "int64", "bool"):
        if column.null_count:
            raise ValueError(f"a {tag} column holds nulls")
        return np.array(column.to_numpy(), dtype=tag)
    if tag == "time":
        return _times(_time_values(column), None)
    if tag == "str":
        return pd.array(column.to_pylist(), dtype="str")
    raise ValueError(f"unknown column tag {tag!r}")


def _time_array(stamps: np.ndarray) -> pa.Array:
    stamps = np.asarray(stamps, dtype=np.int64)
    return pa.array(stamps, type=pa.int64(), mask=stamps == _NAT).cast(_TIME)


def _time_values(column: pa.ChunkedArray) -> np.ndarray:
    if column.type != _TIME:
        raise ValueError(f"a time column has type {column.type}")
    return np.array(column.cast(pa.int64()).fill_null(_NAT).to_numpy(), dtype=np.int64)


def _times(stamps: np.ndarray, name: object) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(stamps.view("datetime64[us]"), name=name).tz_localize("UTC")


__all__ = [
    "ARROW_FRAME",
    "BENCHMARK_ROLES",
    "FRAME_KINDS",
    "HEADER",
    "JSON_FRAME",
    "MAX_FRAME_BYTES",
    "MAX_MALFORMED",
    "MAX_WORKER_FRAME_BYTES",
    "REQUEST_KINDS",
    "DataRequestError",
    "FrameReader",
    "ProtocolError",
    "book_from_rows",
    "book_rows",
    "decode_answer",
    "decode_limits",
    "decode_members",
    "dump_json",
    "encode_answer",
    "encode_limits",
    "encode_members",
    "encode_result",
    "frame",
    "json_frame",
    "load_json",
    "read_frame",
    "request_args",
    "unhex",
    "utc_us",
    "rng_vector",
    "week_rng",
]
