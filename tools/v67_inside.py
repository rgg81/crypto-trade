"""Run a program whose only way out is the socket /work/gate.sock, offered on a local port."""

import socket
import socketserver
import subprocess
import sys
import threading

SOCKET, PORT = "/work/gate.sock", 3128


def copy(source, target):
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


class Door(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as out:
            out.connect(SOCKET)
            threading.Thread(target=copy, args=(out, self.request), daemon=True).start()
            copy(self.request, out)


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = allow_reuse_address = True


if __name__ == "__main__":
    server = Server(("127.0.0.1", PORT), Door)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sys.exit(subprocess.run(sys.argv[1:]).returncode)
