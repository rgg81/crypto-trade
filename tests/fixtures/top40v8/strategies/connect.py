"""Fixture strategy (Task 16, R-WORKER-LANDLOCK): tries a TCP connection to the host.

The port is ``PARAMS["port"]``, filled in by the test (which listens on it, on 127.0.0.1).
Every decision tries to connect and raises ``RuntimeError("CONNECT <outcome>")``: the name of the
error that refused it, or ``connected`` when it got through.
"""

from __future__ import annotations

import socket

import t8sdk

PARAMS: dict = {}  # filled in by the test
PORT = PARAMS["port"]


class Connect:
    def decide(self, ctx: t8sdk.WeekContext) -> t8sdk.Book:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=5):
                outcome = "connected"
        except OSError as error:
            outcome = type(error).__name__
        raise RuntimeError(f"CONNECT {outcome}")


def build_strategy() -> Connect:
    return Connect()
