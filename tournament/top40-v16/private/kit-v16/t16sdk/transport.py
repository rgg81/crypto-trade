from __future__ import annotations
import argparse
import contextlib
import errno
import hashlib
import json
import os
import socket
import stat
import time
import uuid
from pathlib import Path
MAX_MESSAGE = 1048576
REQUEST_TIMEOUT = 5460
MAILBOX_QUEUE_SIZE = 4

def _mailbox_directory(name, *, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 63:
            raise ValueError('unsafe host mailbox directory')
        return fd
    except BaseException:
        os.close(fd)
        raise

def _mailbox_response(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_MESSAGE or info.st_mode & 146:
            raise ValueError('unsafe host mailbox response')
        if info.st_nlink != 1:
            raise BlockingIOError(errno.EAGAIN, 'host response publication pending')
        with os.fdopen(fd, 'rb', closefd=False) as reader:
            return reader.read(MAX_MESSAGE + 1)
    finally:
        os.close(fd)

def _mailbox_request(address, data, *, response_schema='top40-v16-mailbox-response-v1', request_timeout=None):
    if not Path(address).is_absolute():
        raise ValueError('host mailbox must be absolute')
    if request_timeout is None:
        request_timeout = REQUEST_TIMEOUT
    if isinstance(request_timeout, bool) or not isinstance(request_timeout, (int, float)) or (not 0 < request_timeout < float('inf')):
        raise ValueError('a finite positive mailbox request timeout is required')
    request_id = uuid.uuid4().hex
    name = request_id + '.json'
    temporary = '.' + request_id + '.' + uuid.uuid4().hex + '.tmp'
    deadline = time.monotonic() + request_timeout
    with contextlib.ExitStack() as stack:
        root = _mailbox_directory(address)
        stack.callback(os.close, root)
        inbox = _mailbox_directory('inbox', parent=root)
        stack.callback(os.close, inbox)
        outbox = _mailbox_directory('outbox', parent=root)
        stack.callback(os.close, outbox)
        with os.scandir(inbox) as entries:
            pending = sum((1 for _, entry in zip(range(MAILBOX_QUEUE_SIZE), entries)))
        if pending >= MAILBOX_QUEUE_SIZE:
            raise RuntimeError('host_mailbox_busy')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 384, dir_fd=inbox)
        try:
            with os.fdopen(fd, 'wb') as writer:
                writer.write(data)
                writer.flush()
                os.fsync(writer.fileno())
            os.rename(temporary, name, src_dir_fd=inbox, dst_dir_fd=inbox)
            os.fsync(inbox)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=inbox)
        while time.monotonic() < deadline:
            try:
                response = _mailbox_response(outbox, name)
            except (FileNotFoundError, BlockingIOError):
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
                continue
            if len(response) > MAX_MESSAGE or not response.endswith(b'\n'):
                raise ValueError('invalid host feedback frame')
            frame = json.loads(response)
            if not isinstance(frame, dict) or (set(frame) != {'schema', 'request_id', 'request_sha256', 'response'} or frame['schema'] != response_schema or frame['request_id'] != request_id or (frame['request_sha256'] != hashlib.sha256(data).hexdigest())):
                raise ValueError('host response does not bind this request')
            return frame['response']
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=inbox)
        raise TimeoutError('host_mailbox_timeout')
