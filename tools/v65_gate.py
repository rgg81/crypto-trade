"""The only way out of a team's jail: a connection to the model's address, and to nothing else.

The jail has no network. Inside it, this file runs the agent and offers it a local proxy. The proxy
hands every connection to a socket file that the organizer's side answers with ``Gate``. ``Gate``
refuses every address but one, so a team cannot fetch prices from the hidden dates.
"""

import socket
import socketserver
import subprocess
import sys
import threading

INSIDE = "/work/gate.sock"
PORT = 3128


def _copy(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _join(one, other):
    back = threading.Thread(target=_copy, args=(other, one), daemon=True)
    back.start()
    _copy(one, other)
    back.join()


class _Outside(socketserver.StreamRequestHandler):
    def handle(self):
        request = self.rfile.readline(4096).decode("latin-1").split()
        while self.rfile.readline(4096) not in (b"\r\n", b"\n", b""):
            pass
        if request[:2] != ["CONNECT", self.server.allowed]:
            self.server.refused.append(" ".join(request[:2]))
            self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        host, port = self.server.allowed.rsplit(":", 1)
        with socket.create_connection((host, int(port)), 60) as remote:
            remote.settimeout(None)
            try:
                self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            except ConnectionError:
                return  # the agent hung up first
            _join(self.connection, remote)


class Gate(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The organizer's side. ``allowed`` is ``host:port``; ``refused`` lists every other attempt."""

    daemon_threads = True

    def __init__(self, path, allowed):
        self.allowed, self.refused = allowed, []
        super().__init__(str(path), _Outside)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class _Inside(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as out:
            out.connect(INSIDE)
            _join(self.request, out)


class _Proxy(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = allow_reuse_address = True


if __name__ == "__main__":
    proxy = _Proxy(("127.0.0.1", PORT), _Inside)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    sys.exit(subprocess.run(sys.argv[1:]).returncode)
