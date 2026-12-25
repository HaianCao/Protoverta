"""Local HTTP gateway for completed JSON and capability-gated SSE requests."""

from __future__ import annotations

import io
import json
import secrets
import socket
import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import SplitResult, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .adaptation import RequestAdapter
from .admission import (
    AdmissionDenied,
    AdmissionPolicyError,
    AdmissionStorageError,
    SharedAdmission,
)
from .capabilities import provider_prefix
from .core import (
    Protocol,
)
from .error_classes import prompt_too_long
from .failures import FailurePhase, gateway_failure
from .gateway_config import GatewayConfig
from .gateway_handler import (
    REQUEST_HEADER_TIMEOUT,
    REQUEST_SLOT_GRACE_SECONDS,
    STREAM_HEARTBEAT_INTERVAL,
    GatewayHandler,
    GatewaySession,
    half_close_and_drain,
)
from .json_wire import encode_json
from .lenient_stream import LenientDecoder
from .model_snapshot import ModelMetadataUnavailable
from .namespaces import NamespaceMap
from .observability import Observer, Outcome, RequestTrace
from .resources import (
    ClientDisconnected,
    DeadlineExceeded,
    DeadlineInput,
    RequestBudget,
    StreamLimitError,
)
from .retry import RetryState, useful_to_client
from .sse import SSEEvent, encode_sse
from .stream_pipe import StreamTranscoder, StreamValidator
from .stream_writer import StreamHeartbeatWriter
from .streaming import (
    DeltaTransform,
    EmptyAnswerError,
    StreamError,
    UnsupportedReasoningError,
    UnsupportedStreamFeatureError,
    UpstreamReportedError,
)
from .tool_names import ToolNameMap
from .tool_policy import BoundToolPolicy, ToolPolicyViolation
from .tool_search import ClientToolSearchMap
from .transport import DeadlineHTTPHandler, DeadlineHTTPSHandler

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


_PATHS = {
    "/v1/responses/compact": Protocol.RESPONSES,
    "/v1/messages/count_tokens": Protocol.MESSAGES,
    "/v1/responses/input_tokens": Protocol.RESPONSES,
    "/v1/chat/completions": Protocol.CHAT,
    "/v1/messages": Protocol.MESSAGES,
    "/v1/responses": Protocol.RESPONSES,
}


@dataclass(slots=True)
class _PreparedRequest:
    """One POST after decoding and conversion, ready to send upstream."""

    outbound: dict[str, Any]
    data: bytes
    streaming: bool
    compact: bool
    response_request: dict[str, Any]
    tool_name_map: ToolNameMap | None
    namespace_map: NamespaceMap | None
    search_map: ClientToolSearchMap | None
    tool_policy: BoundToolPolicy | None
    text_logprobs: bool
    token_quota: Any
    token_amount: int | None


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


