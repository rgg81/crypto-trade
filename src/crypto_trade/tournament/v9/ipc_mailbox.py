"""Filesystem feedback IPC with an untrusted inbox and host-owned durable snapshots.

Only ``public`` is mounted into a team jail. Its root and outbox are read-only; a
separate nested bind makes only the inbox writable. Processing, accepted bytes and
the exclusive server lock remain outside every participant mount.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import os
import queue
import re
import stat
import threading
import time
import uuid
from pathlib import Path

from .artifacts import canonical
from .budgets import BudgetExceeded
from .host import MAX_MESSAGE, TeamDispatcher

MAILBOX_TARGET = "/work/lane/.t9-host"
RESPONSE_SCHEMA = "top40-v9-mailbox-response-v1"
QUEUE_SIZE = 4
WORKERS = 2
SCAN_BATCH = 32
MAX_RESPONSE_FILES = 32_008
MAX_RESPONSE_BYTES = 256 * 1024 * 1024
_REQUEST = re.compile(r"([0-9a-f]{32})\.json\Z")
_TEMPORARY = re.compile(r"\.[0-9a-f]{32}\.[0-9a-f]{32}\.tmp\Z")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class MailboxError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class MailboxEndpoint:
    stage: Path
    namespace: str = "t9"

    def __post_init__(self):
        if self.namespace not in (
            "t9",
            "t10",
            "t11",
            "t12",
            "t13",
            "t14",
            "t16",
            "t27",
            "t36",
        ):
            raise MailboxError("unsupported mailbox namespace")

    @property
    def target(self):
        return f"/work/lane/.{self.namespace}-host"

    @property
    def host_root(self):
        return self.stage / "feedback"

    @property
    def root(self):
        return self.host_root / "public"

    @property
    def inbox(self):
        return self.root / "inbox"

    @property
    def outbox(self):
        return self.root / "outbox"

    @property
    def binds(self):
        from .jail import Bind

        return (
            Bind(self.root, self.target, False),
            Bind(self.outbox, self.target + "/outbox", False),
            Bind(self.inbox, self.target + "/inbox", True),
        )


def _check_directory(fd):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise MailboxError("mailbox directories must be private and owned by the organizer")


def _directory(parent, name, *, create=False):
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        _check_directory(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _real_path(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise MailboxError("mailbox roots must be absolute real paths")
    return path


def _nonempty(directory):
    with os.scandir(directory) as entries:
        return next(entries, None) is not None


def prepare_mailbox(stage, *, stage_root=None, namespace="t9"):
    """Create only a canonical endpoint inside one existing, private V9 stage."""
    from . import jail

    if namespace in ("t10", "t11", "t12", "t13") and stage_root is None:
        raise MailboxError(f"V{namespace[1:]} mailbox requires an explicit stage root")
    root, stage = (
        _real_path(stage_root if stage_root is not None else jail.STAGE_ROOT),
        _real_path(stage),
    )
    if stage.parent != root or stage.name in jail.SHARED_STAGE_DIRS:
        raise MailboxError("a mailbox belongs to one direct V9 team stage")
    endpoint = MailboxEndpoint(stage, namespace=namespace)
    with contextlib.ExitStack() as stack:
        stage_fd = os.open(stage, _DIR_FLAGS)
        stack.callback(os.close, stage_fd)
        _check_directory(stage_fd)
        feedback = _directory(stage_fd, "feedback", create=True)
        stack.callback(os.close, feedback)
        public = _directory(feedback, "public", create=True)
        stack.callback(os.close, public)
        for parent, names in (
            (public, ("inbox", "outbox")),
            (feedback, ("processing", "accepted")),
        ):
            for name in names:
                fd = _directory(parent, name, create=True)
                stack.callback(os.close, fd)
        lane = _directory(stage_fd, "lane")
        stack.callback(os.close, lane)
        target = _directory(lane, f".{namespace}-host", create=True)
        stack.callback(os.close, target)
        if _nonempty(target):
            raise MailboxError("the mailbox mount target must be an empty real directory")
    return endpoint


def _regular_bytes(directory, name):
    """Never block on a FIFO or follow a symlink; copy a bounded regular inode once."""
    fd = os.open(name, _READ_FLAGS, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or before.st_size > MAX_MESSAGE
        ):
            raise MailboxError("invalid mailbox request inode")
        chunks, remaining = [], MAX_MESSAGE + 1
        while remaining:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        after = os.fstat(fd)
        identity = lambda info: (  # noqa: E731
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        data = b"".join(chunks)
        if identity(before) != identity(after) or len(data) != before.st_size:
            raise MailboxError("mailbox request changed while copied")
        return data
    finally:
        os.close(fd)


def _write_new(directory, name, data, *, mode=0o400):
    """Publish with no replacement, using only pinned directory descriptors."""
    temporary = "." + uuid.uuid4().hex + ".tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=directory,
    )
    try:
        with os.fdopen(fd, "wb") as writer:
            writer.write(data)
            writer.flush()
            os.fchmod(writer.fileno(), mode)
            os.fsync(writer.fileno())
        os.link(
            temporary,
            name,
            src_dir_fd=directory,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
        os.fsync(directory)
    finally:
        os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)


class MailboxServer:
    """Two workers, four queued claims, durable deduplication, explicit parked shutdown.

    If an evaluation is still active at stop, its bounded worker retains all pinned
    descriptors and the exclusive endpoint lock. The coordinator can then stop its
    research ledger, allowing normal evaluation cancellation. No new server can
    reuse that endpoint until the parked workers actually finish.
    """

    def __init__(self, endpoint, service, team, *, workers=WORKERS, dispatcher=TeamDispatcher):
        if workers != WORKERS:
            raise MailboxError("mailbox worker bound is fixed at two")
        checked = prepare_mailbox(
            endpoint.stage,
            **(
                dict(stage_root=endpoint.stage.parent, namespace=endpoint.namespace)
                if endpoint.namespace in ("t10", "t11", "t12", "t13", "t14", "t16", "t27", "t36")
                else {}
            ),
        )
        if checked != endpoint:
            raise MailboxError("noncanonical mailbox endpoint")
        self.endpoint, self.team = endpoint, team
        self.dispatcher = dispatcher(service, team)
        self._fds, self._threads = {}, []
        self._queue = queue.Queue(QUEUE_SIZE)
        self._stop = threading.Event()
        self._lifecycle = threading.Lock()
        self._close_lock = threading.Lock()
        self._started = self._closed = self._parked = False
        self._active = 0
        self.incidents = 0
        self._response_files = self._response_bytes = self._response_reserved = 0
        self.spool_full = False
        try:
            self._fds["host"] = os.open(endpoint.host_root, _DIR_FLAGS)
            _check_directory(self._fds["host"])
            for name in ("processing", "accepted", "public"):
                self._fds[name] = _directory(self._fds["host"], name)
            for name in ("inbox", "outbox"):
                self._fds[name] = _directory(self._fds["public"], name)
            lock = os.open(
                "server.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=self._fds["host"],
            )
            self._fds["lock"] = lock
            info = os.fstat(lock)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise MailboxError("invalid mailbox server lock")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise MailboxError("mailbox endpoint still has a live or parked owner") from exc
            if _nonempty(self._fds["processing"]) or _nonempty(self._fds["inbox"]):
                raise MailboxError("stale mailbox claims require organizer reconciliation")
            with os.scandir(self._fds["outbox"]) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if (
                        not _REQUEST.fullmatch(entry.name)
                        or not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.getuid()
                        or info.st_nlink != 1
                        or info.st_mode & 0o222
                        or info.st_size > MAX_MESSAGE
                    ):
                        raise MailboxError("unsafe retained mailbox response")
                    self._response_files += 1
                    self._response_bytes += info.st_size
                    if (
                        self._response_files > MAX_RESPONSE_FILES
                        or self._response_bytes > MAX_RESPONSE_BYTES
                    ):
                        raise MailboxError("retained mailbox responses exceeded spool bounds")
        except BaseException:
            self._close()
            raise

    @property
    def status(self):
        return dict(
            state="drained" if self._closed else "parked" if self._parked else "running",
            active=self._active,
            queued=self._queue.qsize(),
            incidents=self.incidents,
            spool_full=self.spool_full,
        )

    def start(self):
        with self._lifecycle:
            if self._closed or self._started:
                raise MailboxError("mailbox server cannot be restarted")
            self._started = True
            for number in range(WORKERS):
                thread = threading.Thread(
                    target=self._worker, name=f"t9-mailbox-{number}", daemon=True
                )
                self._threads.append(thread)
                thread.start()
            self._scanner = threading.Thread(
                target=self._scan, name="t9-mailbox-inbox", daemon=True
            )
            self._scanner.start()
        return self

    def _scan(self):
        try:
            self._scan_loop()
        except Exception:
            self.incidents += 1
            self._stop.set()

    def _scan_loop(self):
        while not self._stop.is_set():
            if not self._queue.full():
                with os.scandir(self._fds["inbox"]) as entries:
                    for number, entry in enumerate(entries):
                        if number >= SCAN_BATCH or self._stop.is_set() or self._queue.full():
                            break
                        if _TEMPORARY.fullmatch(entry.name):
                            continue
                        with self._lifecycle:
                            if self._stop.is_set():
                                break
                            claim = uuid.uuid4().hex
                            try:
                                os.rename(
                                    entry.name,
                                    claim,
                                    src_dir_fd=self._fds["inbox"],
                                    dst_dir_fd=self._fds["processing"],
                                )
                            except FileNotFoundError:
                                continue
                            self._queue.put_nowait((entry.name, claim))
            self._stop.wait(0.02)

    def _admit(self, size):
        with self._lifecycle:
            if self._stop.is_set():
                raise BudgetExceeded("mailbox stopping")
            self.dispatcher.admit(size)

    def _snapshot(self, request_id, data):
        # Existing responses and accepted identities never authorize a new execution.
        for directory in ("outbox", "accepted"):
            name = request_id + (".json" if directory == "outbox" else ".request")
            try:
                os.stat(name, dir_fd=self._fds[directory], follow_symlinks=False)
            except FileNotFoundError:
                continue
            return False
        try:
            _write_new(self._fds["accepted"], request_id + ".request", data)
        except FileExistsError:
            return False
        return True

    def _process(self, name, claim):
        match = _REQUEST.fullmatch(name)
        data, invalid, size = b"", not bool(match), 0
        try:
            info = os.stat(claim, dir_fd=self._fds["processing"], follow_symlinks=False)
            size = max(0, info.st_size)
            data = _regular_bytes(self._fds["processing"], claim)
        except (OSError, MailboxError):
            invalid = True
        request_id = match[1] if match else None
        reserved = False
        if request_id:
            with self._lifecycle:
                if (
                    self._response_files + self._response_reserved >= MAX_RESPONSE_FILES
                    or self._response_bytes + (self._response_reserved + 1) * MAX_MESSAGE
                    > MAX_RESPONSE_BYTES
                ):
                    self.spool_full = True
                    return  # Never execute an operation whose response cannot be retained.
                self._response_reserved += 1
                reserved = True
        try:
            response = self.dispatcher.dispatch(
                data,
                size=size,
                invalid=invalid,
                admission=self._admit,
                before_decode=(lambda: self._snapshot(request_id, data)) if request_id else None,
            )
            if request_id and response is not None:
                frame = (
                    canonical(
                        dict(
                            schema=f"top40-v{self.endpoint.namespace[1:]}-mailbox-response-v1"
                            if self.endpoint.namespace in ("t10", "t11", "t12", "t13", "t14", "t16", "t27", "t36")
                            else RESPONSE_SCHEMA,
                            request_id=request_id,
                            request_sha256=hashlib.sha256(data).hexdigest(),
                            response=response,
                        )
                    )
                    + b"\n"
                )
                if len(frame) > MAX_MESSAGE:
                    raise MailboxError("mailbox response exceeded its bound")
                try:
                    _write_new(self._fds["outbox"], request_id + ".json", frame)
                except FileExistsError:
                    pass
                else:
                    with self._lifecycle:
                        self._response_files += 1
                        self._response_bytes += len(frame)
        finally:
            if reserved:
                with self._lifecycle:
                    self._response_reserved -= 1

    def _worker(self):
        while not self._stop.is_set() or not self._queue.empty():
            try:
                name, claim = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            self._active += 1
            try:
                self._process(name, claim)
            except Exception:
                # No exception, path or strategy trace enters participant feedback.
                self.incidents += 1
            finally:
                try:
                    os.unlink(claim, dir_fd=self._fds["processing"])
                except IsADirectoryError:
                    self._return_tree(claim)
                except FileNotFoundError:
                    pass
                self._active -= 1
                self._queue.task_done()

    def _return_tree(self, claim):
        # A hostile directory may contain an arbitrarily large tree. Never walk it or
        # accumulate it in organizer storage. Stop admission and return only this bounded
        # claim to the untrusted inbox; a later startup requires explicit reconciliation.
        with self._lifecycle:
            self._stop.set()
        try:
            os.rename(
                claim,
                "rejected-" + claim,
                src_dir_fd=self._fds["processing"],
                dst_dir_fd=self._fds["inbox"],
            )
            os.fsync(self._fds["inbox"])
            os.fsync(self._fds["processing"])
        except OSError:
            self.incidents += 1  # Retained bounded claim also makes restart fail closed.

    def _close(self):
        with self._close_lock:
            if not self._closed:
                for fd in reversed(tuple(self._fds.values())):
                    os.close(fd)
                self._fds.clear()
                self._closed = True

    def _finish(self):
        self._scanner.join()
        for thread in self._threads:
            thread.join()
        self._close()

    def stop(self, *, timeout=1.0):
        with self._lifecycle:
            if self._closed or self._parked:
                return self.status
            self._stop.set()
        if not self._started:
            self._close()
            return self.status
        deadline = time.monotonic() + timeout
        self._scanner.join(max(0, deadline - time.monotonic()))
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))
        with self._lifecycle:
            if any(thread.is_alive() for thread in self._threads) or self._scanner.is_alive():
                self._parked = True
                threading.Thread(target=self._finish, name="t9-mailbox-drain", daemon=True).start()
            else:
                self._close()
        return self.status
