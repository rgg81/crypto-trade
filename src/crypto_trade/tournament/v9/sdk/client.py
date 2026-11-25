"""Participant CLI. The evaluation engine, raw development data and ledger are host-only."""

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

MAX_MESSAGE = 1_048_576
REQUEST_TIMEOUT = 1800
MAILBOX_QUEUE_SIZE = 4


def preregistration_schema():
    """The neutral wire contract; values name each team's own declared controls."""
    parameter = {
        "type": "string",
        "pattern": r"^[A-Za-z][A-Za-z0-9_]{0,31}(?:\.[A-Za-z][A-Za-z0-9_]{0,31}){0,3}$",
    }
    value = {
        "description": (
            "A bounded configuration value: finite scalar control, short named string, "
            "small list or object; host configuration limits also apply."
        )
    }

    def rule(field, specification):
        return dict(
            type="object",
            additionalProperties=False,
            required=["parameter", field],
            properties={"parameter": parameter, field: specification},
        )

    discrete = rule("value", value)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "V9 preregistration contract",
        "type": "object",
        "additionalProperties": False,
        "required": ["hypothesis", "falsifier", "robustness", "ablations"],
        "properties": {
            "hypothesis": dict(type="string", minLength=1, maxLength=4096),
            "falsifier": dict(type="string", minLength=1, maxLength=4096),
            "robustness": dict(
                type="array",
                minItems=4,
                maxItems=4,
                uniqueItems=True,
                items={
                    "oneOf": [rule("relative", dict(type="number", enum=[-0.2, 0.2])), discrete]
                },
            ),
            "ablations": dict(
                type="array", minItems=2, maxItems=2, uniqueItems=True, items=discrete
            ),
        },
    }


def _mailbox_directory(name, *, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe host mailbox directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _mailbox_response(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_size > MAX_MESSAGE
            or info.st_mode & 0o222
        ):
            raise ValueError("unsafe host mailbox response")
        if info.st_nlink != 1:
            # Host no-replace publication briefly links its immutable temporary inode.
            raise BlockingIOError(errno.EAGAIN, "host response publication pending")
        with os.fdopen(fd, "rb", closefd=False) as reader:
            return reader.read(MAX_MESSAGE + 1)
    finally:
        os.close(fd)


def _mailbox_request(
    address,
    data,
    *,
    response_schema="top40-v9-mailbox-response-v1",
    request_timeout=None,
):
    if not Path(address).is_absolute():
        raise ValueError("host mailbox must be absolute")
    if request_timeout is None:
        request_timeout = REQUEST_TIMEOUT
    if (
        isinstance(request_timeout, bool)
        or not isinstance(request_timeout, (int, float))
        or not 0 < request_timeout < float("inf")
    ):
        raise ValueError("a finite positive mailbox request timeout is required")
    request_id = uuid.uuid4().hex
    name = request_id + ".json"
    temporary = "." + request_id + "." + uuid.uuid4().hex + ".tmp"
    deadline = time.monotonic() + request_timeout
    with contextlib.ExitStack() as stack:
        root = _mailbox_directory(address)
        stack.callback(os.close, root)
        inbox = _mailbox_directory("inbox", parent=root)
        stack.callback(os.close, inbox)
        outbox = _mailbox_directory("outbox", parent=root)
        stack.callback(os.close, outbox)
        with os.scandir(inbox) as entries:
            pending = sum(1 for _, entry in zip(range(MAILBOX_QUEUE_SIZE), entries))
        if pending >= MAILBOX_QUEUE_SIZE:
            raise RuntimeError("host_mailbox_busy")
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=inbox,
        )
        try:
            with os.fdopen(fd, "wb") as writer:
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
            if len(response) > MAX_MESSAGE or not response.endswith(b"\n"):
                raise ValueError("invalid host feedback frame")
            frame = json.loads(response)
            if not isinstance(frame, dict) or (
                set(frame) != {"schema", "request_id", "request_sha256", "response"}
                or frame["schema"] != response_schema
                or frame["request_id"] != request_id
                or frame["request_sha256"] != hashlib.sha256(data).hexdigest()
            ):
                raise ValueError("host response does not bind this request")
            return frame["response"]
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=inbox)
        raise TimeoutError("host_mailbox_timeout")


