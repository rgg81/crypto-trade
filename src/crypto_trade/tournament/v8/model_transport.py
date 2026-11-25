"""Jail-local HTTP to Unix transport; no host credential is ever present here.

This file is copied and hash-pinned with the CLI. The organizer relay admits only this
segment's established transport PID; tool processes cannot use the Unix socket directly.
"""

from __future__ import annotations

import contextlib
import http.client
import http.server
import socket

SOCKET_PATH = "/opt/t8/model.sock"
PORT = 19408
MODEL_READ_TIMEOUT = 1800


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(MODEL_READ_TIMEOUT)
        self.sock.connect(SOCKET_PATH)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/responses" or not 0 < length <= 32 * 1024 * 1024:
                self.send_error(400)
                return
            raw = self.rfile.read(length)
            with contextlib.closing(
                UnixConnection("localhost", timeout=MODEL_READ_TIMEOUT)
            ) as connection:
                connection.request(
                    "POST",
                    self.path,
                    body=raw,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": self.headers.get("Authorization", ""),
                    },
                )
                response = connection.getresponse()
                self.send_response(response.status)
                self.send_header(
                    "Content-Type", response.getheader("Content-Type", "text/event-stream")
                )
                self.send_header("Connection", "close")
                self.end_headers()
                while chunk := response.read1(64 * 1024):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                self.close_connection = True
        except (OSError, ValueError, http.client.HTTPException):
            self.close_connection = True


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    # Establish the trusted peer before the CLI can execute any resumed or fresh model work.
    with contextlib.closing(UnixConnection("localhost", timeout=10)) as connection:
        connection.request("GET", "/ready")
        if connection.getresponse().status != 204:
            raise RuntimeError("transport registration refused")
    # A private pipe to the jail wrapper signals readiness before the CLI starts.
    print("T8-TRANSPORT-READY", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
