"""Participant V13 client source. It depends only on the separately exported mailbox ABI."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .transport import MAX_MESSAGE, REQUEST_TIMEOUT, _mailbox_request


def request(operation, **payload):
    address = os.environ.get("T13_HOST_MAILBOX")
    if not address:
        raise ValueError("V13 facilities require the organizer's isolated team mailbox")
    data = json.dumps(dict(operation=operation, **payload), allow_nan=False).encode() + b"\n"
    if len(data) > MAX_MESSAGE:
        raise ValueError("request exceeds the participant protocol envelope")
    response = _mailbox_request(address, data, request_timeout=REQUEST_TIMEOUT)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise RuntimeError(
            response.get("error", "host_request_failed")
            if isinstance(response, dict)
            else "invalid host response"
        )
    return response["result"]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="V13 registered economic and generalization research"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("budget")
    prereg = commands.add_parser("preregister")
    prereg.add_argument("registration", type=Path, nargs="?")
    prereg.add_argument("--schema", action="store_true")
    evaluate = commands.add_parser("evaluate")
    evaluate.add_argument("strategy", type=Path)
    evaluate.add_argument("--configuration", type=Path, required=True)
    evaluate.add_argument("--registration", type=Path, required=True)
    evaluate.add_argument("--comparators", type=Path, required=True)
    evaluate.add_argument("--robustness", type=Path, required=True)
    evaluate.add_argument("--question", required=True)
    evaluate.add_argument("--out", type=Path)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("identity")
    handoff = commands.add_parser("handoff")
    handoff.add_argument("role", choices=("researcher", "engineer"))
    handoff.add_argument("message")
    stop = commands.add_parser("stop")
    stop.add_argument("reason")
    args = parser.parse_args(argv)
    payload = {}
    if args.command == "preregister":
        if args.schema:
            if args.registration is not None:
                parser.error("--schema takes no registration file")
            print((Path(__file__).resolve().parent.parent / "docs/REGISTRATION.json").read_text())
            return 0
        if args.registration is None:
            parser.error("preregister requires a registration file or --schema")
        payload["registration"] = json.loads(args.registration.read_text())
    elif args.command == "evaluate":
        comparators = json.loads(args.comparators.read_text())
        robustness = json.loads(args.robustness.read_text())
        for item in [*comparators.values(), *robustness]:
            item["source"] = Path(item["source"]).read_bytes().decode("utf-8")
        payload = dict(
            source=args.strategy.read_bytes().decode("utf-8"),
            configuration=json.loads(args.configuration.read_text()),
            registration=json.loads(args.registration.read_text()),
            comparators=comparators,
            robustness=robustness,
            question=args.question,
        )
    elif args.command == "freeze":
        payload["identity"] = args.identity
    elif args.command == "handoff":
        payload = dict(role=args.role, message=args.message)
    elif args.command == "stop":
        payload["reason"] = args.reason
    result = request(args.command, **payload)
    if args.command == "evaluate" and args.out:
        with args.out.open("x") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