def request(operation, **payload):
    data = json.dumps(dict(operation=operation, **payload), allow_nan=False).encode() + b"\n"
    if len(data) > MAX_MESSAGE:
        raise ValueError("request exceeds the participant protocol envelope")
    mailbox = os.environ.get("T9_HOST_MAILBOX")
    if mailbox:
        result = _mailbox_request(mailbox, data)
    else:
        # Compatibility for organizer-only socket clients. Native sessions always set mailbox.
        address = os.environ.get("T9_HOST_SOCKET", "/run/t9/host.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(REQUEST_TIMEOUT)
            connection.connect(address)
            connection.sendall(data)
            with connection.makefile("rb") as stream:
                response = stream.readline(MAX_MESSAGE + 1)
        if not response.endswith(b"\n") or len(response) > MAX_MESSAGE:
            raise ValueError("invalid host feedback frame")
        result = json.loads(response)
    if not isinstance(result, dict):
        raise ValueError("invalid host feedback object")
    if not result.get("ok"):
        raise RuntimeError(result.get("error", "host_request_failed"))
    return result["result"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Top-40 V9 strategy research facilities")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("budget")
    handoff = commands.add_parser("handoff")
    handoff.add_argument("role", choices=("researcher", "engineer"))
    handoff.add_argument("message")
    init = commands.add_parser("init")
    init.add_argument("path", type=Path)
    prereg = commands.add_parser(
        "preregister",
        description=(
            "Submit exactly hypothesis, falsifier, robustness and ablations. Successful standard "
            "contract validation includes automatic approval; the frozen active-source audit "
            "is separate. Describe the fitting plan in declaration text and configuration, "
            "not an extra JSON key."
        ),
    )
    prereg.add_argument("specification", type=Path, nargs="?")
    prereg.add_argument(
        "--schema",
        action="store_true",
        help="print the exact structural JSON contract without contacting the host",
    )
    validate = commands.add_parser("validate")
    validate.add_argument("strategy", type=Path)
    validate.add_argument("--configuration", type=Path)
    evaluate = commands.add_parser("evaluate")
    evaluate.add_argument("strategy", type=Path)
    evaluate.add_argument("--configuration", type=Path, required=True)
    evaluate.add_argument("--kind", choices=("baseline", "main"), default="main")
    evaluate.add_argument("--out", type=Path)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("identity")
    compare = commands.add_parser("compare")
    compare.add_argument("reports", type=Path, nargs=2)
    args = parser.parse_args(argv)
    if args.command == "preregister":
        if args.schema:
            if args.specification is not None:
                parser.error("--schema takes no specification file")
            print(json.dumps(preregistration_schema(), indent=2))
            return 0
        if args.specification is None:
            parser.error("preregister requires a specification file or --schema")
    if args.command == "init":
        source = """from t9sdk import Book

class Strategy:
    def decide(self, ctx):
        # Implement your registered economic mechanism using ctx and t9sdk facilities.
        return Book(())

def build_strategy(configuration):
    return Strategy()
"""
        with args.path.open("x") as stream:
            stream.write(source)
        print(str(args.path))
        return 0
    if args.command == "compare":
        reports = [json.loads(path.read_text()) for path in args.reports]
        print(
            json.dumps(
                [
                    {
                        key: value.get(key)
                        for key in ("identity", "status", "qualification", "scenarios")
                    }
                    for value in reports
                ],
                indent=2,
            )
        )
        return 0
    payload = {}
    if args.command in ("validate", "evaluate"):
        payload["source"] = args.strategy.read_text()
    if args.command == "validate" and args.configuration:
        payload["configuration"] = json.loads(args.configuration.read_text())
    if args.command == "evaluate":
        payload.update(configuration=json.loads(args.configuration.read_text()), kind=args.kind)
    if args.command == "preregister":
        payload["specification"] = json.loads(args.specification.read_text())
    if args.command == "handoff":
        payload.update(role=args.role, message=args.message)
    if args.command == "freeze":
        payload["identity"] = args.identity
    if args.command == "evaluate":
        validation = request(
            "validate", source=payload["source"], configuration=payload["configuration"]
        )
        if (
            validation.get("source_valid") is not True
            or validation.get("interface_check") != "passed"
        ):
            print(json.dumps(validation, indent=2))
            return 1
    result = request(args.command, **payload)
    if args.command == "evaluate" and args.out:
        args.out.write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
    return int(
        args.command == "validate"
        and (result.get("source_valid") is not True or result.get("interface_check") != "passed")
    )


if __name__ == "__main__":
    raise SystemExit(main())
