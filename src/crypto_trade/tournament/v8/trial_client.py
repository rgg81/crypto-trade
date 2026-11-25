"""Portable client for the organizer's official evaluation ledger; no host authority ships."""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import secrets
import select
import socket
import stat
import time
from pathlib import Path

from crypto_trade.tournament.v8 import ledger

# Production uses a read-only bound directory of FIFOs: native commands need
# no socket syscall or network permission. Explicit Unix endpoints remain
# supported by isolated organizer tests; a failed transport is never retried.
SOCKET = "/work/lane/.t8-trials"
MAX_MESSAGE = 512 * 1024
FIFO_REQUEST = "request.fifo"
FIFO_REPLY = "reply.fifo"
FIFO_LOCK = "lock"


def _fifo_exchange(body: bytes) -> bytes:
    endpoint = Path(SOCKET)
    nonce = secrets.token_hex(16)
    request = (
        b"\n"
        + json.dumps({"id": nonce, "request": json.loads(body)}, allow_nan=False).encode()
        + b"\n"
    )
    if len(request) > MAX_MESSAGE:
        raise ledger.LedgerError("official trial request is oversized")
    deadline = time.monotonic() + 30
    opened = []

    def open_checked(name, flags, kind):
        fd = os.open(endpoint / name, flags | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        opened.append(fd)
        if not kind(os.fstat(fd).st_mode):
            raise ledger.LedgerError("official trial endpoint has an invalid type")
        return fd

    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise ledger.LedgerError("official trial service timed out")
        return value

    try:
        lock = open_checked(FIFO_LOCK, os.O_RDONLY, stat.S_ISREG)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.01, remaining()))
        reply = open_checked(FIFO_REPLY, os.O_RDONLY, stat.S_ISFIFO)
        drained = 0
        while True:
            try:
                stale = os.read(reply, 65536)
            except BlockingIOError:
                break
            if not stale:
                break
            drained += len(stale)
            if drained > MAX_MESSAGE:
                raise ledger.LedgerError("official trial endpoint has excessive stale data")
        outgoing = open_checked(FIFO_REQUEST, os.O_WRONLY, stat.S_ISFIFO)
        pending = memoryview(request)
        while pending:
            _, ready, _ = select.select([], [outgoing], [], remaining())
            if ready:
                try:
                    pending = pending[os.write(outgoing, pending) :]
                except BlockingIOError:
                    pass
        buffer = b""
        while True:
            ready, _, _ = select.select([reply], [], [], remaining())
            if not ready:
                continue
            try:
                chunk = os.read(reply, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                time.sleep(min(0.01, remaining()))
                continue
            buffer += chunk
            if len(buffer) > MAX_MESSAGE:
                raise ledger.LedgerError("official trial response is oversized")
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeError):
                    continue  # a truncated prior caller's reply; each fresh frame starts with LF
                if isinstance(value, dict) and value.get("id") == nonce:
                    return line + b"\n"
    finally:
        for fd in reversed(opened):
            os.close(fd)


class RemoteLedger(ledger.Ledger):
    def _call(self, action: str, **values):
        body = json.dumps({"action": action, **values}, allow_nan=False).encode() + b"\n"
        if len(body) > MAX_MESSAGE:
            raise ledger.LedgerError("official trial request is oversized")
        kind = os.lstat(SOCKET).st_mode
        if stat.S_ISDIR(kind):
            raw = _fifo_exchange(body)
        elif stat.S_ISSOCK(kind):
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(30)
                connection.connect(SOCKET)
                connection.sendall(body)
                with connection.makefile("rb") as handle:
                    raw = handle.readline(MAX_MESSAGE + 1)
        else:
            raise ledger.LedgerError(
                "official trial endpoint is neither a FIFO directory nor a socket"
            )
        if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
            raise ledger.LedgerError("incomplete official trial response")
        reply = json.loads(raw)
        if reply.get("ok") is not True:
            raise ledger.LedgerError("official trial service refused this request")
        return reply["value"]

    def read(self):
        records, after = [], 0
        while True:
            page = self._call("read", after=after)
            added = [ledger.LedgerRecord(**r) for r in page["records"]]
            records.extend(added)
            if not page["more"]:
                return records
            if not added or added[-1].sequence <= after:
                raise ledger.LedgerError("ledger pagination did not advance")
            after = added[-1].sequence

    def verify(self):
        return ledger.LedgerSummary(**self._call("verify"))

    def check(self, ticket):
        if not isinstance(ticket, ledger.LedgerTicket):
            return False
        return self._call("check", ticket=dataclasses.asdict(ticket)) is True

    def begin_source(self, source: bytes, **values):
        result = self._call("begin", source=source.decode("utf-8"), values=values)
        minting = ledger._MINTING.set(True)
        try:
            ticket = ledger.LedgerTicket(**result)
        finally:
            ledger._MINTING.reset(minting)
        if not self.check(ticket):
            raise ledger.LedgerError("host trial ticket is absent from the read-only ledger")
        return ticket

    def begin(self, **values):
        raise ledger.LedgerError("official evaluations must provide the exact source bytes")

    def end(self, ticket, *, status, metrics):
        result = self._call(
            "end", ticket=dataclasses.asdict(ticket), status=status, metrics=metrics
        )
        return ledger.LedgerRecord(**result)

    def note(self, text):
        return ledger.LedgerRecord(**self._call("note", text=text))
