"""Organizer-owned official trial tickets. Beginnings are fsynced before data can be evaluated.

The service fixes the kit, policy and IS mount, retains exact source bytes and owns the ledger.
Metrics sent back by the team are labelled self-reported; final scores are independently rerun.
Exploratory bypasses remain possible and the resulting trial count is a lower bound.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import select
import socketserver
import tempfile
import threading
import time
from pathlib import Path

from crypto_trade.tournament.v8 import ledger
from crypto_trade.tournament.v8.host_server import BoundedUnixServer
from crypto_trade.tournament.v8.trial_client import FIFO_LOCK, FIFO_REPLY, FIFO_REQUEST, MAX_MESSAGE


class TrialService:
    def __init__(
        self,
        path: Path,
        ledger_path: Path,
        *,
        kit_sha: str,
        policy_sha: str,
        mount_id: str,
        deadline,
        max_source: int,
        max_trials: int = 2000,
        max_retained_bytes: int = 512 * 1024 * 1024,
        max_ledger_bytes: int = 32 * 1024 * 1024,
        workers: int = 2,
        requests_per_second: float = 4.0,
        request_quota: int = 32000,
        byte_quota: int = 256 * 1024 * 1024,
        transport: str = "unix",
    ):
        self.path, self.ledger_path = Path(path), Path(ledger_path)
        self.identity = {"kit_sha": kit_sha, "policy_sha": policy_sha, "mount_id": mount_id}
        self.deadline, self.max_source = deadline, max_source
        self.ledger = ledger.Ledger(ledger_path)
        self.sources = ledger_path.parent / "trial-sources"
        self.sources.mkdir(mode=0o700, exist_ok=True)
        self.closed = False
        self._operation = threading.Lock()
        self._stop_guard = threading.Lock()
        self._stopped = False
        self.max_trials = max_trials
        self.max_retained_bytes = max_retained_bytes
        self.max_ledger_bytes = max_ledger_bytes
        self.requests_per_second = requests_per_second
        self.request_quota, self.byte_quota = request_quota, byte_quota
        self._tokens, self._rate_at = 8.0, time.monotonic()
        self._requests, self._bytes, self.rejected = 0, 0, 0
        self._wire_bytes, self._wire_frames = 0, 0
        self._wire_exhausted = False
        if transport not in ("unix", "fifo"):
            raise ValueError("unknown official trial transport")
        self.transport = transport
        if self.path.exists() or self.path.is_symlink():
            raise ledger.LedgerError("trial service never reuses an active endpoint")
        if transport == "fifo":
            self.path.mkdir(mode=0o700)
            os.mkfifo(self.path / FIFO_REQUEST, 0o600)
            os.mkfifo(self.path / FIFO_REPLY, 0o600)
            fd = os.open(self.path / FIFO_LOCK, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
            os.close(fd)
            self._fifo = os.open(self.path / FIFO_REQUEST, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
            self.thread = threading.Thread(target=self._serve_fifo, daemon=True)
            self.server = None
            return
        service = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                try:
                    raw = self.rfile.readline(MAX_MESSAGE + 1)
                    if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
                        raise ValueError("incomplete request")
                    value = service.dispatch(json.loads(raw))
                    response = {"ok": True, "value": value}
                except Exception:
                    response = {"ok": False}
                with contextlib.suppress(OSError):
                    self.wfile.write(json.dumps(response, allow_nan=False).encode() + b"\n")

        class Server(BoundedUnixServer):
            pass

        self.server = Server(str(path), Handler, workers=workers)
        self.path.chmod(0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        with self._stop_guard:
            if self._stopped:
                return
            self.closed = True
            # A begin may be waiting for the ledger's process lock. Do not let
            # a caller witness the final ledger until that mutation has ended.
            # Any queued dispatch observes closed before touching the ledger.
            with self._operation:
                pass
            if self.transport == "fifo":
                if self.thread.is_alive():
                    self.thread.join(timeout=3)
                if self.thread.is_alive():
                    raise ledger.LedgerError("trial dispatcher did not stop")
                os.close(self._fifo)
                for name in (FIFO_REQUEST, FIFO_REPLY, FIFO_LOCK):
                    (self.path / name).unlink(missing_ok=True)
                self.path.rmdir()
                self._stopped = True
                return
            self.server.close_connections()
            if self.thread.is_alive():
                self.server.shutdown()
                self.thread.join(timeout=5)
            if self.thread.is_alive():
                raise ledger.LedgerError("trial dispatcher did not stop")
            self.server.server_close()
            self.path.unlink(missing_ok=True)
            self._stopped = True

    def _serve_fifo(self):
        """One bounded dispatcher; the host ledger and retained sources stay outside the bind."""
        buffer, discarding, begun = b"", False, None
        wire_tokens, wire_at = 8.0, time.monotonic()
        while not self.closed:
            ready, _, _ = select.select([self._fifo], [], [], 0.1)
            if begun is not None and time.monotonic() - begun > 2:
                buffer, discarding, begun = b"", True, None
            if not ready:
                continue
            try:
                chunk = os.read(self._fifo, 65536)
            except BlockingIOError:
                continue  # another reader may drain a ready FIFO before this read
            if not chunk:
                continue
            self._wire_bytes += len(chunk)
            if self._wire_bytes > self.byte_quota:
                self._wire_exhausted = True
                self.rejected += 1
                return
            if begun is None:
                begun = time.monotonic()
            # Split once per bounded chunk, including empty delimiters. Repeated
            # splitting of the remainder makes a blank-line flood quadratic.
            lines = (buffer + chunk).split(b"\n")
            buffer = lines.pop()
            if lines:
                begun = time.monotonic() if buffer else None
            for line in lines:
                if self.closed:
                    break
                self._wire_frames += 1
                if self._wire_frames > self.request_quota:
                    self._wire_exhausted = True
                    self.rejected += 1
                    return
                if discarding:
                    discarding = False
                    continue
                if len(line) > MAX_MESSAGE:
                    self.rejected += 1
                    continue
                if not line:
                    continue
                # Malformed frames also consume wire capacity, before JSON decoding.
                now = time.monotonic()
                wire_tokens = min(8.0, wire_tokens + (now - wire_at) * self.requests_per_second)
                wire_at = now
                if wire_tokens < 1:
                    self.rejected += 1
                    time.sleep(0.25)
                    continue
                wire_tokens -= 1
                nonce = None
                try:
                    message = json.loads(line)
                    ident = message["id"]
                    if (
                        not isinstance(ident, str)
                        or len(ident) != 32
                        or any(c not in "0123456789abcdef" for c in ident)
                    ):
                        raise ValueError("invalid request identity")
                    nonce = ident
                    value = self.dispatch(message["request"])
                    response = {"id": nonce, "ok": True, "value": value}
                except Exception:
                    # All participant-controlled decoding and dispatch errors
                    # are contained to this frame, including recursion/type errors.
                    self.rejected += 1
                    response = {"id": nonce, "ok": False}
                raw = b"\n" + json.dumps(response, allow_nan=False).encode() + b"\n"
                if len(raw) > MAX_MESSAGE:
                    raw = json.dumps({"id": nonce, "ok": False}).encode() + b"\n"
                # A dead caller leaves its committed begin orphaned. No retry can
                # mint another begin on its behalf, and writes never block shutdown.
                try:
                    fd = os.open(self.path / FIFO_REPLY, os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    continue
                try:
                    pending, limit = memoryview(raw), time.monotonic() + 2
                    while pending and not self.closed and time.monotonic() < limit:
                        _, writable, _ = select.select([], [fd], [], 0.1)
                        if writable:
                            try:
                                pending = pending[os.write(fd, pending) :]
                            except BlockingIOError:
                                continue
                except OSError:
                    pass
                finally:
                    os.close(fd)
            if len(buffer) > MAX_MESSAGE:
                buffer, discarding, begun = b"", True, None
                self.rejected += 1

    def dispatch(self, request):
        with self._operation:
            now = time.monotonic()
            self._tokens = min(8.0, self._tokens + (now - self._rate_at) * self.requests_per_second)
            self._rate_at = now
            size = len(json.dumps(request, allow_nan=False).encode())
            if (
                self._tokens < 1
                or self._requests >= self.request_quota
                or self._bytes + size > self.byte_quota
            ):
                self.rejected += 1
                raise ledger.LedgerError("trial service request or byte quota reached")
            self._tokens -= 1
            self._requests += 1
            self._bytes += size
            value = self._dispatch(request)
            self._bytes += len(json.dumps(value, allow_nan=False).encode())
            return value

    def _dispatch(self, request):
        if self.closed or self._wire_exhausted or time.time() >= self.deadline():
            raise ledger.LedgerError("trial service has no active team budget")
        if not isinstance(request, dict):
            raise ValueError("request must be an object")
        action = request.get("action")
        if action in ("begin", "end", "note") and self.ledger_path.exists():
            if self.ledger_path.stat().st_size + MAX_MESSAGE > self.max_ledger_bytes:
                raise ledger.LedgerError("official ledger quota reached")
        if action == "read":
            after = request.get("after", 0)
            if type(after) is not int or after < 0:
                raise ValueError("invalid ledger page")
            values = [dataclasses.asdict(r) for r in self.ledger.read() if r.sequence > after]
            page, size = [], 0
            for value in values:
                added = len(json.dumps(value))
                if size + added > MAX_MESSAGE // 2:
                    break
                page.append(value)
                size += added
            return {"records": page, "more": len(page) < len(values)}
        if action == "verify":
            return dataclasses.asdict(self.ledger.verify())
        if action == "check":
            minting = ledger._MINTING.set(True)
            try:
                return self.ledger.check(ledger.LedgerTicket(**request["ticket"]))
            finally:
                ledger._MINTING.reset(minting)
        if action == "begin":
            values, source_text = request["values"], request["source"]
            if not isinstance(source_text, str):
                raise ValueError("source must be UTF-8 text")
            source = source_text.encode("utf-8")
            if (
                not isinstance(values, dict)
                or len(source) > self.max_source
                or hashlib.sha256(source).hexdigest() != values.get("candidate_sha")
                or any(values.get(k) != v for k, v in self.identity.items())
            ):
                raise ledger.LedgerError("source or pinned trial identity differs")
            if values.get("window") not in ("IS", *(f"IS fold {n}" for n in range(1, 7))):
                raise ledger.LedgerError("the service authorizes only the IS window")
            if self.ledger.verify().evaluations >= self.max_trials:
                raise ledger.LedgerError("official trial quota reached")
            files = list(self.sources.iterdir())
            target = self.sources / values["candidate_sha"]
            additional = 0 if target.exists() else len(source)
            if sum(p.stat().st_size for p in files) + additional > self.max_retained_bytes:
                raise ledger.LedgerError("retained source quota reached")
            if target.exists():
                if target.is_symlink() or target.read_bytes() != source:
                    raise ledger.LedgerError("retained source identity changed")
            else:
                fd, temporary = tempfile.mkstemp(prefix=".source-", dir=self.sources)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(source)
                        handle.flush()
                        os.fchmod(handle.fileno(), 0o400)
                        os.fsync(handle.fileno())
                    os.link(temporary, target, follow_symlinks=False)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            fd = os.open(self.sources, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            # A crash may retain an unused source; it can never mint a ticket without its bytes.
            ticket = self.ledger.begin(**values)
            return dataclasses.asdict(ticket)
        if action == "end":
            minting = ledger._MINTING.set(True)
            try:
                ticket = ledger.LedgerTicket(**request["ticket"])
            finally:
                ledger._MINTING.reset(minting)
            result = self.ledger.end(ticket, status=request["status"], metrics=request["metrics"])
            return dataclasses.asdict(result)
        if action == "note":
            return dataclasses.asdict(self.ledger.note(request["text"]))
        raise ValueError("unknown official trial operation")
