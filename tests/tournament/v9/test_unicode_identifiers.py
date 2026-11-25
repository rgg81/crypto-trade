"""Organizer-only identifiers and transport tests; real post-cut names never ship in the kit."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import httpx
import pandas as pd
import pytest
from tests.tournament.v9.test_archives import fixture, write_zip, zip_bytes

from crypto_trade.tournament.v9 import datasets
from crypto_trade.tournament.v9.acquire.archives import (
    ArchiveKey,
    ArchiveStore,
    archive_url,
    read_funding_zip,
    read_metrics_zip,
)
from crypto_trade.tournament.v9.export import export_kit, verify_kit
from crypto_trade.tournament.v9.sdk import Book, Member, Position, rpc
from crypto_trade.tournament.v9.sdk.identifiers import (
    MAX_SYMBOL_BYTES,
    MAX_TOKEN_BYTES,
    split_life_symbol,
    validate_contract_symbol,
    validate_symbol,
    validate_token,
)

# These names are organizer test inputs, never SDK documentation or participant examples.
ACTUAL_UNICODE = ("哈基米USDT", "币安人生USDT", "我踏马来了USDT", "牛来USDT", "龙虾USDT")


@pytest.mark.parametrize("symbol", ACTUAL_UNICODE)
def test_actual_unicode_public_archive_is_copied_verified_and_replayed_exactly(tmp_path, symbol):
    key = ArchiveKey("funding_monthly", symbol, "2020-01")
    assert ArchiveKey.parse(str(key)) == key
    assert quote(symbol, safe="") in archive_url(key)
    source = write_zip(
        tmp_path / "public" / symbol / key.filename,
        fixture("BTCUSDT-fundingRate-2020-01.csv"),
    )
    store = ArchiveStore(tmp_path / "own-v9")
    first = store.adopt([source], kind="funding_monthly")
    assert first.adopted == 1 and first.rejected == 0
    frame = read_funding_zip(store.path(key), symbol)
    assert frame.symbol.unique().tolist() == [symbol]
    assert datasets.validate_frame("funding", frame) is frame
    payload_inode = store.path(key).stat().st_ino
    index = store.index_path(key.kind).read_bytes()
    assert json.loads(index)["key"] == str(key)
    second = store.adopt([source], kind="funding_monthly")
    assert second.already == 1 and second.adopted == 0
    assert store.path(key).stat().st_ino == payload_inode
    assert store.index_path(key.kind).read_bytes() == index


def test_unicode_http_fetch_percent_encodes_exact_name_and_csv_identity(tmp_path):
    keys = [ArchiveKey("metrics_daily", symbol, "2021-01-01") for symbol in ACTUAL_UNICODE]
    objects = {}
    for key in keys:
        text = fixture("BTCUSDT-metrics-2021-01-01.csv").replace("BTCUSDT", key.symbol)
        data = zip_bytes(key.filename.removesuffix(".zip") + ".csv", text)
        objects[key.object_key] = data
        objects[key.object_key + ".CHECKSUM"] = (
            hashlib.sha256(data).hexdigest() + "  " + key.filename + "\n"
        ).encode()
    requested = []

    def respond(request):
        requested.append(request.url.raw_path)
        return httpx.Response(200, content=objects[request.url.path.removeprefix("/")])

    store = ArchiveStore(tmp_path / "own-v9")
    result = store.fetch(
        keys,
        concurrency=2,
        retries=0,
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(respond)),
    )
    assert result.ok == len(keys) and result.failed == 0
    assert all(b"%" in path for path in requested)
    for key in keys:
        frame = read_metrics_zip(store.path(key), key.symbol)
        assert frame.symbol.unique().tolist() == [key.symbol]


def test_metrics_does_not_strip_or_normalize_a_different_source_identity(tmp_path):
    symbol = ACTUAL_UNICODE[0]
    for number, foreign in enumerate((" " + symbol, symbol + " ", "e\u0301USDT")):
        text = fixture("BTCUSDT-metrics-2021-01-01.csv").replace("BTCUSDT", foreign)
        source = write_zip(tmp_path / str(number) / "source.zip", text)
        with pytest.raises(ValueError, match="not " + symbol):
            read_metrics_zip(source, symbol)


@pytest.mark.parametrize("all_blank", [True, False])
def test_metrics_present_symbol_column_cannot_hide_missing_identities(tmp_path, all_blank):
    text = fixture("BTCUSDT-metrics-2021-01-01.csv")
    text = text.replace("BTCUSDT", "", -1 if all_blank else 1)
    path = write_zip(tmp_path / "source.zip", text)
    with pytest.raises(ValueError, match="missing symbol identity"):
        read_metrics_zip(path, "BTCUSDT")


def test_metrics_present_symbol_column_cannot_drop_null_identity(tmp_path, monkeypatch):
    from crypto_trade.tournament.v9.acquire import archives

    path = write_zip(tmp_path / "source.zip", fixture("BTCUSDT-metrics-2021-01-01.csv"))
    frame = archives._zip_csv(path)
    frame.loc[0, "symbol"] = None
    monkeypatch.setattr(archives, "_zip_csv", lambda _: frame)
    with pytest.raises(ValueError, match="missing symbol identity"):
        read_metrics_zip(path, "BTCUSDT")


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "../AAAUSDT",
        "AAA/USDT",
        "AAA\\USDT",
        ".AAAUSDT",
        "AAA-USDT",
        "AAA_USDT",
        "AAA USDT",
        "AAA\nUSDT",
        "AAA\0USDT",
        "AAA\u202eUSDT",
        "AAA\u200dUSDT",
        "AAA\ufeffUSDT",
        "AAA／USDT",
        "AAA∕USDT",
        "AAA＼USDT",
        "e\u0301USDT",
        "AAA@20260101",
        "AAA@../USDT",
        "AAA:USDT",
        "AAA%2FUSDT",
    ],
)
def test_raw_token_refuses_traversal_format_punctuation_and_non_nfc(bad):
    with pytest.raises(ValueError):
        validate_token(bad)
    with pytest.raises(ValueError):
        ArchiveKey("funding_monthly", bad, "2020-01")


def test_byte_bounds_calendar_aliases_and_exact_usdt_suffix():
    maximum = "币" * 40 + "ABCDUSDT"
    assert len(maximum.encode()) == MAX_TOKEN_BYTES
    assert validate_contract_symbol(maximum) == maximum
    assert len(validate_symbol(maximum + "@20260228").encode()) == MAX_SYMBOL_BYTES
    for bad in ("币" * 40 + "XABCDUSDT", "A" * (MAX_TOKEN_BYTES + 1)):
        with pytest.raises(ValueError, match="bytes"):
            validate_token(bad)
    for bad in ("USDT", "AAAUsdt", "AAAＵＳＤＴ", "AAAUSDC", "AAAUSDT@20260230"):
        with pytest.raises(ValueError):
            validate_contract_symbol(bad, allow_life=True)
    symbol = ACTUAL_UNICODE[0] + "@20260101"
    assert split_life_symbol(symbol) == (ACTUAL_UNICODE[0], "20260101")
    assert validate_contract_symbol(symbol, allow_life=True) == symbol
    with pytest.raises(ValueError, match="life suffix"):
        validate_contract_symbol(symbol)
    for bad in ("AAAUSDT@２０２６０１０１", "AAAUSDT@20260101@20260102"):
        with pytest.raises(ValueError):
            validate_symbol(bad)


def test_case_and_compatibility_variants_keep_distinct_cache_keys_without_folding(tmp_path):
    names = ("ALPHAUSDT", "AlphaUSDT", "ＡLPHAUSDT", "éUSDT")
    store = ArchiveStore(tmp_path / "own-v9")
    sources = []
    for symbol in names:
        assert validate_contract_symbol(symbol) == symbol
        key = ArchiveKey("funding_monthly", symbol, "2020-01")
        sources.append(
            write_zip(
                tmp_path / "public" / symbol / key.filename,
                fixture("BTCUSDT-fundingRate-2020-01.csv"),
            )
        )
    assert store.adopt(sources, kind="funding_monthly").adopted == len(names)
    keys = [ArchiveKey("funding_monthly", name, "2020-01") for name in names]
    assert len({str(key) for key in keys}) == len(names)
    assert len({store.path(key).stat().st_ino for key in keys}) == len(names)
    records = [
        json.loads(row) for row in store.index_path("funding_monthly").read_bytes().splitlines()
    ]
    assert {ArchiveKey.parse(row["key"]).symbol for row in records} == set(names)
    with pytest.raises(ValueError, match="NFC"):
        ArchiveKey("funding_monthly", "e\u0301USDT", "2020-01")


def test_sdk_frames_and_arrow_keep_exact_unicode_names_and_life_aliases():
    names = [*ACTUAL_UNICODE, ACTUAL_UNICODE[0] + "@20260101"]
    book = Book(tuple(Position(name, 0.1, 0.2) for name in names))
    encoded = rpc.load_json(rpc.dump_json(dict(positions=rpc.book_rows(book))))
    assert rpc.book_from_rows(encoded["positions"]) == book
    members = tuple(Member(name, index + 1, float(index)) for index, name in enumerate(names))
    assert rpc.decode_members(rpc.encode_members(members)) == members
    assert rpc.request_args("bars", dict(field="close", hours=1, symbols=names))["symbols"] == names
    answer = pd.DataFrame({name: [1.0] for name in names})
    assert rpc.decode_answer(rpc.encode_answer(answer)).equals(answer)
    for bad in ("../USDT", "e\u0301USDT", "AAA\u200dUSDT"):
        with pytest.raises(rpc.ProtocolError):
            rpc.book_from_rows([[bad, (0.1).hex(), (0.2).hex()]])
        with pytest.raises(rpc.DataRequestError):
            rpc.request_args("bars", dict(field="close", hours=1, symbols=[bad]))


def test_schema_rejects_noncanonical_symbol_before_generation(tmp_path):
    path = write_zip(tmp_path / "data.zip", fixture("BTCUSDT-fundingRate-2020-01.csv"))
    frame = read_funding_zip(path, "BTCUSDT")
    frame["symbol"] = pd.array(["e\u0301USDT"] * len(frame), dtype=datasets.STRING)
    with pytest.raises(datasets.DatasetError, match="NFC"):
        datasets.validate_frame("funding", frame)


def test_exported_identifiers_run_without_checkout_or_future_examples(tmp_path):
    kit = tmp_path / "kit"
    identity = export_kit(kit, python=Path(sys.executable))
    assert verify_kit(kit) == identity
    manifest = json.loads((kit / "manifest.json").read_bytes())
    assert "t9sdk/identifiers.py" in manifest["files"]
    exported = "\n".join(path.read_text() for path in kit.rglob("*.py"))
    assert all(name not in exported for name in ACTUAL_UNICODE)
    program = """import json,sys
sys.path.insert(0,sys.argv[1])
from t9sdk import Book,Position,rpc
from t9sdk.identifiers import validate_contract_symbol
names=json.loads(sys.argv[2])
book=Book(tuple(Position(validate_contract_symbol(n),.1,.2) for n in names))
assert rpc.book_from_rows(rpc.book_rows(book))==book
assert all('crypto_trade' not in k for k in sys.modules)
print(json.dumps(list(book.symbols())))
"""
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(kit), json.dumps(ACTUAL_UNICODE)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(done.stdout) == list(ACTUAL_UNICODE)