class _RedirectBlocker(HTTPRedirectHandler):
    def redirect_request(self, request: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _old_make_handler(
    config: GatewayConfig, *, upstream_open: Callable[..., Any] | None = None, observer: Observer | None = None
) -> type[BaseHTTPRequestHandler]:
    """Build the HTTP request handler class for ``config``.

    ``upstream_open`` replaces the HTTPS opener (tests inject scripted
    upstreams); ``observer`` receives one payload-free ``RequestObservation``
    per request.
    """
    model_identity_salt = secrets.token_bytes(32)
    opener = build_opener(_RedirectBlocker(), DeadlineHTTPHandler(), DeadlineHTTPSHandler())
    open_upstream = upstream_open or opener.open
    admission = threading.BoundedSemaphore(config.max_concurrent_requests)
    route_session_id = secrets.token_hex(16)
    retry_policy = config.retry_policy if config.retry_policy is not None and config.retry_policy.enabled else None
    retry_state = RetryState()
    empty_answers: deque[bytes] = deque(maxlen=64)
    adapter = RequestAdapter(config.upstream_protocol, config.retry_log) if config.adapt_requests else None
    shared_admission = (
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

    class Handler(BaseHTTPRequestHandler):
        server_version = f"Protoverta/{__version__}"
        connection_limit = config.max_concurrent_requests
        _trace: RequestTrace
        _budget: RequestBudget
        _deadline_input: DeadlineInput
        _context_headers: dict[str, str]
        _request_path: str | None
        _response_started: bool

        @staticmethod
        def release_storage() -> None:
            # Shared admission keeps its SQLite connection between requests;
            # the server closes it so the database file is not left open.
            if shared_admission is not None:
                shared_admission.close()

        def setup(self) -> None:
            super().setup()
            self._budget = RequestBudget(config.timeout, config.total_timeout, config.progress_timeout)
            register = getattr(self.server, "register_request_budget", None)
            if register is not None:
                register(self.connection, self._budget)
            self.rfile.close()
            self._deadline_input = DeadlineInput(
                self.connection.makefile("rb", buffering=0),
                self.connection,
                self._budget,
                header_deadline=self._budget.clock() + min(REQUEST_HEADER_TIMEOUT, config.timeout),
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
            # Avoid logging paths, request bodies, or credentials by default.
            return

        def send_response(self, code: int, message: str | None = None) -> None:
            self._response_started = True
            super().send_response(code, message)

        def _internal_error(self, protocol: Protocol) -> None:
            """Answer an unexpected gateway fault instead of resetting the client.

            Without a response the CLI sees a dropped connection and resends
            the same request. Once a response has started, closing the
            connection is the only signal that cannot corrupt it.
            """
            self.close_connection = True
            if getattr(self, "_response_started", False):
                return
            try:
                self._error(
                    500,
                    "Protoverta internal error; the request was not completed.",
                    protocol,
                    code="internal_error",
                    path=getattr(self, "_request_path", None),
                    headers={"x-should-retry": "false"},
                )
            except OSError:
                pass  # The client is gone; there is nobody to answer.
            self._trace.outcome = "internal_error"

        def _json(self, status: int, payload: Mapping[str, Any], headers: Any = None) -> None:
            raw = encode_json(payload)
            self._raw_json(status, raw, headers)

        def _error(
            self,
            status: int,
            message: str,
            protocol: Protocol,
            *,
            code: str | None = None,
            phase: FailurePhase | None = None,
            feature: str | None = None,
            path: str | None = None,
            headers: Any = None,
        ) -> None:
            outcomes: dict[int, Outcome] = {
                400: "invalid_request",
                401: "authentication",
                404: "not_found",
                408: "timeout",
                411: "invalid_request",
                413: "invalid_request",
                422: "invalid_request",
                429: "upstream_http",
                503: "upstream_http",
                504: "timeout",
            }
            self._trace.outcome = outcomes.get(status, "upstream_http")
            if feature in {"refusal", "content_filter"} and code in {None, "unsupported_feature", "policy_refusal"}:
                code = "policy_refusal"
            if code in {
                "unsupported_feature",
                "unsupported_reasoning",
                "policy_refusal",
                "truncated_output",
                "invalid_stream",
                "invalid_response",
                "stream_limit",
                "upstream_transport",
            }:
                self._trace.outcome = cast(Outcome, code)
            self._trace.phase = phase
            self._trace.feature = feature
            failure = gateway_failure(
                status,
                message,
                code=code,
                phase=phase,
                feature=feature,
                path=path,
                secrets=(config.upstream_api_key, config.inbound_token),
            )
            self._json(failure.status, failure.payload(protocol), headers)

        def _forward_headers(self, headers: Any) -> None:
            for name, value in headers.items() if headers else []:
                lower = name.lower()
                allowed = lower in {
                    "retry-after",
                    "x-should-retry",
                    "request-id",
                    "x-request-id",
                    "x-accel-buffering",
                } or lower.startswith("anthropic-ratelimit-")
                if retry_policy is not None and not useful_to_client(lower, str(value)):
                    continue
                if allowed and "\r" not in str(value) and "\n" not in str(value):
                    self.send_header(name, value)

        def _raw_json(self, status: int, raw: bytes, headers: Any = None) -> None:
            self.connection.settimeout(self._budget.remaining() if status < 400 else min(config.timeout, 1))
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

        def _stream(
            self,
            response: Any,
            source: Protocol,
            target: Protocol,
            response_transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
            tool_name_transform: Callable[[str], str] | None = None,
            budget: RequestBudget | None = None,
            delta_transform: DeltaTransform | None = None,
            tool_policy: BoundToolPolicy | None = None,
            text_logprobs: bool = False,
            max_top_logprobs: int | None = None,
            decoder: LenientDecoder | None = None,
        ) -> None:
            native_guard: Callable[[SSEEvent], None] | None = None
            if config.codex_model_safe_resume and source == target == Protocol.RESPONSES:
                from .harness_controls import guard_codex_closed_resume

                def guard_resume(event: SSEEvent) -> None:
                    # The lifecycle validator already accepted any trailing
                    # [DONE] marker; it is not JSON and carries no tool call.
                    if event.data != "[DONE]":
                        guard_codex_closed_resume(json.loads(event.data), streaming=True)

                native_guard = guard_resume
            pipeline = (
                StreamTranscoder(
                    source,
                    target,
                    messages_usage_policy=config.messages_usage_policy,
                    max_pending_bytes=config.max_body_bytes,
                    response_transform=response_transform,
                    public_reasoning=config.public_reasoning,
                    tool_name_transform=tool_name_transform,
                    delta_transform=delta_transform,
                    tool_policy=tool_policy,
                    text_logprobs=text_logprobs,
                    max_top_logprobs=max_top_logprobs,
                    omit_reasoning=config.reasoning_output == "omit",
                    max_stream_bytes=config.max_stream_bytes,
                    max_stream_items=config.max_stream_items,
                    max_tool_argument_bytes=config.max_tool_argument_bytes,
                    decoder=decoder,
                )
                if source != target
                else StreamValidator(
                    source,
                    event_guard=native_guard,
                    max_stream_bytes=config.max_stream_bytes,
                    max_stream_items=config.max_stream_items,
                    max_tool_argument_bytes=config.max_tool_argument_bytes,
                )
            )
            budget = budget or RequestBudget(config.timeout, config.total_timeout, config.progress_timeout)
            headers_sent = False
            initial = bytearray()

            def send_bytes(raw: bytes, timeout: float) -> None:
                self.connection.settimeout(timeout)
                self.wfile.write(raw)
                self.wfile.flush()

            keepalive = (
                None
                if source == target
                else encode_sse("ping", '{"type":"ping"}')
                if target == Protocol.MESSAGES
                else b": protoverta keepalive\n\n"
            )
            writer = StreamHeartbeatWriter(send_bytes, budget, keepalive, interval=STREAM_HEARTBEAT_INTERVAL)

            def write_output(raw: bytes, *, final_error: bool = False) -> None:
                writer.write(raw, final_error=final_error)
                self._trace.mark_first_payload()
                if not final_error:
                    writer.start()

            def send_headers() -> None:
                nonlocal headers_sent
                if not headers_sent:
                    self._trace.status = 200
                    self.connection.settimeout(budget.remaining())
                    self.send_response(200)
                    self.send_header("X-Protoverta-Request-ID", self._trace.request_id)
                    for name, value in getattr(self, "_context_headers", {}).items():
                        self.send_header(name, value)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self._forward_headers(getattr(response, "headers", None))
                    try:
                        self.end_headers()
                    except ConnectionError as exc:
                        raise ClientDisconnected("Local HTTP client disconnected.") from exc
                    headers_sent = True

            try:
                while True:
                    chunk = budget.read(response, 4096 if hasattr(response, "read1") else 1, streaming=True)
                    if not chunk:
                        break
                    previous_progress = pipeline.limits.progress
                    output = pipeline.feed(chunk)
                    if pipeline.limits.progress > previous_progress:
                        budget.progress()
                    if output:
                        if not headers_sent:
                            initial.extend(output)
                            if len(initial) > config.max_body_bytes:
                                raise StreamError("initial stream metadata exceeds size limit")
                            # Do not commit HTTP 200 for metadata-only starts.
                            # Reject an unsupported first content block as a
                            # non-retryable HTTP error, without buffering text.
                            if not getattr(pipeline, "has_payload", True):
                                continue
                            output = bytes(initial)
                            initial.clear()
                        send_headers()
                        write_output(output)
                writer.close()  # No keepalive may follow a terminal/error event.
                tail = pipeline.finish()
                if initial:
                    tail = bytes(initial) + tail
                    initial.clear()
                if tail:
                    send_headers()
                    write_output(tail)
                send_headers()
                reader = pipeline.decoder
                stream_truncated = (
                    getattr(reader, "reason", None) == "length"
                    or "length" in getattr(reader, "finish_reasons", {}).values()
                    or getattr(reader, "truncated", False)
                )
                if getattr(reader, "upstream_error", False):
                    # A native upstream failure event was forwarded verbatim;
                    # the request did not succeed even though HTTP said 200.
                    self._trace.outcome = "upstream_http"
                    self._trace.phase = "upstream"
                    return
                self._trace.outcome = "truncated_output" if stream_truncated else "success"
                self._trace.phase = "stream"
                if getattr(reader, "omitted_reasoning", False):
                    self._trace.feature = "reasoning_omitted"
                details = getattr(reader, "usage_details", {})
                self._trace.usage(
                    getattr(reader, "input_tokens", None),
                    getattr(reader, "output_tokens", None),
                    details.get("cached_input_tokens"),
                    details.get("cache_creation_input_tokens"),
                )
            except (StreamError, UnicodeError, OSError, HTTPException) as exc:
                writer.close()
                if isinstance(exc, ClientDisconnected):
                    self._trace.outcome = "client_disconnected"
                    return
                policy_violation = isinstance(exc, ToolPolicyViolation)
                unsupported = isinstance(exc, (UnsupportedReasoningError, UnsupportedStreamFeatureError))
                feature = (
                    "reasoning"
                    if isinstance(exc, UnsupportedReasoningError)
                    else exc.feature
                    if isinstance(exc, UnsupportedStreamFeatureError)
                    else None
                )
                detail = (
                    str(exc)
                    if config.client_profile != "strict" and type(exc) in (StreamError, EmptyAnswerError)
                    else ""
                )
                message = f"upstream stream error: {detail or type(exc).__name__}"
                if isinstance(exc, UnsupportedReasoningError):
                    hint = (
                        "Messages requires its own thinking/signature contract; use native Messages or a compatible Responses route."
                        if target == Protocol.MESSAGES
                        else "For unsigned Chat reasoning_content, enable public_reasoning explicitly on a Chat/Responses route; summaries, signed or encrypted state remain unsupported."
                    )
                    message = (
                        "Upstream reasoning cannot be preserved on this route. "
                        + hint
                        + " Alternatively opt into reasoning_output='omit' to drop reasoning the client did not request."
                        + " No reasoning was dropped or given a fabricated signature."
                    )
                elif isinstance(exc, UnsupportedStreamFeatureError):
                    message = str(exc)
                if policy_violation:
                    message = str(exc)
                    feature = "tool_policy"
                timeout = isinstance(exc, TimeoutError)
                limited = isinstance(exc, StreamLimitError)
                code, self._trace.outcome = _classify_stream_failure(exc, feature)
                if policy_violation:
                    code = "tool_policy_violation"
                self._trace.phase = "stream"
                if policy_violation:
                    self._trace.outcome = "invalid_response"
                self._trace.feature = feature
                reported = isinstance(exc, UpstreamReportedError)
                status = 422 if unsupported else 504 if timeout else 502
                if isinstance(exc, UpstreamReportedError):
                    # The provider's own message, bounded and secret-redacted.
                    message, code = str(exc), "upstream_error"
                    status = exc.status if exc.status is not None and exc.status < 500 else 502
                    if prompt_too_long(exc.status, {"error": {"type": exc.kind, "message": exc.detail}}):
                        status, code = 400, "context_length_exceeded"
                    self._trace.outcome, self._trace.phase = "upstream_http", "upstream"
                req_path = getattr(self, "_request_path", None)
                failure = gateway_failure(
                    status,
                    message,
                    code=code,
                    phase="stream",
                    feature=feature,
                    path=req_path,
                    secrets=(config.upstream_api_key, config.inbound_token),
                )
                payload = failure.payload(target)
                try:
                    if not headers_sent:
                        self._json(
                            failure.status,
                            payload,
                            # Asking again may help, and a second empty answer is accepted.
                            {"x-should-retry": "true"}
                            if isinstance(exc, EmptyAnswerError)
                            else {"x-should-retry": "false"}
                            if policy_violation
                            or unsupported
                            or limited
                            or isinstance(exc, DeadlineExceeded)
                            or (reported and 400 <= status < 500 and status not in (408, 409, 429))
                            # The gateway already retried per its policy.
                            or retry_policy is not None
                            else None,
                        )
                    else:
                        sequence = (
                            pipeline.encoder.sequence
                            if isinstance(pipeline, StreamTranscoder)
                            else pipeline.decoder.sequence + 1
                        )
                        error = json.dumps(failure.stream_payload(target, sequence_number=max(0, sequence)))
                        write_output(encode_sse("error", error), final_error=True)
                except (ConnectionError, TimeoutError):
                    self._trace.outcome = "client_disconnected"
            finally:
                writer.close()

        def do_GET(self) -> None:
            self._response_started = False
            self._trace = RequestTrace("models", config.upstream_protocol.value)
            self._context_headers = {}
            self._request_path = "/v1/models"
            list_protocol = Protocol.MESSAGES if self.headers.get("anthropic-version") else Protocol.CHAT
            acquired = False
            try:
                try:
                    target = urlsplit(self.path)
                except ValueError:
                    self._error(400, "invalid catalog request target", list_protocol, phase="request")
                    return
                self._request_path = target.path
                if target.path != "/v1/models":
                    self._error(404, "unsupported endpoint", list_protocol, phase="request", path=target.path)
                    return
                # Claude Code 2.1.248+ sends both Authorization and x-api-key on
                # model discovery when both resolve (an apiKeyHelper value
                # arrives in both). Every credential supplied must match.
                tokens = self.headers.get_all("Authorization", [])
                api_keys = self.headers.get_all("x-api-key", [])
                supplied = [token[7:] if token.startswith("Bearer ") else None for token in tokens] + list(api_keys)
                if (
                    len(tokens) > 1
                    or len(api_keys) > 1
                    or not supplied
                    or any(
                        value is None or not value.isascii() or not secrets.compare_digest(value, config.inbound_token)
                        for value in supplied
                    )
                ):
                    self._error(401, "unauthorized", list_protocol, phase="request", path=target.path)
                    return
                self._trace.correlation(
                    self.headers.get("X-Protoverta-Agent-ID"),
                    self.headers.get("X-Protoverta-Chain-ID"),
                    model_identity_salt,
                )
                acquired = admission.acquire(timeout=REQUEST_SLOT_GRACE_SECONDS)
                if not acquired:
                    self._error(
                        503,
                        "Local gateway request capacity reached.",
                        list_protocol,
                        phase="admission",
                        path=target.path,
                        headers={"Retry-After": "1"},
                    )
                    self._trace.outcome = "capacity"
                    return
                if config.model_snapshot is None:
                    self._error(
                        404, "No session model snapshot configured.", list_protocol, phase="preflight", path=target.path
                    )
                    return
                try:
                    payload = config.model_snapshot.page(
                        target.query,
                        default_format="messages" if self.headers.get("anthropic-version") else "normalized",
                        messages_api_version=self.headers.get("anthropic-version", "2023-06-01"),
                    )
                except ModelMetadataUnavailable as exc:
                    self._error(
                        422,
                        str(exc),
                        list_protocol,
                        code="unsupported_feature",
                        phase="preflight",
                        path=target.path,
                        headers={"x-should-retry": "false"},
                    )
                    return
                except ValueError as exc:
                    self._error(400, str(exc), list_protocol, phase="request", path=target.path)
                    return
                self._trace.phase = "response"
                self._json(200, payload)
            except (ConnectionError, TimeoutError):
                self._trace.outcome = "client_disconnected"
            except Exception:  # noqa: BLE001 - last-resort answer for an unexpected fault
                self._internal_error(list_protocol)
            finally:
                if acquired:
                    admission.release()
                self._trace.emit(observer)

        def do_POST(self) -> None:
            self._response_started = False
            self._body_read = False
            try:
                protocol = _PATHS.get(urlsplit(self.path).path)
            except ValueError:
                protocol = None
            self._trace = RequestTrace(
                protocol.value if protocol is not None else "unknown", config.upstream_protocol.value
            )
            self._context_headers = {}
            self._request_path = None
            try:
                self._dispatch_post()
            except ConnectionError:
                self._trace.outcome = "client_disconnected"
            except Exception:  # noqa: BLE001 - last-resort answer for an unexpected fault
                self._internal_error(protocol or Protocol.CHAT)
            finally:
                self._trace.emit(observer)
                if self._response_started and not self._body_read:
                    self.close_connection = True
                    half_close_and_drain(self.connection, limit=config.max_body_bytes)

        def _dispatch_post(self) -> None:
            try:
                target_url = urlsplit(self.path)
            except ValueError:
                self._error(400, "invalid request target", Protocol.CHAT, phase="request")
                return
            self._request_path = target_url.path
            protocol = _PATHS.get(target_url.path)
            if protocol is None:
                self._error(404, "unsupported endpoint", Protocol.CHAT, phase="request", path=target_url.path)
                return
            token = self.headers.get("Authorization", "")
            if (
                not token.startswith("Bearer ")
                or not token[7:].isascii()
                or not secrets.compare_digest(token[7:], config.inbound_token)
            ):
                self._error(401, "unauthorized", protocol, phase="request", path=target_url.path)
                return
            self._trace.correlation(
                self.headers.get("X-Protoverta-Agent-ID"),
                self.headers.get("X-Protoverta-Chain-ID"),
                model_identity_salt,
            )
            if not admission.acquire(timeout=REQUEST_SLOT_GRACE_SECONDS):
                self._error(
                    503,
                    "Local gateway request capacity reached; retry after an active request finishes.",
                    protocol,
                    phase="admission",
                    path=target_url.path,
                    headers={"Retry-After": "1"},
                )
                self._trace.outcome = "capacity"
                return
            try:
                self._handle_post(protocol, target_url)
            except AdmissionDenied as exc:
                self._error(
                    429,
                    "Shared provider admission exhausted.",
                    protocol,
                    phase="admission",
                    path=target_url.path,
                    headers={"Retry-After": str(exc.retry_after)},
                )
                self._trace.outcome = "shared_admission"
            except (AdmissionStorageError, AdmissionPolicyError):
                self._error(
                    503, "Shared provider admission unavailable.", protocol, phase="admission", path=target_url.path
                )
                self._trace.outcome = "admission_unavailable"
            except TimeoutError:
                self._error(
                    408,
                    "Client request body read timed out.",
                    protocol,
                    phase="request",
                    path=target_url.path,
                    headers={"x-should-retry": "false"},
                )
            except ConnectionError:
                self._trace.outcome = "client_disconnected"
            finally:
                admission.release()

        def _handle_post(self, protocol: Protocol, target_url: SplitResult) -> None:
            # Read the body, prepare the upstream request, then exchange it.
            length = self._request_length(protocol, target_url)
            if length is None:
                return
            prepared = self._prepare_post(protocol, target_url, length)
            if prepared is not None:
                self._exchange(protocol, target_url, prepared)

        def _request_length(self, protocol: Protocol, target_url: SplitResult) -> int | None:
            # One unambiguous framing mode; never interpret chunked input as JSON.
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1:
                self._error(
                    400, "ambiguous or unsupported request framing", protocol, phase="request", path=target_url.path
                )
                return None
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._error(411, "Content-Length is required", protocol, phase="request", path=target_url.path)
                return None
            if length < 0 or length > config.max_body_bytes:
                self._error(413, "request body is too large", protocol, phase="request", path=target_url.path)
                return None
            return length

    return Handler


class GatewayHTTPServer(ThreadingHTTPServer):
    """Bound accepted handler threads, including clients not yet authenticated."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: Any) -> None:
        self._connections = threading.BoundedSemaphore(handler.connection_limit)
        # Separate small bound for over-capacity replies; beyond it, close.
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
            # One shared bound, not a per-client wait multiplied by fan-out.
            # OS DNS/arbitrary injected transports remain non-preemptible.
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
