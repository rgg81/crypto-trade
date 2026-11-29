"""Bounded organizer-side Unix services. Participant connections cannot create unbounded threads."""

from __future__ import annotations

import contextlib
import socket
import socketserver
import threading


class BoundedUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, *args, workers=2, **kwargs):
        self._slots = threading.BoundedSemaphore(workers)
        self._guard = threading.Lock()
        self._active = set()
        self.verify_peer = None
        self._short_path = None
        self._linked_path = None
        super().__init__(*args, **kwargs)

    def server_bind(self):
        # AF_UNIX sun_path is bounded (~108 bytes). A deep stage/test directory can exceed it; bind
        # the socket at a short path and symlink the requested path so clients still connect to it.
        address = self.server_address
        if isinstance(address, str) and len(address.encode("utf-8")) > 100:
            import os
            import tempfile

            self._short_path = os.path.join(
                tempfile.gettempdir(), f"t40-relay-{os.getpid()}-{id(self)}.sock"
            )
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._short_path)
            self.server_address = self._short_path
            super().server_bind()
            self._linked_path = address
            with contextlib.suppress(OSError):
                if os.path.lexists(address):
                    os.unlink(address)
                os.symlink(self._short_path, address)
            return
        super().server_bind()

    def server_close(self):
        super().server_close()
        import os

        if self._short_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(self._short_path)
        if self._linked_path is not None:
            with contextlib.suppress(OSError):
                if os.path.islink(self._linked_path):
                    os.unlink(self._linked_path)

    def verify_request(self, request, client_address):
        if self.verify_peer is not None:
            try:
                self.verify_peer(request)
            except Exception:
                return False
        return True

    def process_request(self, request, client_address):
        # A client can consume a response before its handler finishes releasing
        # the slot. Allow that bounded handover without adding a worker or
        # replaying a request whose effect might already be durable.
        if not self._slots.acquire(timeout=0.05):
            self.shutdown_request(request)
            return
        with self._guard:
            self._active.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            raise

    def _release(self, request):
        with self._guard:
            self._active.discard(request)
        self._slots.release()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def close_connections(self):
        with self._guard:
            active = tuple(self._active)
        for connection in active:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                connection.close()

    def handle_error(self, request, client_address):
        # No participant input or provider exception is echoed in organizer tracebacks.
        pass
