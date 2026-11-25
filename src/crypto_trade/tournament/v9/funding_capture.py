"""Organizer-only funding REST pages and exact offline replay through the pinned parser.

These are new current captures, never reconstructed bytes of an earlier failed request. Partial
calls retain their received pages but cannot be replayed as a completed funding observation.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import uuid
from pathlib import Path

import httpx
import pandas as pd

from crypto_trade.tournament.v9.acquire.proxy import FUNDING, MAX_LIMIT, ProxyClient, _ms_range
from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.policy import POLICY
from crypto_trade.tournament.v9.windows import utc

SCHEMA = "top40-v9-funding-rest-capture-v1"
MAX_PAGES = 4096
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def _real(path: Path) -> Path:
    absolute = Path(os.path.abspath(path))
    if absolute.resolve() != absolute:
        raise ValueError("funding capture path traverses a symlink")
    return absolute


def _now() -> str:
    return pd.Timestamp.now(tz="UTC").isoformat()


def _read(path: Path, limit: int) -> bytes:
    path = _real(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise ValueError("funding capture is not a bounded independent regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        after = os.fstat(fd)
        if len(data) > limit or (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("funding capture changed during its read")
        return data
    finally:
        os.close(fd)


def _write(path: Path, data: bytes) -> dict:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return dict(file=path.name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


class FundingRestCapture:
    """One bounded, durable page journal; its private root is never a participant mount."""

    def __init__(self, root: Path):
        root = _real(root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _real(root)
        self.directory = root / uuid.uuid4().hex
        self.directory.mkdir(mode=0o700)
        self.path = self.directory / "capture.json"
        self.body = dict(
            schema=SCHEMA,
            source_kind="current_local_proxy_response",
            original_body_visibility="unknown",
            base_url=POLICY.proxy_url,
            started_at=_now(),
            state="open",
            calls=[],
            pages=[],
            raw_bytes=0,
            parsed_bytes=0,
        )
        self._active: int | None = None
        self._transport: _RecordingTransport | None = None
        self._save()

    def _save(self):
        atomic_json(self.path, self.body)

    def transport(self, inner: httpx.BaseTransport | None = None) -> httpx.BaseTransport:
        if self._transport is not None:
            raise ValueError("funding capture transport is created once")
        self._transport = _RecordingTransport(self, inner)
        return self._transport

    def wrap(self, proxy: ProxyClient) -> CapturedFundingProxy:
        if proxy.base_url != self.body["base_url"]:
            raise ValueError("funding capture proxy differs from the approved source")
        return CapturedFundingProxy(proxy, self)

    def begin(self, symbol, start, end):
        if self._active is not None or self.body["state"] != "open":
            raise ValueError("funding capture has an active or closed call")
        if len(self.body["calls"]) >= MAX_PAGES:
            raise ValueError("funding capture call bound exhausted")
        self._active = len(self.body["calls"])
        self.body["calls"].append(
            dict(
                symbol=symbol,
                start=utc(start).isoformat(),
                end=utc(end).isoformat(),
                started_at=_now(),
                state="pending",
                pages=[],
            )
        )
        self._save()

    def end(self, frame: pd.DataFrame | None, error: BaseException | None = None):
        if self._active is None:
            raise ValueError("funding capture has no active call")
        call = self.body["calls"][self._active]
        if frame is not None:
            data = frame.to_parquet(index=False, compression="zstd")
            if len(data) + self.body["raw_bytes"] + self.body["parsed_bytes"] > MAX_CAPTURE_BYTES:
                raise ValueError("funding parsed capture exceeds its byte bound")
            call["parsed"] = _write(self.directory / f"call-{self._active:06d}.parquet", data)
            self.body["parsed_bytes"] += len(data)
            call.update(state="parsed", rows=len(frame))
        else:
            call.update(state="failed", error_type=type(error).__name__)
        call["completed_at"] = _now()
        self._active = None
        self._save()

    def finish(self):
        if self.body["state"] == "closed":
            return
        self.body.update(state="closed" if self._active is None else "partial", completed_at=_now())
        self._save()
        os.chmod(self.path, 0o400)

    def receipt(self):
        data = _read(self.path, MAX_MANIFEST_BYTES)
        return dict(
            path=str(self.path),
            sha256=hashlib.sha256(data).hexdigest(),
            state=self.body["state"],
            calls=len(self.body["calls"]),
            pages=len(self.body["pages"]),
            raw_bytes=self.body["raw_bytes"],
        )


class CapturedFundingProxy:
    def __init__(self, proxy: ProxyClient, capture: FundingRestCapture):
        self.proxy, self.capture = proxy, capture

    def funding(self, symbol, start, end):
        self.capture.begin(symbol, start, end)
        try:
            frame = self.proxy.funding(symbol, start, end)
        except BaseException as error:
            self.capture.end(None, error)
            raise
        self.capture.end(frame)
        return frame

    def close(self):
        try:
            self.proxy.close()
        finally:
            self.capture.finish()


class _RecordingTransport(httpx.BaseTransport):
    def __init__(self, capture: FundingRestCapture, inner: httpx.BaseTransport | None):
        self.capture = capture
        self.inner = inner if inner is not None else httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request):
        capture = self.capture
        if capture._active is None or len(capture.body["pages"]) >= MAX_PAGES:
            raise ValueError("funding capture has no admitted page")
        origin = httpx.URL(capture.body["base_url"])
        if (
            request.method != "GET"
            or (request.url.scheme, request.url.host, request.url.port)
            != (origin.scheme, origin.host, origin.port)
            or request.url.path != FUNDING
        ):
            raise ValueError("funding capture permits only the approved funding endpoint")
        call = capture.body["calls"][capture._active]
        params = dict(request.url.params)
        if set(params) - {"symbol", "startTime", "endTime", "limit"}:
            raise ValueError("unexpected funding query fields")
        first, last = _ms_range(utc(call["start"]), utc(call["end"]))
        if (
            params.get("symbol") != call["symbol"]
            or not first <= int(params["startTime"]) <= last
            or int(params["endTime"]) != last
            or not 0 < int(params["limit"]) <= MAX_LIMIT
        ):
            raise ValueError("funding page escaped its declared closed range")
        requested_at = _now()
        response = self.inner.handle_request(request)
        try:
            chunks, size = [], 0
            stream = [response.content] if response.is_stream_consumed else response.iter_raw()
            for chunk in stream:
                size += len(chunk)
                if (
                    size > MAX_PAGE_BYTES
                    or capture.body["raw_bytes"] + capture.body["parsed_bytes"] + size
                    > MAX_CAPTURE_BYTES
                ):
                    raise ValueError("funding response exceeds the bounded capture envelope")
                chunks.append(chunk)
            data = b"".join(chunks)
            headers = list(response.headers.multi_items())
            if len(json.dumps(headers).encode()) > 16384:
                raise ValueError("funding response headers exceed the capture bound")
            status = response.status_code
            extensions = response.extensions
        finally:
            response.close()
        index = len(capture.body["pages"])
        record = dict(
            **_write(capture.directory / f"page-{index:06d}.body", data),
            url=str(request.url),
            requested_at=requested_at,
            captured_at=_now(),
            status=status,
            headers=headers,
        )
        capture.body["pages"].append(record)
        capture.body["raw_bytes"] += len(data)
        call["pages"].append(index)
        capture._save()
        return httpx.Response(status, headers=headers, content=data, extensions=extensions)

    def close(self):
        self.inner.close()


def replay_funding_capture(path: Path, call_index: int) -> pd.DataFrame:
    """Replay one completed call with no network access; verify exact parsed observations."""
    path = _real(path)
    body = json.loads(_read(path, MAX_MANIFEST_BYTES))
    if (
        body.get("schema") != SCHEMA
        or body.get("state") != "closed"
        or body.get("base_url") != POLICY.proxy_url
    ):
        raise ValueError("funding capture is incomplete")
    if (
        len(body["pages"]) > MAX_PAGES
        or len(body["calls"]) > MAX_PAGES
        or sum(page["bytes"] for page in body["pages"]) != body["raw_bytes"]
        or body["raw_bytes"] + body["parsed_bytes"] > MAX_CAPTURE_BYTES
    ):
        raise ValueError("funding replay exceeds the capture envelope")
    if (
        not isinstance(call_index, int)
        or isinstance(call_index, bool)
        or not 0 <= call_index < len(body["calls"])
    ):
        raise ValueError("funding capture call index is invalid")
    call = body["calls"][call_index]
    if call.get("state") != "parsed" or len(body["pages"]) > MAX_PAGES:
        raise ValueError("funding capture call did not complete parsing")

    def held(record, expected_name, limit):
        if record["file"] != expected_name:
            raise ValueError("funding capture filename differs from its page")
        data = _read(path.parent / expected_name, limit)
        if len(data) != record["bytes"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError("funding capture bytes differ from their digest")
        return data

    pages = iter(call["pages"])
    consumed = []

    def handler(request):
        try:
            index = next(pages)
        except StopIteration:
            raise ValueError("funding replay requested an uncaptured page") from None
        if not isinstance(index, int) or not 0 <= index < len(body["pages"]):
            raise ValueError("funding replay page index is invalid")
        record = body["pages"][index]
        if request.method != "GET" or str(request.url) != record["url"]:
            raise ValueError("funding replay query differs from the captured query")
        data = held(record, f"page-{index:06d}.body", MAX_PAGE_BYTES)
        consumed.append(index)
        return httpx.Response(record["status"], headers=record["headers"], content=data)

    with ProxyClient(
        base_url=body["base_url"], transport=httpx.MockTransport(handler), pace_seconds=0
    ) as proxy:
        frame = proxy.funding(call["symbol"], utc(call["start"]), utc(call["end"]))
    if consumed != call["pages"]:
        raise ValueError("funding replay did not consume all captured pages")
    expected = pd.read_parquet(
        io.BytesIO(held(call["parsed"], f"call-{call_index:06d}.parquet", MAX_CAPTURE_BYTES))
    )
    pd.testing.assert_frame_equal(frame, expected, check_exact=True)
    return frame
