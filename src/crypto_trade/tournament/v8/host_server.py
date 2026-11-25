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
        super().__init__(*args, **kwargs)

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
