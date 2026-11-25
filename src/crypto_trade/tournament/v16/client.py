"""Participant V14 client source. It depends only on the separately exported mailbox ABI."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
from pathlib import Path

from .transport import MAX_MESSAGE, REQUEST_TIMEOUT, _mailbox_request

_TICKER = re.compile(r"^[A-Z0-9]{2,15}(USDT|USDC|BUSD|PERP)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?)?$")
_BASES = frozenset(
    "BTC ETH SOL BNB XRP ADA DOGE AVAX DOT LINK MATIC LTC BCH TRX ATOM ETC XLM "
    "NEAR FIL UNI AAVE SUSHI CRV COMP MKR SNX YFI GRT SAND MANA AXS FTM ALGO VET "
    "ICP THETA EOS ZEC DASH WAVES KSM ONE QTUM ZIL IOTA NEO MTL OCEAN BAND REN "
    "KAVA ROSE CTSI CHZ ENJ BAT STORJ ANKR LRC CVC KNC ZRX OMG".split()
)


def structural_preflight(source):
    """Local mirror of the organizer's blinding rules: name what to remove before evaluating.

    Returns (blocking, advisory). Only the patterns the organizer always refuses block the call;
    a bare base-asset name is advisory because ``ctx.benchmark("BTC", ...)`` is a legal carve-out.
    """
    blocking, advisory = [], []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, str):
                text = value.strip()
                if _DATE.match(text):
                    blocking.append(f"line {node.lineno}: ISO date literal {text!r}")
                elif _TICKER.match(text):
                    blocking.append(f"line {node.lineno}: ticker literal {text!r}")
                elif text in _BASES:
                    advisory.append(
                        f"line {node.lineno}: base-asset literal {text!r} "
                        "(allowed only as a ctx.benchmark name)"
                    )
            elif isinstance(value, int) and not isinstance(value, bool) and value > 10**9:
                blocking.append(f"line {node.lineno}: epoch-like integer {value}")
    return blocking, advisory


def request(operation, **payload):
    address = os.environ.get("T14_HOST_MAILBOX")
    if not address:
        raise ValueError("V14 facilities require the organizer's isolated team mailbox")
    data = json.dumps(dict(operation=operation, **payload), allow_nan=False).encode() + b"\n"
    if len(data) > MAX_MESSAGE:
        raise ValueError("request exceeds the participant protocol envelope")
    response = _mailbox_request(address, data, request_timeout=REQUEST_TIMEOUT)
    if not isinstance(response, dict) or response.get("ok") is not True:
        if not isinstance(response, dict):
            raise RuntimeError("invalid host response")
        code = response.get("error", "host_request_failed")
        reason = response.get("reason")
        # The host may attach an authored reason to the fixed error code. Print it: a refusal
        # the participant cannot act on is a dead end, and a dead end is how rounds are lost.
        raise RuntimeError(f"{code}: {reason}" if isinstance(reason, str) and reason else code)
    return response["result"]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="V14 registered economic and generalization research"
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
    simulate = commands.add_parser(
        "simulate",
        help="replay these exact bytes on the training window before submitting them",
    )
    simulate.add_argument("strategy", type=Path)
    simulate.add_argument("--configuration", type=Path, required=True)
    simulate.add_argument("--out", type=Path)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("identity")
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
        source = args.strategy.read_bytes().decode("utf-8")
        blocking, advisory = structural_preflight(source)
        for item in [*comparators.values(), *robustness]:
            item["source"] = Path(item["source"]).read_bytes().decode("utf-8")
            more_blocking, more_advisory = structural_preflight(item["source"])
            blocking.extend(more_blocking)
            advisory.extend(more_advisory)
        if advisory:
            for finding in dict.fromkeys(advisory):
                print(f"note: {finding}", flush=True)
        if blocking:
            print(
                "REFUSED LOCALLY: the organizer's blinding rules reject this source "
                "before any measurement. Remove these and try again:",
            )
            for finding in dict.fromkeys(blocking):
                print(f"  {finding}")
            return 2
        payload = dict(
            source=source,
            configuration=json.loads(args.configuration.read_text()),
            registration=json.loads(args.registration.read_text()),
            comparators=comparators,
            robustness=robustness,
            question=args.question,
        )
    elif args.command == "simulate":
        source = args.strategy.read_bytes().decode("utf-8")
        blocking, advisory = structural_preflight(source)
        for finding in dict.fromkeys(advisory):
            print(f"note: {finding}", flush=True)
        if blocking:
            print(
                "REFUSED LOCALLY: the organizer's blinding rules reject this source "
                "before any measurement. Remove these and try again:",
            )
            for finding in dict.fromkeys(blocking):
                print(f"  {finding}")
            return 2
        payload = dict(
            source=source,
            configuration=json.loads(args.configuration.read_text()),
        )
    elif args.command == "freeze":
        payload["identity"] = args.identity
    elif args.command == "stop":
        payload["reason"] = args.reason
    result = request(args.command, **payload)
    if args.command in {"evaluate", "simulate"} and args.out:
        # "x" raised FileExistsError on the second evaluation in a round, before the result was
        # printed: the host had already executed and charged the evaluation, and the team lost the
        # only measured feedback it gets. Overwrite instead.
        args.out.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    if args.command == "evaluate" and isinstance(result, dict) and result.get("identity"):
        freeze_result = request("freeze", identity=result["identity"])
        print(json.dumps(freeze_result, indent=2, allow_nan=False))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
