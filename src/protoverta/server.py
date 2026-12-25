"""The local HTTP gateway: a loopback server around :mod:`protoverta.gateway_handler`."""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .gateway_config import GatewayConfig
from .gateway_handler import REQUEST_SLOT_GRACE_SECONDS, GatewayHandler, GatewaySession, half_close_and_drain
from .observability import Observer
from .resources import RequestBudget

__all__ = ["GatewayConfig", "GatewayHTTPServer", "gateway_session", "make_handler", "serve"]

_CAPACITY_RESPONSE = b"".join(
    line + b"\r\n"
    for line in (
        b"HTTP/1.1 503 Service Unavailable",
        b"Retry-After: 1",
        b"Content-Length: 0",
        b"Connection: close",
        b"",
    )
)


def make_handler(
    config: GatewayConfig, *, upstream_open: Callable[..., Any] | None = None, observer: Observer | None = None
) -> type[BaseHTTPRequestHandler]:
    """Build the HTTP request handler class for ``config``.

    ``upstream_open`` replaces the HTTPS opener (tests inject scripted
    upstreams); ``observer`` receives one payload-free ``RequestObservation``
    per request.
    """
    session = GatewaySession(config, upstream_open=upstream_open, observer=observer)
    return type("Handler", (GatewayHandler,), {"session": session, "connection_limit": config.max_concurrent_requests})


class GatewayHTTPServer(ThreadingHTTPServer):
    """Bound accepted handler threads, including clients not yet authenticated."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: Any) -> None:
        self._connections = threading.BoundedSemaphore(handler.connection_limit)
        # A small limit of its own for answers sent when the server is full; beyond it, connections
        # are closed.
        self._rejections = threading.BoundedSemaphore(8)
        self._active_clients: set[socket.socket] = set()
        self._request_budgets: dict[socket.socket, RequestBudget] = {}
        self._clients_changed = threading.Condition()
        self._closing = False
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._connections.acquire(blocking=False):
            # Off the accept loop: wait briefly for a slot (a handler frees it
            # just after its client saw the connection close, so an immediate
            # reconnect races the release), else tell the client to retry
            # instead of resetting the connection.
            if self._rejections.acquire(blocking=False):
                threading.Thread(
                    target=self._admit_or_reject,
                    args=(request, client_address),
                    name="protoverta-capacity-reply",
                    daemon=True,
                ).start()
            else:
                self.shutdown_request(request)
            return
        self._admit(request, client_address)

    def _admit_or_reject(self, request: socket.socket, client_address: Any) -> None:
        if not self._connections.acquire(timeout=REQUEST_SLOT_GRACE_SECONDS):
            self._reject_over_capacity(request)
            return
        self._rejections.release()
        try:
            self._admit(request, client_address)
        except Exception:  # noqa: BLE001 - same contract as socketserver's handler threads
            self.handle_error(request, client_address)
            self.shutdown_request(request)

    def _admit(self, request: socket.socket, client_address: Any) -> None:
        """Serve a request whose connection slot is already held."""
        with self._clients_changed:
            closing = self._closing
            if not closing:
                self._active_clients.add(request)
        if closing:
            self._connections.release()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._client_finished(request)
            raise

    def _reject_over_capacity(self, request: socket.socket) -> None:
        try:
            request.settimeout(1)
            request.sendall(_CAPACITY_RESPONSE)
            half_close_and_drain(request, limit=65536)
        except OSError:
            pass
        finally:
            try:
                request.close()
            finally:
                self._rejections.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Never print tracebacks: the gateway shares the terminal with the CLI.

        Handlers answer their own faults (500 ``internal_error``); anything left
        is a connection-level failure with no client to report to.
        """

    def _client_finished(self, request: socket.socket) -> None:
        self._connections.release()
        with self._clients_changed:
            self._active_clients.discard(request)
            self._request_budgets.pop(request, None)
            self._clients_changed.notify_all()

    def register_request_budget(self, request: socket.socket, budget: RequestBudget) -> None:
        with self._clients_changed:
            closing = self._closing
            if not closing:
                self._request_budgets[request] = budget
        if closing:
            budget.cancel()

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._client_finished(request)

    def server_close(self) -> None:
        with self._clients_changed:
            self._closing = True
            clients = tuple(self._active_clients)
            budgets = tuple(self._request_budgets.values())
        super().server_close()
        for budget in budgets:
            budget.cancel()
        for client in clients:
            try:
                # Budgets were cancelled first; stop only this server's clients.
                # Handlers still own and close their buffered readers/writers.
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                client.close()
        with self._clients_changed:
            # One time limit for all of them together. DNS lookups and injected transports cannot be
            # interrupted.
            self._clients_changed.wait_for(lambda: not self._active_clients, timeout=2)
        release_storage = getattr(self.RequestHandlerClass, "release_storage", None)
        if release_storage is not None:
            release_storage()


def serve(
    config: GatewayConfig, host: str = "127.0.0.1", port: int = 0, *, observer: Observer | None = None
) -> ThreadingHTTPServer:
    """Create a gateway server bound to ``127.0.0.1`` (port 0 picks a free port).

    Call ``serve_forever()`` on the result and ``server_close()`` when done;
    :func:`gateway_session` does both for one CLI session.
    """
    if host != "127.0.0.1":
        raise ValueError("this version only binds to 127.0.0.1")
    server = GatewayHTTPServer((host, port), make_handler(config, observer=observer))
    server.daemon_threads = True
    return server


@contextmanager
def gateway_session(config: GatewayConfig, *, observer: Observer | None = None) -> Iterator[str]:
    """Serve one CLI session on loopback and always release its listener."""
    server = serve(config, observer=observer)
    thread = threading.Thread(target=server.serve_forever, name="protoverta-gateway", daemon=True)
    try:
        thread.start()
    except BaseException:
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        raise
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
