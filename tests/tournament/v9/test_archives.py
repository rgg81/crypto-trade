"""Task 3: data.binance.vision archive acquisition, zip readers and the candidate symbol set.

Network access never happens here: every HTTP exchange goes through ``httpx.MockTransport``. The
CSV fixtures under ``tests/fixtures/top40v9/archives`` are verbatim excerpts of real Binance
archives (row order shuffled only where a test says so); each test zips them on the fly.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import threading
import zipfile
from collections.abc import Sequence
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import datasets
from crypto_trade.tournament.v9.acquire import archives as archives_module
from crypto_trade.tournament.v9.acquire.archives import (
    ARCHIVE_BASE,
    KINDS,
    USER_AGENT,
    ArchiveKey,
    ArchiveStore,
    FetchReport,
    StoreBusyError,
    archive_url,
    checksum_url,
    enumerate_keys,
    epoch_to_utc,
    list_archive_symbols,
    read_funding_zip,
    read_kline_zip,
    read_metrics_zip,
)
from crypto_trade.tournament.v9.acquire.candidates import (
    CandidateSet,
    candidate_symbols,
    exclusion_reasons,
)

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "tests" / "fixtures" / "top40v9" / "archives"
LISTING = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def zip_bytes(member: str, text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo(member, date_time=(2020, 1, 1, 0, 0, 0)), text)
    return buffer.getvalue()


def write_zip(path: Path, text: str, *, sidecar: str | None = "match") -> Path:
    """Write ``path`` (a zip holding one CSV) and, unless ``sidecar`` is None, its .CHECKSUM."""

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = zip_bytes(path.name.removesuffix(".zip") + ".csv", text)
    path.write_bytes(payload)
    if sidecar is not None:
        digest = hashlib.sha256(payload).hexdigest() if sidecar == "match" else sidecar
        path.with_name(path.name + ".CHECKSUM").write_text(f"{digest}  {path.name}\n")
    return path


def sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sidecar_for(key: ArchiveKey, payload: bytes, digest: str | None = None) -> bytes:
    return f"{digest or sha256(payload)}  {key.filename}\n".encode()


def utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC")


class FakeArchive:
    """data.binance.vision in memory: URL -> body (bytes) or a list of responses served in turn."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes | list[httpx.Response]] = {}
        self.requests: list[httpx.Request] = []
        self._lock = threading.Lock()

    def put(self, key: ArchiveKey, payload: bytes, *, digest: str | None = None) -> None:
        self.objects[archive_url(key)] = payload
        self.objects[checksum_url(key)] = sidecar_for(key, payload, digest)

    def handler(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
            value = self.objects.get(str(request.url))
            if value is None:
                return httpx.Response(404)
            if isinstance(value, list):
                return value.pop(0) if len(value) > 1 else value[0]
            if request.method == "HEAD":  # as S3: the status and headers, no body
                return httpx.Response(200, headers={"Content-Length": str(len(value))})
            return httpx.Response(200, content=value)

    def factory(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def count(self, url: str) -> int:
        return sum(1 for request in self.requests if str(request.url) == url)

    def calls(self) -> list[tuple[str, str]]:
        return [(request.method, str(request.url)) for request in self.requests]


KLINE_KEY = ArchiveKey("klines_1h_monthly", "BTCUSDT", "2020-01")
KLINE_ZIP = zip_bytes("BTCUSDT-1h-2020-01.csv", fixture("BTCUSDT-1h-2020-01.headerless.csv"))


def index_lines(store: ArchiveStore, kind: str) -> list[dict]:
    return [json.loads(line) for line in store.index_path(kind).read_text().splitlines()]


# --- keys and URLs ---------------------------------------------------------------------------

GOLDEN = {
    ArchiveKey("klines_1h_monthly", "BTCUSDT", "2020-01"): (
        "/data/futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2020-01.zip"
    ),
    ArchiveKey("klines_1h_daily", "ICPUSDT", "2022-09-13"): (
        "/data/futures/um/daily/klines/ICPUSDT/1h/ICPUSDT-1h-2022-09-13.zip"
    ),
    ArchiveKey("klines_1m_daily", "LUNAUSDT", "2022-05-12"): (
        "/data/futures/um/daily/klines/LUNAUSDT/1m/LUNAUSDT-1m-2022-05-12.zip"
    ),
    ArchiveKey("funding_monthly", "ETHUSDT", "2024-03"): (
        "/data/futures/um/monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2024-03.zip"
    ),
    ArchiveKey("metrics_daily", "BTCUSDT", "2021-01-01"): (
        "/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2021-01-01.zip"
    ),
    ArchiveKey("mark_1h_monthly", "SOLUSDT", "2025-06"): (
        "/data/futures/um/monthly/markPriceKlines/SOLUSDT/1h/SOLUSDT-1h-2025-06.zip"
    ),
}


def test_archive_urls_are_golden_for_every_kind() -> None:
    assert ARCHIVE_BASE == "https://data.binance.vision"
    assert KINDS == (
        "klines_1h_monthly",
        "klines_1h_daily",
        "klines_1m_daily",
        "funding_monthly",
        "metrics_daily",
        "mark_1h_monthly",
    )
    assert {key.kind for key in GOLDEN} == set(KINDS)
    for key, path in GOLDEN.items():
        assert archive_url(key) == "https://data.binance.vision" + path
        assert checksum_url(key) == "https://data.binance.vision" + path + ".CHECKSUM"
        assert ArchiveKey.parse(str(key)) == key


@pytest.mark.parametrize(
    ("kind", "symbol", "period"),
    [
        ("klines_8h_monthly", "BTCUSDT", "2020-01"),  # not a V8 kind
        ("klines_1h_monthly", "BTCUSDT", "2020-01-01"),  # a day for a monthly kind
        ("metrics_daily", "BTCUSDT", "2020-01"),  # a month for a daily kind
        ("metrics_daily", "BTCUSDT", "2021-02-30"),  # not a calendar day
        ("klines_1h_monthly", "BTCUSDT", "2020-13"),  # not a calendar month
        ("klines_1h_monthly", "../BTCUSDT", "2020-01"),  # would escape the store
        ("klines_1h_monthly", "btc/usdt", "2020-01"),
        ("klines_1h_monthly", "", "2020-01"),
    ],
)
def test_archive_key_rejects_malformed_parts(kind: str, symbol: str, period: str) -> None:
    with pytest.raises(ValueError):
        ArchiveKey(kind, symbol, period)


def test_store_paths_follow_kind_symbol_file(tmp_path: Path) -> None:
    store = ArchiveStore(tmp_path / "raw")
    key = ArchiveKey("metrics_daily", "BTCUSDT", "2021-01-01")
    assert store.path(key) == tmp_path / "raw/metrics_daily/BTCUSDT/BTCUSDT-metrics-2021-01-01.zip"
    assert store.checksum_path(key).name == "BTCUSDT-metrics-2021-01-01.zip.CHECKSUM"
    assert store.status(key) == "missing"


# --- fetch: checksum, retries, absence, resume -------------------------------------------------


def test_fetch_verifies_checksum_writes_files_and_indexes(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.put(KLINE_KEY, KLINE_ZIP)
    store = ArchiveStore(tmp_path, backoff_seconds=0)

    report = store.fetch([KLINE_KEY], client_factory=fake.factory)

    assert report == FetchReport(requested=1, ok=1, absent=0, failed=0, skipped=0)
    assert store.status(KLINE_KEY) == "ok"
    assert store.path(KLINE_KEY).read_bytes() == KLINE_ZIP
    assert store.checksum_path(KLINE_KEY).read_bytes() == sidecar_for(KLINE_KEY, KLINE_ZIP)
    [record] = index_lines(store, "klines_1h_monthly")
    assert record["key"] == "klines_1h_monthly/BTCUSDT/2020-01"
    assert record["status"] == "ok"
    assert record["sha256"] == sha256(KLINE_ZIP)
    assert record["bytes"] == len(KLINE_ZIP)
    assert record["fetched_at"].endswith("Z")
    assert pd.Timestamp(record["fetched_at"]).tzinfo is not None
    assert {str(request.url) for request in fake.requests} == {
        checksum_url(KLINE_KEY),
        archive_url(KLINE_KEY),
    }
    assert all(request.headers["User-Agent"] == USER_AGENT for request in fake.requests)


def test_checksum_mismatch_is_retried_then_failed_and_retried_on_rerun(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.put(KLINE_KEY, KLINE_ZIP, digest="0" * 64)
    store = ArchiveStore(tmp_path, backoff_seconds=0)

    report = store.fetch([KLINE_KEY], retries=2, client_factory=fake.factory)

    assert report == FetchReport(requested=1, ok=0, absent=0, failed=1, skipped=0)
    assert fake.count(archive_url(KLINE_KEY)) == 3  # the first attempt and two retries
    assert store.status(KLINE_KEY) == "failed"
    assert not store.path(KLINE_KEY).exists()
    [record] = index_lines(store, "klines_1h_monthly")
    assert "mismatch" in record["error"]

    # "failed" is not final: a rerun tries again and succeeds once Binance is consistent.
    fake.put(KLINE_KEY, KLINE_ZIP)
    rerun = ArchiveStore(tmp_path, backoff_seconds=0).fetch(
        [KLINE_KEY], client_factory=fake.factory
    )
    assert rerun == FetchReport(requested=1, ok=1, absent=0, failed=0, skipped=0)
    assert ArchiveStore(tmp_path).status(KLINE_KEY) == "ok"


def test_checksum_mismatch_recovers_within_the_retries(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.put(KLINE_KEY, KLINE_ZIP)
    good = sidecar_for(KLINE_KEY, KLINE_ZIP)
    bad = sidecar_for(KLINE_KEY, KLINE_ZIP, "f" * 64)
    fake.objects[checksum_url(KLINE_KEY)] = [
        httpx.Response(200, content=bad),
        httpx.Response(200, content=good),
    ]
    store = ArchiveStore(tmp_path, backoff_seconds=0)

    report = store.fetch([KLINE_KEY], retries=2, client_factory=fake.factory)

    assert report.ok == 1
    assert fake.count(archive_url(KLINE_KEY)) == 2
    assert store.checksum_path(KLINE_KEY).read_bytes() == good


def test_404_is_absent_and_not_retried_on_rerun(tmp_path: Path) -> None:
    fake = FakeArchive()  # holds nothing: every URL answers 404
    store = ArchiveStore(tmp_path, backoff_seconds=0)

    report = store.fetch([KLINE_KEY], retries=3, client_factory=fake.factory)

    assert report == FetchReport(requested=1, ok=0, absent=1, failed=0, skipped=0)
    # Absent only once Binance holds neither object: the sidecar 404 is confirmed on the archive.
    assert fake.calls() == [("GET", checksum_url(KLINE_KEY)), ("HEAD", archive_url(KLINE_KEY))]
    assert store.status(KLINE_KEY) == "absent"
    assert not store.path(KLINE_KEY).exists()

    again = FakeArchive()
    rerun = ArchiveStore(tmp_path, backoff_seconds=0).fetch(
        [KLINE_KEY], client_factory=again.factory
    )
    assert rerun == FetchReport(requested=1, ok=0, absent=0, failed=0, skipped=1)
    assert again.requests == []


def test_recheck_absent_re_asks_and_finds_a_late_publication(tmp_path: Path) -> None:
    day = ArchiveKey("klines_1h_daily", "BTCUSDT", "2026-10-03")
    payload = zip_bytes(
        day.filename.replace(".zip", ".csv"), fixture("BTCUSDT-1h-2025-06.headered.csv")
    )
    store = ArchiveStore(tmp_path, backoff_seconds=0)
    assert store.fetch([day], client_factory=FakeArchive().factory).absent == 1  # not out yet

    published = FakeArchive()
    published.put(day, payload)  # Binance publishes the day later
    plain = ArchiveStore(tmp_path, backoff_seconds=0).fetch([day], client_factory=published.factory)
    assert plain == FetchReport(requested=1, ok=0, absent=0, failed=0, skipped=1)
    assert published.requests == []

    rechecked = ArchiveStore(tmp_path, backoff_seconds=0)
    report = rechecked.fetch([day], recheck_absent=True, client_factory=published.factory)
    assert report == FetchReport(requested=1, ok=1, absent=0, failed=0, skipped=0)
    assert rechecked.status(day) == "ok"
    assert rechecked.path(day).read_bytes() == payload

    # Still absent on a recheck: recorded again, never as anything but absent.
    other = ArchiveKey("klines_1h_daily", "ETHUSDT", "2026-10-03")
    assert rechecked.fetch([other], client_factory=FakeArchive().factory).absent == 1
    again = rechecked.fetch([other], recheck_absent=True, client_factory=FakeArchive().factory)
    assert again == FetchReport(requested=1, ok=0, absent=1, failed=0, skipped=0)
    assert [record["status"] for record in index_lines(rechecked, "klines_1h_daily")] == [
        "absent",
        "ok",
        "absent",
        "absent",
    ]


def test_a_sidecar_404_for_an_existing_archive_is_failed_not_absent(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.objects[archive_url(KLINE_KEY)] = KLINE_ZIP  # the zip is out, its sidecar is not (yet)
    store = ArchiveStore(tmp_path, backoff_seconds=0)

    report = store.fetch([KLINE_KEY], retries=3, client_factory=fake.factory)

    assert report == FetchReport(requested=1, ok=0, absent=0, failed=1, skipped=0)
    # One look at the archive, and no download: an unverifiable zip is never kept.
    assert fake.calls() == [("GET", checksum_url(KLINE_KEY)), ("HEAD", archive_url(KLINE_KEY))]
    assert store.status(KLINE_KEY) == "failed"
    assert not store.path(KLINE_KEY).exists()
    assert "sidecar" in index_lines(store, "klines_1h_monthly")[-1]["error"]

    # "failed" is retried by a plain rerun, which succeeds once the sidecar is published.
    fake.put(KLINE_KEY, KLINE_ZIP)
    rerun = ArchiveStore(tmp_path, backoff_seconds=0).fetch(
        [KLINE_KEY], client_factory=fake.factory
    )
    assert rerun == FetchReport(requested=1, ok=1, absent=0, failed=0, skipped=0)
    assert ArchiveStore(tmp_path).status(KLINE_KEY) == "ok"


def test_an_archive_404_behind_an_existing_sidecar_is_failed_not_absent(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.objects[checksum_url(KLINE_KEY)] = sidecar_for(KLINE_KEY, KLINE_ZIP)  # zip not out yet
    store = ArchiveStore(tmp_path, backoff_seconds=0)

    report = store.fetch([KLINE_KEY], retries=3, client_factory=fake.factory)

    assert report == FetchReport(requested=1, ok=0, absent=0, failed=1, skipped=0)
    assert store.status(KLINE_KEY) == "failed"
    assert not store.checksum_path(KLINE_KEY).exists()

    fake.put(KLINE_KEY, KLINE_ZIP)
    assert (
        ArchiveStore(tmp_path, backoff_seconds=0).fetch([KLINE_KEY], client_factory=fake.factory).ok
        == 1
    )


def test_resume_skips_ok_keys_and_refetches_a_missing_file(tmp_path: Path) -> None:
    keys = [
        ArchiveKey("funding_monthly", "BTCUSDT", "2020-01"),
        ArchiveKey("funding_monthly", "BTCUSDT", "2020-02"),
        ArchiveKey("funding_monthly", "ETHUSDT", "2020-01"),
    ]
    fake = FakeArchive()
    for key in keys:
        fake.put(
            key,
            zip_bytes(
                key.filename.replace(".zip", ".csv"), fixture("BTCUSDT-fundingRate-2020-01.csv")
            ),
        )
    store = ArchiveStore(tmp_path, backoff_seconds=0)
    assert store.fetch(keys[:2], client_factory=fake.factory).ok == 2

    second = FakeArchive()
    second.objects = dict(fake.objects)
    resumed = ArchiveStore(tmp_path, backoff_seconds=0)
    report = resumed.fetch(keys + keys[:1], client_factory=second.factory)  # duplicates collapse

    assert report == FetchReport(requested=3, ok=1, absent=0, failed=0, skipped=2)
    assert {str(request.url) for request in second.requests} == {
        archive_url(keys[2]),
        checksum_url(keys[2]),
    }

    # An index that says "ok" for a file that has since vanished or been truncated means
    # "missing": fetch it again.
    resumed.path(keys[0]).unlink()
    truncated = resumed.path(keys[1])
    truncated.write_bytes(truncated.read_bytes()[:-1])
    assert resumed.status(keys[0]) == "missing"
    assert resumed.status(keys[1]) == "missing"
    third = FakeArchive()
    third.objects = dict(fake.objects)
    assert resumed.fetch(keys, client_factory=third.factory) == FetchReport(
        requested=3, ok=2, absent=0, failed=0, skipped=1
    )
    assert resumed.status(keys[0]) == resumed.status(keys[1]) == "ok"


def test_status_requires_the_checksum_sidecar(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.put(KLINE_KEY, KLINE_ZIP)
    store = ArchiveStore(tmp_path, backoff_seconds=0)
    assert store.fetch([KLINE_KEY], client_factory=fake.factory).ok == 1

    # An "ok" whose sidecar vanished, or was emptied, is no longer verifiable: "missing".
    store.checksum_path(KLINE_KEY).unlink()
    assert store.status(KLINE_KEY) == "missing"
    store.checksum_path(KLINE_KEY).write_bytes(b"")
    assert store.status(KLINE_KEY) == "missing"

    refetch = FakeArchive()
    refetch.put(KLINE_KEY, KLINE_ZIP)
    report = store.fetch([KLINE_KEY], client_factory=refetch.factory)

    assert report == FetchReport(requested=1, ok=1, absent=0, failed=0, skipped=0)
    assert refetch.calls() == [("GET", checksum_url(KLINE_KEY)), ("GET", archive_url(KLINE_KEY))]
    assert store.checksum_path(KLINE_KEY).read_bytes() == sidecar_for(KLINE_KEY, KLINE_ZIP)
    assert ArchiveStore(tmp_path).status(KLINE_KEY) == "ok"


def test_transient_errors_back_off_and_retry(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url == checksum_url(KLINE_KEY):
            attempt = calls.count(url)
            if attempt == 1:
                return httpx.Response(503, headers={"Retry-After": "0"})
            if attempt == 2:
                raise httpx.ConnectError("connection reset", request=request)
            if attempt == 3:
                return httpx.Response(429)
            return httpx.Response(200, content=sidecar_for(KLINE_KEY, KLINE_ZIP))
        if url == archive_url(KLINE_KEY):
            return httpx.Response(200, content=KLINE_ZIP)
        return httpx.Response(404)

    store = ArchiveStore(tmp_path, backoff_seconds=0)
    report = store.fetch(
        [KLINE_KEY],
        retries=3,
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert report.ok == 1
    assert calls.count(checksum_url(KLINE_KEY)) == 4

    # A host that keeps failing exhausts the retries and the key is recorded as failed.
    other = ArchiveKey("klines_1h_monthly", "ETHUSDT", "2020-01")
    always_503 = httpx.MockTransport(lambda request: httpx.Response(503))
    failed = store.fetch(
        [other], retries=2, client_factory=lambda: httpx.Client(transport=always_503)
    )
    assert failed == FetchReport(requested=1, ok=0, absent=0, failed=1, skipped=0)
    assert store.status(other) == "failed"
    assert "503" in index_lines(store, "klines_1h_monthly")[-1]["error"]


@pytest.mark.parametrize("concurrency", [0, 13])
def test_concurrency_is_capped_at_twelve(tmp_path: Path, concurrency: int) -> None:
    with pytest.raises(ValueError):
        ArchiveStore(tmp_path).fetch([KLINE_KEY], concurrency=concurrency)


def test_torn_final_index_line_is_ignored_and_kept_apart(tmp_path: Path) -> None:
    first = ArchiveKey("funding_monthly", "BTCUSDT", "2020-01")
    second = ArchiveKey("funding_monthly", "BTCUSDT", "2020-02")
    fake = FakeArchive()
    payload = zip_bytes("x.csv", fixture("BTCUSDT-fundingRate-2020-01.csv"))
    fake.put(first, payload)
    fake.put(second, payload)
    store = ArchiveStore(tmp_path, backoff_seconds=0)
    store.fetch([first], client_factory=fake.factory)
    torn = b'{"key":"funding_monthly/BTCUSDT/2020-02","sta'
    with store.index_path("funding_monthly").open("ab") as handle:
        handle.write(torn)  # a crash mid-append

    fresh = ArchiveStore(tmp_path, backoff_seconds=0)
    assert fresh.status(first) == "ok"
    assert fresh.status(second) == "missing"
    assert fresh.fetch([second], client_factory=fake.factory).ok == 1

    lines = fresh.index_path("funding_monthly").read_bytes().splitlines()
    assert lines[1] == torn
    assert json.loads(lines[2])["key"] == "funding_monthly/BTCUSDT/2020-02"
    assert ArchiveStore(tmp_path).status(second) == "ok"


def test_a_second_writer_on_the_same_kind_is_refused(tmp_path: Path) -> None:
    key = ArchiveKey("funding_monthly", "BTCUSDT", "2020-01")
    entered, release = threading.Event(), threading.Event()

    def slow_404(request: httpx.Request) -> httpx.Response:
        entered.set()
        release.wait(10)
        return httpx.Response(404)

    first = ArchiveStore(tmp_path, backoff_seconds=0)
    worker = threading.Thread(
        target=first.fetch,
        args=([key],),
        kwargs={"client_factory": lambda: httpx.Client(transport=httpx.MockTransport(slow_404))},
    )
    worker.start()
    live = tmp_path / "funding_monthly" / "BTCUSDT" / f".{key.filename}.1.1.part"
    try:
        assert entered.wait(10)
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_bytes(b"a live writer's partial")
        rival = ArchiveStore(tmp_path, backoff_seconds=0)
        assert rival.is_busy("funding_monthly")
        with pytest.raises(StoreBusyError):
            rival.fetch([key], client_factory=FakeArchive().factory)
        with pytest.raises(StoreBusyError):
            rival.adopt([tmp_path / "nowhere"], kind="funding_monthly")
        assert live.exists()  # only the lock holder sweeps partials
        # another kind is independent
        assert rival.fetch([KLINE_KEY], client_factory=FakeArchive().factory).absent == 1
    finally:
        release.set()
        worker.join(10)
    assert not ArchiveStore(tmp_path).is_busy("funding_monthly")
    assert ArchiveStore(tmp_path).status(key) == "absent"
    assert live.exists()
    ArchiveStore(tmp_path).fetch([key], client_factory=FakeArchive().factory)  # takes the lock
    assert not live.exists()


def test_a_writer_killed_by_sigterm_leaves_a_partial_that_the_next_writer_sweeps(
    tmp_path: Path,
) -> None:
    key = ArchiveKey("funding_monthly", "BTCUSDT", "2020-01")
    store = ArchiveStore(tmp_path, backoff_seconds=0)
    stall = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "from crypto_trade.tournament.v9.acquire import archives\n"
        "def stall(*args, **kwargs):\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(60)\n"
        "os.rename = stall\n"
        "archives._write_atomic(Path(sys.argv[1]), b'half of an archive')\n"
    )
    writer = subprocess.Popen(
        [sys.executable, "-c", stall, str(store.path(key))], stdout=subprocess.PIPE, text=True
    )
    try:
        assert writer.stdout.readline().strip() == "ready"
    finally:
        writer.terminate()  # SIGTERM: Python's default action exits without running `finally`
        writer.wait(30)
    assert writer.returncode == -15
    [partial] = store.path(key).parent.glob(".*.part")
    assert partial.read_bytes() == b"half of an archive"
    other_kind = tmp_path / "klines_1h_monthly" / "BTCUSDT" / ".BTCUSDT-1h-2020-01.zip.7.7.part"
    other_kind.parent.mkdir(parents=True)
    other_kind.write_bytes(b"another kind's partial")

    messages: list[str] = []
    fake = FakeArchive()
    payload = zip_bytes(
        key.filename.replace(".zip", ".csv"), fixture("BTCUSDT-fundingRate-2020-01.csv")
    )
    fake.put(key, payload)
    report = ArchiveStore(tmp_path, backoff_seconds=0, log=messages.append).fetch(
        [key], client_factory=fake.factory
    )

    assert report.ok == 1
    assert list(store.path(key).parent.glob(".*.part")) == []
    assert store.path(key).read_bytes() == payload
    assert other_kind.exists()  # a kind is swept only by a writer that holds its lock
    assert any("1 stale partial" in message for message in messages), messages
    ArchiveStore(tmp_path).adopt([tmp_path / "nowhere"], kind="klines_1h_monthly")
    assert not other_kind.exists()


# --- S3 listings ----------------------------------------------------------------------------


def listing_page(
    prefix: str,
    *,
    keys: Sequence[str] = (),
    prefixes: Sequence[str] = (),
    truncated: bool = False,
    next_marker: str | None = None,
) -> bytes:
    body = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
        f"<Name>data.binance.vision</Name><Prefix>{prefix}</Prefix><MaxKeys>1000</MaxKeys>",
        f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>",
    ]
    if next_marker is not None:
        body.append(f"<NextMarker>{next_marker}</NextMarker>")
    body += [f"<Contents><Key>{key}</Key><Size>12</Size></Contents>" for key in keys]
    body += [f"<CommonPrefixes><Prefix>{value}</Prefix></CommonPrefixes>" for value in prefixes]
    body.append("</ListBucketResult>")
    return "".join(body).encode()


def test_list_archive_symbols_follows_pagination() -> None:
    root = "data/futures/um/monthly/klines/"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert str(request.url).startswith(LISTING)
        if not request.url.params.get("marker"):
            page = listing_page(
                root,
                prefixes=[root + "AAAUSDT/", root + "BBBUSDT/"],
                truncated=True,
                next_marker=root + "BBBUSDT/",
            )
        else:
            page = listing_page(root, prefixes=[root + "CCCUSDT/"])
        return httpx.Response(200, content=page)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        symbols = list_archive_symbols(root, client=client)

    assert symbols == ["AAAUSDT", "BBBUSDT", "CCCUSDT"]
    assert seen[0].url.params["prefix"] == root
    assert seen[0].url.params["delimiter"] == "/"
    assert seen[1].url.params["marker"] == root + "BBBUSDT/"
    assert all(request.headers["User-Agent"] == USER_AGENT for request in seen)


def test_enumerate_keys_lists_the_actual_periods_and_reports_gaps() -> None:
    prefix = "data/futures/um/daily/metrics/BTCUSDT/"
    page_one = [
        prefix + "BTCUSDT-metrics-2020-09-01.zip",
        prefix + "BTCUSDT-metrics-2020-09-01.zip.CHECKSUM",
        prefix + "BTCUSDT-metrics-2020-09-02.zip",
    ]
    page_two = [
        prefix + "BTCUSDT-metrics-2020-09-02.zip.CHECKSUM",
        prefix + "BTCUSDT-metrics-2020-09-04.zip",
        prefix + "BTCUSDT-metrics-2020-09-04.zip.CHECKSUM",
        prefix + "BTCUSDT-metrics-2020-09-05.zip",  # no sidecar listed (yet)
        prefix + "BTCUSDT-metrics-2020-09-06.zip.CHECKSUM",  # a sidecar without its zip
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert "delimiter" not in params
        if params["prefix"] == prefix:
            if params.get("marker") == page_one[-1]:
                return httpx.Response(200, content=listing_page(prefix, keys=page_two))
            assert "marker" not in params
            return httpx.Response(200, content=listing_page(prefix, keys=page_one, truncated=True))
        return httpx.Response(200, content=listing_page(params["prefix"]))

    keys, listing = enumerate_keys(
        "metrics_daily",
        ["BTCUSDT", "XUSDT"],
        start="2020-09-02",
        end="2020-09",  # a month bound on a daily kind runs to the month's last day
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # A listed zip is a key even without its sidecar: fetching it ends "failed" until Binance
    # publishes the sidecar, which surfaces the hole instead of hiding it.
    assert keys == [
        ArchiveKey("metrics_daily", "BTCUSDT", "2020-09-02"),
        ArchiveKey("metrics_daily", "BTCUSDT", "2020-09-04"),
        ArchiveKey("metrics_daily", "BTCUSDT", "2020-09-05"),
    ]
    assert listing["BTCUSDT"] == {
        "listed": 4,
        "first": "2020-09-01",
        "last": "2020-09-05",
        "selected": 3,
        "gaps": [["2020-09-03", "2020-09-03"]],
        "unverifiable": ["2020-09-05"],
        "orphan_checksums": ["2020-09-06"],
    }
    assert listing["XUSDT"] == {
        "listed": 0,
        "first": None,
        "last": None,
        "selected": 0,
        "gaps": [],
        "unverifiable": [],
        "orphan_checksums": [],
    }


# --- epochs and zip readers -----------------------------------------------------------------


def test_epoch_to_utc_reads_milliseconds_and_microseconds_by_magnitude() -> None:
    expected = [utc("2020-01-01"), utc("2025-01-01"), utc("2020-01-02 00:00:00.002")]
    index = epoch_to_utc(np.array([1577836800000, 1735689600000000, 1577923200002]))
    assert str(index.dtype) == "datetime64[us, UTC]"
    assert list(index) == expected
    as_text = epoch_to_utc(np.array(["1577836800000", "1735689600000000", "1577923200002"]))
    assert list(as_text) == expected
    assert str(as_text.dtype) == "datetime64[us, UTC]"
    assert len(epoch_to_utc(np.array([], dtype=np.int64))) == 0


@pytest.mark.parametrize(
    "values",
    [
        [1577836800],  # seconds would read as January 1970
        [1577836800000000000],  # nanoseconds would read as the year 51970
        ["2020-01-01"],
        [float("nan")],
        [1577836800000.5],
        [-1],
    ],
)
def test_epoch_to_utc_refuses_what_is_not_a_ms_or_us_epoch(values: list) -> None:
    with pytest.raises(ValueError):
        epoch_to_utc(np.array(values, dtype=object))


def test_read_kline_zip_parses_headerless_and_headered_archives(tmp_path: Path) -> None:
    headerless = fixture("BTCUSDT-1h-2020-01.headerless.csv")
    frame = read_kline_zip(
        write_zip(tmp_path / "a" / "BTCUSDT-1h-2020-01.zip", headerless), "BTCUSDT"
    )

    assert list(frame.columns) == [column for column, _ in datasets.SPECS["bars_1h"].columns]
    assert datasets.validate_frame("bars_1h", frame) is frame
    assert frame["open_time"].tolist() == [
        utc("2020-01-01 00:00"),
        utc("2020-01-01 01:00"),
        utc("2020-01-01 02:00"),
    ]
    first = frame.iloc[0]
    assert (first["open"], first["high"], first["low"], first["close"]) == (
        7189.43,
        7190.52,
        7170.15,
        7171.55,
    )
    assert first["volume"] == 2449.049
    assert first["quote_volume"] == 17576424.4397
    assert first["trades"] == 3688
    assert first["taker_buy_volume"] == 996.198
    assert first["taker_buy_quote_volume"] == 7149370.76353
    assert frame["symbol"].tolist() == ["BTCUSDT"] * 3
    assert frame["source"].isna().all()  # the caller names the source

    # The same rows behind a header line parse identically: the header row is detected, not read.
    header = fixture("BTCUSDT-1h-2025-06.headered.csv").splitlines()[0]
    behind_header = write_zip(tmp_path / "b" / "BTCUSDT-1h-2020-01.zip", header + "\n" + headerless)
    pd.testing.assert_frame_equal(read_kline_zip(behind_header, "BTCUSDT"), frame)

    headered = read_kline_zip(
        write_zip(
            tmp_path / "c" / "BTCUSDT-1h-2025-06.zip", fixture("BTCUSDT-1h-2025-06.headered.csv")
        ),
        "BTCUSDT",
        source="archive_monthly",
    )
    datasets.validate_frame("bars_1h", headered)
    assert headered["open_time"].tolist() == [utc("2025-06-01 00:00"), utc("2025-06-01 01:00")]
    assert headered["close"].tolist() == [104408.7, 104085.2]
    assert headered["trades"].tolist() == [71534, 90869]
    assert (headered["source"] == "archive_monthly").all()


def test_read_kline_zip_microsecond_epochs_match_millisecond_ones(tmp_path: Path) -> None:
    lines = fixture("BTCUSDT-1h-2025-06.headered.csv").splitlines()
    micro = [lines[0]]
    for line in lines[1:]:
        cells = line.split(",")
        cells[0] = str(int(cells[0]) * 1000)  # open_time in µs
        cells[6] = str(int(cells[6]) * 1000 + 999)  # close_time in µs
        micro.append(",".join(cells))
    in_ms = read_kline_zip(write_zip(tmp_path / "ms" / "X.zip", "\n".join(lines) + "\n"), "BTCUSDT")
    in_us = read_kline_zip(write_zip(tmp_path / "us" / "X.zip", "\n".join(micro) + "\n"), "BTCUSDT")
    pd.testing.assert_frame_equal(in_us, in_ms)
    assert str(in_us["open_time"].dtype) == "datetime64[us, UTC]"


def test_read_kline_zip_drops_exact_duplicates_and_refuses_conflicting_ones(
    tmp_path: Path,
) -> None:
    rows = fixture("BTCUSDT-1h-2020-01.headerless.csv").splitlines()
    doubled = write_zip(tmp_path / "a" / "X.zip", "\n".join(rows + rows[:1]) + "\n")
    assert len(read_kline_zip(doubled, "BTCUSDT")) == 3
    conflicting = rows[0].replace("7171.55", "7171.56")
    clash = write_zip(tmp_path / "b" / "X.zip", "\n".join([*rows, conflicting]) + "\n")
    with pytest.raises(ValueError, match="duplicate"):
        read_kline_zip(clash, "BTCUSDT")


def test_read_funding_zip_keeps_jitter_and_floors_the_hour(tmp_path: Path) -> None:
    frame = read_funding_zip(
        write_zip(
            tmp_path / "BTCUSDT-fundingRate-2020-01.zip", fixture("BTCUSDT-fundingRate-2020-01.csv")
        ),
        "BTCUSDT",
    )

    assert list(frame.columns) == [column for column, _ in datasets.SPECS["funding"].columns]
    assert datasets.validate_frame("funding", frame) is frame
    assert frame["funding_time"].iloc[3] == utc("2020-01-02 00:00:00.002")
    assert frame["hour"].tolist() == [
        utc("2020-01-01 00:00"),
        utc("2020-01-01 08:00"),
        utc("2020-01-01 16:00"),
        utc("2020-01-02 00:00"),
    ]
    assert frame["rate"].tolist() == [-0.00012359, -0.00012383, -0.00009664, 0.00003662]
    assert frame["interval_hours"].tolist() == [8.0] * 4
    assert frame["mark_price"].isna().all()
    assert frame["source"].isna().all()


def test_read_metrics_zip_blank_open_interest_is_nan_never_zero(tmp_path: Path) -> None:
    lines = fixture("ETHUSDT-metrics-2022-03-15.csv").splitlines()
    cells = lines[2].split(",")
    cells[2] = '""'  # a blank sum_open_interest, as the archives publish a missing bucket
    lines[2] = ",".join(cells)
    cells = lines[3].split(",")
    cells[3] = ""  # a blank sum_open_interest_value
    lines[3] = ",".join(cells)
    path = write_zip(tmp_path / "ETHUSDT-metrics-2022-03-15.zip", "\n".join(lines) + "\n")

    frame = read_metrics_zip(path, "ETHUSDT")

    assert list(frame.columns) == ["create_time", "symbol", "oi", "oi_value"]
    assert str(frame["create_time"].dtype) == "datetime64[us, UTC]"
    assert frame["symbol"].dtype == datasets.STRING
    assert frame["create_time"].tolist() == [
        utc("2022-03-15 00:00"),
        utc("2022-03-15 00:05"),
        utc("2022-03-15 00:10"),
    ]
    assert frame["oi"].isna().tolist() == [False, True, False]
    assert frame["oi_value"].isna().tolist() == [False, False, True]
    assert not (frame["oi"] == 0).any()
    assert not (frame["oi_value"] == 0).any()
    assert frame["oi"].iloc[0] == 503285.334
    assert frame["oi_value"].iloc[1] == 1307470882.34714


def test_read_metrics_zip_zero_placeholders_are_nan(tmp_path: Path) -> None:
    # Binance writes 0E-8 where it has no snapshot (here mid-morning, between ~504M rows).
    path = write_zip(tmp_path / "x.zip", fixture("1000BONKUSDT-metrics-2023-11-23.csv"))

    frame = read_metrics_zip(path, "1000BONKUSDT")

    assert frame["create_time"].tolist() == [
        utc("2023-11-23 03:45"),
        utc("2023-11-23 03:50"),
        utc("2023-11-23 03:55"),
        utc("2023-11-23 04:00"),
    ]
    assert frame["oi"].iloc[0] == 504361190.0
    assert frame["oi_value"].iloc[0] == 2198434.7730315
    assert frame["oi"].isna().tolist() == [False, True, True, True]
    assert frame["oi_value"].isna().tolist() == [False, True, True, True]


def test_read_metrics_zip_drops_exact_duplicates_and_sorts(tmp_path: Path) -> None:
    doubled = read_metrics_zip(
        write_zip(tmp_path / "a.zip", fixture("BTCUSDT-metrics-2021-01-01.csv")), "BTCUSDT"
    )
    assert doubled["create_time"].tolist() == [utc("2021-01-01 00:00"), utc("2021-01-01 00:05")]
    assert doubled["oi"].tolist() == [34935.881, 35077.181]

    shuffled = read_metrics_zip(
        write_zip(tmp_path / "b.zip", fixture("BTCUSDT-metrics-2026-10-02.csv")), "BTCUSDT"
    )
    assert shuffled["create_time"].tolist() == [
        utc("2026-10-02 00:05"),
        utc("2026-10-02 00:25"),
        utc("2026-10-02 00:35"),
    ]
    assert shuffled["oi"].tolist() == [96919.198, 96917.465, 96826.735]


def test_read_metrics_zip_refuses_a_foreign_symbol(tmp_path: Path) -> None:
    path = write_zip(tmp_path / "x.zip", fixture("ETHUSDT-metrics-2022-03-15.csv"))
    with pytest.raises(ValueError, match="ETHUSDT"):
        read_metrics_zip(path, "BTCUSDT")


# --- adopt ----------------------------------------------------------------------------------


def test_adopt_copies_verified_pairs_and_tells_marks_from_trades(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    trade = write_zip(
        cache / "bars-1h" / "BTCUSDT" / "BTCUSDT-1h-2020-01.zip",
        fixture("BTCUSDT-1h-2020-01.headerless.csv"),
    )
    mark = write_zip(
        cache / "mark_price_1h" / "BTCUSDT" / "BTCUSDT-1h-2020-01.zip",
        fixture("BTCUSDT-mark-1h-2020-01.headerless.csv"),
    )
    funding = write_zip(
        cache / "funding_rate" / "BTCUSDT" / "BTCUSDT-fundingRate-2020-01.zip",
        fixture("BTCUSDT-fundingRate-2020-01.csv"),
    )
    write_zip(  # an 8h archive is not a V8 kind and is not even looked at
        cache / "transaction_8h" / "BTCUSDT" / "BTCUSDT-8h-2020-01.zip",
        fixture("BTCUSDT-1h-2020-01.headerless.csv"),
    )
    mark_key = ArchiveKey("mark_1h_monthly", "BTCUSDT", "2020-01")
    funding_key = ArchiveKey("funding_monthly", "BTCUSDT", "2020-01")
    store = ArchiveStore(tmp_path / "raw")

    klines_only = store.adopt([cache], kind="klines_1h_monthly")

    # The trade and mark archives share a file name; only the content tells them apart.
    assert (klines_only.scanned, klines_only.adopted, klines_only.rejected) == (2, 1, 1)
    assert store.status(KLINE_KEY) == "ok"
    assert store.path(KLINE_KEY).read_bytes() == trade.read_bytes()
    assert (
        store.checksum_path(KLINE_KEY).read_bytes()
        == trade.with_name(trade.name + ".CHECKSUM").read_bytes()
    )
    assert store.status(mark_key) == "missing"

    everything = store.adopt([cache])

    assert (everything.adopted, everything.already, everything.rejected) == (2, 1, 0)
    assert store.path(mark_key).read_bytes() == mark.read_bytes()
    assert store.path(funding_key).read_bytes() == funding.read_bytes()
    record = index_lines(store, "mark_1h_monthly")[-1]
    assert record["source"] == "adopt"
    assert record["adopted_from"] == str(mark.resolve())
    assert record["sha256"] == sha256(mark.read_bytes())
    assert ArchiveStore(tmp_path / "raw").status(mark_key) == "ok"


@pytest.mark.parametrize("kind", ["klines_1h_monthly", "klines_1h_daily", "klines_1m_daily"])
def test_explicit_trade_adoption_keeps_verified_dormant_placeholder_bars(tmp_path, kind):
    key = ArchiveKey(kind, "BTCUSDT", "2020-01" if "monthly" in kind else "2020-01-01")
    rows = []
    for line in fixture("BTCUSDT-1h-2020-01.headerless.csv").splitlines():
        fields = line.split(",")
        for index in (5, 7, 8, 9, 10):
            fields[index] = "0"
        rows.append(",".join(fields))
    source = write_zip(tmp_path / "cache" / key.symbol / key.filename, "\n".join(rows) + "\n")
    automatic = ArchiveStore(tmp_path / "automatic").adopt([source])
    assert automatic.rejected == 1 and automatic.adopted == 0
    explicit = ArchiveStore(tmp_path / "explicit")
    report = explicit.adopt([source], kind=kind)
    assert report.adopted == 1 and report.rejected == 0
    assert explicit.path(key).read_bytes() == source.read_bytes()
    if "monthly" in kind:
        marks = ArchiveStore(tmp_path / "marks").adopt([source], kind="mark_1h_monthly")
        assert marks.rejected == 1 and marks.adopted == 0


def test_adopt_refuses_unverified_or_conflicting_archives(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    text = fixture("BTCUSDT-fundingRate-2020-01.csv")
    write_zip(cache / "a" / "BTCUSDT" / "BTCUSDT-fundingRate-2020-01.zip", text, sidecar="0" * 64)
    write_zip(cache / "b" / "BTCUSDT" / "BTCUSDT-fundingRate-2020-02.zip", text, sidecar=None)
    write_zip(cache / "c" / "ETHUSDT" / "BTCUSDT-fundingRate-2020-03.zip", text)  # misplaced
    store = ArchiveStore(tmp_path / "raw", backoff_seconds=0)

    report = store.adopt([cache], kind="funding_monthly")

    assert (report.scanned, report.adopted, report.rejected) == (3, 0, 3)
    assert sum(report.reasons.values()) == 3
    for period in ("2020-01", "2020-02", "2020-03"):
        assert store.status(ArchiveKey("funding_monthly", "BTCUSDT", period)) == "missing"

    # A verified archive that differs from the one already held is a conflict, never a swap.
    key = ArchiveKey("funding_monthly", "BTCUSDT", "2020-04")
    april = "calc_time,funding_interval_hours,last_funding_rate\n"
    fetched = zip_bytes(key.filename.replace(".zip", ".csv"), april + "1585699200000,8,0.0001\n")
    fake = FakeArchive()
    fake.put(key, fetched)
    assert store.fetch([key], client_factory=fake.factory).ok == 1
    write_zip(cache / "d" / "BTCUSDT" / key.filename, april + "1585699200000,8,0.0002\n")

    conflicted = store.adopt([cache / "d"], kind="funding_monthly")

    assert (conflicted.scanned, conflicted.conflicts, conflicted.adopted) == (1, 1, 0)
    assert store.path(key).read_bytes() == fetched
    assert store.record(key)["sha256"] == sha256(fetched)


def test_adopt_accepts_a_metrics_day_that_ends_with_the_next_day_snapshot(tmp_path: Path) -> None:
    # Real files: each starts at 00:05 and ends with the next day's 00:00 snapshot, which
    # 1000FLOKIUSDT's file stamps one second late.
    cache = tmp_path / "cache"
    shib = fixture("1000SHIBUSDT-metrics-2024-04-03.csv")
    floki = fixture("1000FLOKIUSDT-metrics-2024-04-03.csv")
    assert shib.splitlines()[-1].startswith("2024-04-04 00:00:00,")
    assert floki.splitlines()[-1].startswith("2024-04-04 00:00:01,")
    write_zip(cache / "1000SHIBUSDT" / "1000SHIBUSDT-metrics-2024-04-03.zip", shib)
    write_zip(cache / "1000FLOKIUSDT" / "1000FLOKIUSDT-metrics-2024-04-03.zip", floki)
    store = ArchiveStore(tmp_path / "raw")

    report = store.adopt([cache], kind="metrics_daily")

    assert (report.scanned, report.adopted, report.rejected) == (2, 2, 0), report.reasons
    for symbol in ("1000SHIBUSDT", "1000FLOKIUSDT"):
        assert store.status(ArchiveKey("metrics_daily", symbol, "2024-04-03")) == "ok"

    # Only that one snapshot: a later next-day row, or any row of the previous day, is refused.
    late = shib.replace("2024-04-04 00:00:00,", "2024-04-04 00:05:00,")
    early = shib.replace("2024-04-03 00:05:00,", "2024-04-02 23:55:00,")
    write_zip(tmp_path / "late" / "1000SHIBUSDT" / "1000SHIBUSDT-metrics-2024-04-03.zip", late)
    write_zip(tmp_path / "early" / "1000SHIBUSDT" / "1000SHIBUSDT-metrics-2024-04-03.zip", early)
    for name in ("late", "early"):
        refused = ArchiveStore(tmp_path / f"raw-{name}").adopt(
            [tmp_path / name], kind="metrics_daily"
        )
        assert refused.reasons == {"rows outside the archive's period": 1}, name

    # Monthly kinds keep the strict window: a February event in a January funding file.
    january = fixture("BTCUSDT-fundingRate-2020-01.csv") + "1580515200000,8,0.0001\n"
    write_zip(tmp_path / "feb" / "BTCUSDT" / "BTCUSDT-fundingRate-2020-01.zip", january)
    strict = ArchiveStore(tmp_path / "raw-feb").adopt([tmp_path / "feb"], kind="funding_monthly")
    assert strict.reasons == {"rows outside the archive's period": 1}


# --- candidate symbols ----------------------------------------------------------------------


def eight_hour_bars(daily: dict[str, list[tuple[str, str, float]]]) -> pd.DataFrame:
    """8h bars from ``{symbol: [(first_day, last_day, daily_quote_volume), ...]}``."""

    rows = []
    for symbol, spans in daily.items():
        for first, last, volume in spans:
            for day in pd.date_range(first, last, freq="D", tz="UTC"):
                for hour in (0, 8, 16):
                    rows.append(
                        {
                            "open_time": day + pd.Timedelta(hours=hour),
                            "symbol": symbol,
                            "close": 1.0,
                            "quote_volume": volume / 3,
                        }
                    )
    frame = pd.DataFrame(rows)
    frame["open_time"] = frame["open_time"].dt.as_unit("ns")  # as V6 stores them
    return frame


def test_candidate_symbols_picks_the_top_k_union(tmp_path: Path) -> None:
    snapshot, forward = tmp_path / "snapshot-v6", tmp_path / "forward-v6"
    snapshot.mkdir()
    forward.mkdir()
    # Mondays 2021-01-04, -11, -18, -25; each ranks the 7 days before it.
    early = ("2020-12-28", "2021-01-10")
    late = ("2021-01-11", "2021-01-31")
    eight_hour_bars(
        {
            "AAAUSDT": [(*early, 300.0)],
            "BBBUSDT": [(*early, 3.0), ("2021-01-11", "2021-01-17", 3.0)],  # stale; forward wins
            "CCCUSDT": [("2020-12-28", "2021-01-17", 150.0)],
            "DDDUSDT": [("2020-12-28", "2021-01-17", 30.0)],
            "USDCUSDT": [("2020-12-28", "2021-01-17", 10_000.0)],  # stablecoin
            "TSLAUSDT": [("2020-12-28", "2021-01-17", 10_000.0)],  # TradFi per exchangeInfo
            "FFFUSDT": [("2020-12-28", "2021-01-17", 0.0)],  # placeholder bars only
            "BTCUSDT": [("2020-12-28", "2021-01-17", 1.0)],
        }
    ).to_parquet(snapshot / "bars.parquet")
    eight_hour_bars(
        {
            "AAAUSDT": [(*late, 3.0)],
            "BBBUSDT": [(*late, 300.0)],
            "CCCUSDT": [late + (150.0,)],
            "DDDUSDT": [late + (30.0,)],
            "BTCUSDT": [late + (1.0,)],
            # listed two days before the last Monday: five of its seven days are zero
            "GGGUSDT": [("2021-01-23", "2021-01-24", 1_000_000.0)],
        }
    ).to_parquet(forward / "bars.parquet")
    exchange_info = {
        "symbols": [
            {"symbol": "TSLAUSDT", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "EQUITY"},
            {"symbol": "AAAUSDT", "contractType": "PERPETUAL", "underlyingType": "COIN"},
        ]
    }

    result = candidate_symbols(
        [snapshot, forward],
        pool_rank=2,
        trailing_days=7,
        start="2021-01-04",
        end="2021-02-01",
        exchange_info=exchange_info,
    )

    assert isinstance(result, CandidateSet)
    assert result.symbols == ("AAAUSDT", "BBBUSDT", "BTCUSDT", "CCCUSDT", "ETHUSDT")
    assert result.first_seen == {
        "AAAUSDT": "2021-01-04",
        "CCCUSDT": "2021-01-04",
        "BBBUSDT": "2021-01-18",
        "BTCUSDT": "2021-01-04",  # forced, first Monday of the grid
        "ETHUSDT": "2021-01-04",  # forced although absent from the bars
    }
    provenance = result.provenance
    assert provenance["mondays"] == 4
    assert provenance["pool_rank"] == 2
    assert provenance["trailing_days"] == 7
    assert set(provenance["excluded"]) == {"USDCUSDT", "TSLAUSDT"}
    assert any("stablecoin" in reason for reason in provenance["excluded"]["USDCUSDT"])
    assert any("TRADIFI" in reason.upper() for reason in provenance["excluded"]["TSLAUSDT"])
    assert provenance["forced"] == ["BTCUSDT", "ETHUSDT"]
    assert provenance["overlap"]["rows"] > 0
    assert provenance["overlap"]["differing_quote_volume"] > 0
    assert [entry["rows"] for entry in provenance["inputs"]] == [
        len(pd.read_parquet(snapshot / "bars.parquet")),
        len(pd.read_parquet(forward / "bars.parquet")),
    ]
    json.dumps(result.to_json())  # the CLI writes it as JSON


def test_candidate_symbols_breaks_volume_ties_by_symbol(tmp_path: Path) -> None:
    eight_hour_bars(
        {
            "YYYUSDT": [("2020-12-28", "2021-01-10", 100.0)],
            "XXXUSDT": [("2020-12-28", "2021-01-10", 100.0)],
            "ZZZUSDT": [("2020-12-28", "2021-01-10", 100.0)],
        }
    ).to_parquet(tmp_path / "bars.parquet")

    result = candidate_symbols(
        [tmp_path], pool_rank=1, trailing_days=7, start="2021-01-04", end="2021-01-12"
    )

    assert result.symbols == ("BTCUSDT", "ETHUSDT", "XXXUSDT")
    assert result.provenance["mondays"] == 2
    assert result.provenance["pool_size"] == {"min": 1, "max": 1}


def test_exclusion_reasons_follow_the_local_classification() -> None:
    coin = {"contractType": "PERPETUAL", "underlyingType": "COIN"}
    assert exclusion_reasons("BTCUSDT", None) == ()
    assert exclusion_reasons("SOLUSDT", coin) == ()
    assert exclusion_reasons("1000PEPEUSDT", coin) == ()
    assert exclusion_reasons("币安人生USDT", coin) == ()
    for symbol in (
        "USDCUSDT",  # stablecoin
        "FDUSDUSDT",
        "PAXGUSDT",  # tokenised gold
        "XAUTUSDT",
        "BTCUPUSDT",  # leveraged token
        "BTCDOMUSDT",  # index contract absent from exchangeInfo
        "BTCUSDT_260925",  # a delivery contract
        "BTCUSDC",  # not USDT
        "AAA／USDT",  # a separator is not part of an exact contract identity
    ):
        assert exclusion_reasons(symbol, None), symbol
    assert exclusion_reasons(
        "TSLAUSDT", {"contractType": "TRADIFI_PERPETUAL", "underlyingType": "EQUITY"}
    )
    assert exclusion_reasons("ALLUSDT", {"contractType": "PERPETUAL", "underlyingType": "INDEX"})
    assert exclusion_reasons(
        "XAUUSDT", {"contractType": "TRADIFI_PERPETUAL", "underlyingType": "COMMODITY"}
    )


# --- CLI ------------------------------------------------------------------------------------


def test_cli_status_reports_every_kind(tmp_path: Path) -> None:
    fake = FakeArchive()
    fake.put(KLINE_KEY, KLINE_ZIP)
    ArchiveStore(tmp_path, backoff_seconds=0).fetch([KLINE_KEY], client_factory=fake.factory)

    completed = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "top40v9_acquire.py"),
            "status",
            "--root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    for kind in KINDS:
        assert kind in completed.stdout
    line = next(line for line in completed.stdout.splitlines() if "klines_1h_monthly" in line)
    assert "ok=1" in line


def test_cli_fetch_rechecks_absent_keys_only_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location(
        "top40v9_acquire_cli", REPO / "scripts" / "top40v9_acquire.py"
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    day = ArchiveKey("klines_1h_daily", "BTCUSDT", "2026-10-03")
    root = tmp_path / "raw"
    assert ArchiveStore(root).fetch([day], client_factory=FakeArchive().factory).absent == 1
    published = FakeArchive()  # Binance publishes the day afterwards
    published.put(day, zip_bytes("x.csv", fixture("BTCUSDT-1h-2025-06.headered.csv")))
    monkeypatch.setattr(archives_module, "default_client", published.factory)
    listed = {"listed": 1, "gaps": [], "unverifiable": [], "orphan_checksums": []}
    monkeypatch.setattr(cli, "enumerate_keys", lambda *args, **kwargs: ([day], {"BTCUSDT": listed}))
    (tmp_path / "symbols.txt").write_text("BTCUSDT\n")
    argv = [
        "fetch",
        "--kind",
        "klines_1h_daily",
        "--symbols-file",
        str(tmp_path / "symbols.txt"),
        "--start",
        "2026-10-03",
        "--end",
        "2026-10-03",
        "--root",
        str(root),
        "--log",
        str(tmp_path / "fetch.log"),
    ]

    assert cli.build_parser().parse_args(argv).recheck_absent is False
    assert cli.main(argv) == 0
    assert published.requests == []
    assert ArchiveStore(root).status(day) == "absent"

    assert cli.main([*argv, "--recheck-absent"]) == 0
    assert ArchiveStore(root).status(day) == "ok"
    assert "absent keys rechecked" in (tmp_path / "fetch.log").read_text()
