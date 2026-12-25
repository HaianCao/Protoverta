"""Answer the HTTP requests of one gateway session.

:class:`GatewaySession` holds what the requests of a session share.
:class:`GatewayHandler` reads a request, has it prepared by
:mod:`protoverta.gateway_request`, sends it and relays the answer or the failure.
"""

from __future__ import annotations

import contextlib
import io
import json
import secrets
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler
from typing import Any, cast
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .adaptation import RequestAdapter
from .admission import AdmissionStorageError, SharedAdmission
from .capabilities import provider_prefix
from .core import Protocol
from .failures import FailurePhase, gateway_failure
from .gateway_config import GatewayConfig
from .gateway_request import PreparedRequest
from .harness_controls import guard_codex_closed_resume
from .json_wire import encode_json
from .model_snapshot import ModelMetadataUnavailable
from .observability import Observer, Outcome, RequestTrace
from .resources import (
    DeadlineExceeded,
    DeadlineInput,
    RequestBudget,
    StreamLimitError,
)
from .retry import RetryState, useful_to_client
from .sse import SSEEvent
from .streaming import (
    UnsupportedReasoningError,
    UnsupportedStreamFeatureError,
)
from .transport import DeadlineHTTPHandler, DeadlineHTTPSHandler

STREAM_HEARTBEAT_INTERVAL = 15.0
# Local clients send the request line and headers immediately.
REQUEST_HEADER_TIMEOUT = 15.0
# A handler releases its request slot just after the client has read the last
# byte, so a client that sends its next request immediately can race the
# release. Wait this long for a slot before answering 503.
REQUEST_SLOT_GRACE_SECONDS = 0.5

_COUNT_PATHS = {
    "/v1/messages/count_tokens": Protocol.MESSAGES,
    "/v1/responses/input_tokens": Protocol.RESPONSES,
}
_COMPACT_PATH = "/v1/responses/compact"
_PATHS = {
    **_COUNT_PATHS,
    _COMPACT_PATH: Protocol.RESPONSES,
    "/v1/chat/completions": Protocol.CHAT,
    "/v1/messages": Protocol.MESSAGES,
    "/v1/responses": Protocol.RESPONSES,
}
_DO_NOT_RETRY = {"x-should-retry": "false"}
_FORWARDED_HEADERS = frozenset({"retry-after", "x-should-retry", "request-id", "x-request-id", "x-accel-buffering"})
_STATUS_OUTCOMES: dict[int, Outcome] = {
    400: "invalid_request",
    401: "authentication",
    404: "not_found",
    408: "timeout",
    411: "invalid_request",
    413: "invalid_request",
    422: "invalid_request",
    504: "timeout",
}
#: Error codes that are trace outcomes of the same name.
_CODE_OUTCOMES = frozenset(
    {
        "unsupported_feature",
        "unsupported_reasoning",
        "policy_refusal",
        "truncated_output",
        "invalid_stream",
        "invalid_response",
        "stream_limit",
        "upstream_transport",
    }
)


def _classify_stream_failure(exc: BaseException, feature: str | None) -> tuple[str, Outcome]:
    """Failure code and trace outcome for a stream that broke mid-response (first match wins)."""
    if feature in {"refusal", "content_filter"}:
        return "policy_refusal", "policy_refusal"
    if isinstance(exc, UnsupportedReasoningError):
        return "unsupported_reasoning", "unsupported_reasoning"
    if isinstance(exc, UnsupportedStreamFeatureError):
        return "unsupported_feature", "unsupported_feature"
    if isinstance(exc, DeadlineExceeded):
        return exc.kind, "timeout"
    if isinstance(exc, TimeoutError):
        return "upstream_timeout", "timeout"
    if isinstance(exc, StreamLimitError):
        return "stream_limit", "stream_limit"
    return "invalid_stream", "invalid_stream"


def half_close_and_drain(connection: socket.socket, *, limit: int) -> None:
    """Finish a reply sent before the request was read, so close() does not reset.

    Closing a socket with unread request bytes makes Windows send RST, which
    can discard the reply the client has not read yet.
    """
    try:
        connection.shutdown(socket.SHUT_WR)
        deadline = time.monotonic() + 1
        drained = 0
        while drained < limit and (remaining := deadline - time.monotonic()) > 0:
            connection.settimeout(remaining)
            chunk = connection.recv(65536)
            if not chunk:
                break
            drained += len(chunk)
    except OSError:
        pass


class _RedirectBlocker(HTTPRedirectHandler):
    def redirect_request(self, request: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _output_truncated(result: Mapping[str, Any], protocol: Protocol) -> bool:
    """Whether a complete answer stopped at the output limit."""
    if protocol == Protocol.CHAT:
        choices = result.get("choices")
        return isinstance(choices, list) and any(
            isinstance(choice, dict) and choice.get("finish_reason") == "length" for choice in choices
        )
    if protocol == Protocol.MESSAGES:
        return result.get("stop_reason") == "max_tokens"
    details = result.get("incomplete_details")
    return (
        result.get("status") == "incomplete"
        and isinstance(details, dict)
        and details.get("reason") == "max_output_tokens"
    )


def _guard_resume_event(event: SSEEvent) -> None:
    # The lifecycle validator already accepted any trailing [DONE] marker; it
    # is not JSON and carries no tool call.
    if event.data != "[DONE]":
        guard_codex_closed_resume(json.loads(event.data), streaming=True)


class GatewaySession:
    """The configuration and state every request of one gateway shares."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        upstream_open: Callable[..., Any] | None = None,
        observer: Observer | None = None,
    ) -> None:
        self.config = config
        self.observer = observer
        self.count_open = upstream_open
        self.open_upstream = (
            upstream_open or build_opener(_RedirectBlocker(), DeadlineHTTPHandler(), DeadlineHTTPSHandler()).open
        )
        self.identity_salt = secrets.token_bytes(32)
        self.route_id = secrets.token_hex(16)
        self.slots = threading.BoundedSemaphore(config.max_concurrent_requests)
        policy = config.retry_policy
        self.retry_policy = policy if policy is not None and policy.enabled else None
        self.retry_state = RetryState()
        self.empty_answers: deque[bytes] = deque(maxlen=64)
        self.adapter = RequestAdapter(config.upstream_protocol, config.retry_log) if config.adapt_requests else None
        self.shared_admission = (
            SharedAdmission(
                config.shared_admission_db,
                provider_prefix(config.upstream_base_url) + "\0" + config.upstream_api_key,
                requests=config.shared_requests,
                window=config.shared_window,
                concurrency=config.shared_concurrency,
                lease=config.total_timeout + config.timeout + 5,
            )
            if config.shared_admission_db is not None
            else None
        )

    def release_admission(self, lease: str | None) -> None:
        if self.shared_admission is not None and lease is not None:
            # A crashed or busy writer cannot retain a lease beyond its lifetime.
            with contextlib.suppress(AdmissionStorageError):
                self.shared_admission.release(lease)


class _TokenLeases:
    """The token reservations of one request, one for each attempt."""

    def __init__(self, session: GatewaySession, prepared: PreparedRequest) -> None:
        self.open_upstream = session.open_upstream
        self.quota = prepared.token_quota
        self.amount = prepared.token_amount
        self.reserved: list[str] = []
        self.answered: str | None = None

    def open(self, request: Request, *, timeout: float) -> Any:
        """Send an attempt after reserving its tokens."""
        if self.quota is None:
            return self.open_upstream(request, timeout=timeout)
        lease = self.quota.reserve(self.amount)
        self.reserved.append(lease)
        response = self.open_upstream(request, timeout=timeout)
        self.answered = lease
        return response

    def settle(self, trace: RequestTrace) -> None:
        """Replace the reservation of a successful attempt by its real usage."""
        complete = trace.outcome in ("success", "truncated_output")
        for lease in self.reserved:
            used = (trace.input_tokens, trace.output_tokens) if complete and lease == self.answered else (None, None)
            # A crash or storage failure retains a finite conservative lease.
            if self.quota is not None:
                with contextlib.suppress(AdmissionStorageError):
                    self.quota.reconcile(lease, *used)


class GatewayHandler(BaseHTTPRequestHandler):
    """One client connection; :func:`protoverta.server.make_handler` binds the session."""

    server_version = f"Protoverta/{__version__}"
    session: GatewaySession
    connection_limit: int
    _budget: RequestBudget
    _deadline_input: DeadlineInput
    _trace: RequestTrace
    #: The API the client speaks, which decides the shape of errors.
    _protocol: Protocol
    _request_path: str | None = None
    _context_headers: Mapping[str, str] = {}
    _response_started = False
    _body_read = False

    @classmethod
    def release_storage(cls) -> None:
        # Shared admission keeps its SQLite connection between requests; the
        # server closes it so the database file is not left open.
        if cls.session.shared_admission is not None:
            cls.session.shared_admission.close()

    # -- Connection ----------------------------------------------------------

    def setup(self) -> None:
        super().setup()
        self._budget = RequestBudget(
            self.session.config.timeout, self.session.config.total_timeout, self.session.config.progress_timeout
        )
        register = getattr(self.server, "register_request_budget", None)
        if register is not None:
            register(self.connection, self._budget)
        self.rfile.close()
        self._deadline_input = DeadlineInput(
            self.connection.makefile("rb", buffering=0),
            self.connection,
            self._budget,
            header_deadline=self._budget.clock() + min(REQUEST_HEADER_TIMEOUT, self.session.config.timeout),
        )
        self.rfile = io.BufferedReader(self._deadline_input)

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        if parsed:
            # Headers are complete; the body follows the request budget.
            self._deadline_input.header_deadline = None
        return parsed

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionError:
            # Early request-line/header disconnects have no POST trace yet.
            return

    def log_message(self, format: str, *args: object) -> None:
        """Avoid logging paths, request bodies, or credentials by default."""

    # -- Replies -------------------------------------------------------------

    def send_response(self, code: int, message: str | None = None) -> None:
        self._response_started = True
        super().send_response(code, message)

    def _internal_error(self) -> None:
        """Answer an unexpected gateway fault instead of resetting the client.

        Without a response the CLI sees a dropped connection and resends the
        same request. Once a response has started, closing the connection is
        the only signal that cannot corrupt it.
        """
        self.close_connection = True
        if self._response_started:
            return
        # An OSError means the client is gone; there is nobody to answer.
        with contextlib.suppress(OSError):
            self._error(
                500,
                "Protoverta internal error; the request was not completed.",
                code="internal_error",
                headers=_DO_NOT_RETRY,
            )
        self._trace.outcome = "internal_error"

    def _json(self, status: int, payload: Mapping[str, Any], headers: Any = None) -> None:
        self._raw_json(status, encode_json(payload), headers)

    def _error(
        self,
        status: int,
        message: str,
        *,
        code: str | None = None,
        phase: FailurePhase | None = None,
        feature: str | None = None,
        headers: Any = None,
        outcome: Outcome | None = None,
    ) -> None:
        """Send an error; ``outcome`` is for the trace where the status does not tell it."""
        config = self.session.config
        if feature in {"refusal", "content_filter"} and code in {None, "unsupported_feature", "policy_refusal"}:
            code = "policy_refusal"
        self._trace.outcome = (
            cast(Outcome, code) if code in _CODE_OUTCOMES else _STATUS_OUTCOMES.get(status, "upstream_http")
        )
        self._trace.phase = phase
        self._trace.feature = feature
        failure = gateway_failure(
            status,
            message,
            code=code,
            phase=phase,
            feature=feature,
            path=self._request_path,
            secrets=(config.upstream_api_key, config.inbound_token),
        )
        self._json(failure.status, failure.payload(self._protocol), headers)
        if outcome is not None:
            self._trace.outcome = outcome

    def _forward_headers(self, headers: Any) -> None:
        for name, value in headers.items() if headers else []:
            lower = name.lower()
            allowed = lower in _FORWARDED_HEADERS or lower.startswith("anthropic-ratelimit-")
            if self.session.retry_policy is not None and not useful_to_client(lower, str(value)):
                continue
            if allowed and "\r" not in str(value) and "\n" not in str(value):
                self.send_header(name, value)

    def _raw_json(self, status: int, raw: bytes, headers: Any = None) -> None:
        self.connection.settimeout(self._budget.remaining() if status < 400 else min(self.session.config.timeout, 1))
        self._trace.status = status
        if status < 400:
            if self._trace.outcome != "truncated_output":
                self._trace.outcome = "success"
        elif self._trace.outcome == "internal_error":
            self._trace.outcome = "upstream_http"
        self.send_response(status)
        self.send_header("X-Protoverta-Request-ID", self._trace.request_id)
        if self._trace.outcome == "truncated_output":
            self.send_header("X-Protoverta-Finish-Category", "truncated_output")
        for name, value in getattr(self, "_context_headers", {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._forward_headers(headers)
        self.end_headers()
        self.wfile.write(raw)
        self._trace.mark_first_payload()

    # -- Requests ------------------------------------------------------------

    def _begin(self, protocol: Protocol, trace: RequestTrace) -> None:
        self._protocol = protocol
        self._trace = trace
        self._request_path = None
        self._context_headers = {}
        self._response_started = self._body_read = False

    def _correlate(self) -> None:
        self._trace.correlation(
            self.headers.get("X-Protoverta-Agent-ID"),
            self.headers.get("X-Protoverta-Chain-ID"),
            self.session.identity_salt,
        )

    def _matches_token(self, value: str | None) -> bool:
        return (
            value is not None and value.isascii() and secrets.compare_digest(value, self.session.config.inbound_token)
        )

    def _acquire_slot(self, message: str) -> bool:
        if self.session.slots.acquire(timeout=REQUEST_SLOT_GRACE_SECONDS):
            return True
        self._error(503, message, phase="admission", headers={"Retry-After": "1"}, outcome="capacity")
        return False

    def do_GET(self) -> None:
        messages = bool(self.headers.get("anthropic-version"))
        self._begin(
            Protocol.MESSAGES if messages else Protocol.CHAT,
            RequestTrace("models", self.session.config.upstream_protocol.value),
        )
        acquired = False
        try:
            try:
                target = urlsplit(self.path)
            except ValueError:
                self._error(400, "invalid catalog request target", phase="request")
                return
            self._request_path = target.path
            if target.path != "/v1/models":
                self._error(404, "unsupported endpoint", phase="request")
                return
            # Claude Code 2.1.248+ sends both Authorization and x-api-key on
            # model discovery when both resolve (an apiKeyHelper value arrives
            # in both). Every credential supplied must match.
            tokens = self.headers.get_all("Authorization", [])
            api_keys = self.headers.get_all("x-api-key", [])
            supplied = [token[7:] if token.startswith("Bearer ") else None for token in tokens] + list(api_keys)
            if (
                len(tokens) > 1
                or len(api_keys) > 1
                or not supplied
                or not all(self._matches_token(value) for value in supplied)
            ):
                self._error(401, "unauthorized", phase="request")
                return
            self._correlate()
            acquired = self._acquire_slot("Local gateway request capacity reached.")
            if acquired:
                self._send_models(target.query, messages=messages)
        except (ConnectionError, TimeoutError):
            self._trace.outcome = "client_disconnected"
        except Exception:  # noqa: BLE001 - last-resort answer for an unexpected fault
            self._internal_error()
        finally:
            if acquired:
                self.session.slots.release()
            self._trace.emit(self.session.observer)

    def _send_models(self, query: str, *, messages: bool) -> None:
        snapshot = self.session.config.model_snapshot
        if snapshot is None:
            self._error(404, "No session model snapshot configured.", phase="preflight")
            return
        try:
            payload = snapshot.page(
                query,
                default_format="messages" if messages else "normalized",
                messages_api_version=self.headers.get("anthropic-version", "2023-06-01"),
            )
        except ModelMetadataUnavailable as exc:
            self._error(422, str(exc), code="unsupported_feature", phase="preflight", headers=_DO_NOT_RETRY)
            return
        except ValueError as exc:
            self._error(400, str(exc), phase="request")
            return
        self._trace.phase = "response"
        self._json(200, payload)
