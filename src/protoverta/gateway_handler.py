"""Answer the HTTP requests of one gateway session.

:class:`GatewaySession` holds what the requests of a session share.
:class:`GatewayHandler` reads a request, has it prepared by
:mod:`protoverta.gateway_request`, sends it and relays the answer or the failure.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import math
import secrets
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .adaptation import RequestAdapter
from .admission import AdmissionDenied, AdmissionPolicyError, AdmissionStorageError, SharedAdmission
from .api_choice import ModelApis, config_for_api, may_change_api
from .capabilities import provider_prefix
from .cli_notices import Answer, ClientWait, failure_answer, request_key, shows_waits, wait_answer
from .cli_requests import scrub_unicode
from .core import ConversionError, Protocol, _decode_usage, convert_response
from .discovery import USER_AGENT
from .error_classes import RetryPolicy, asked_output, error_detail, prompt_too_long
from .errors import UnsupportedFeatureError
from .failures import PROMPT_TOO_LONG_TOKEN, FailurePhase, gateway_failure
from .gateway_config import GatewayConfig
from .gateway_request import PreparedRequest, prepare_request
from .gemini import KEEPALIVE, GeminiCall, GeminiStream, error_message, gemini_answer, gemini_call, gemini_error
from .gemini import encode_chunk as encode_gemini
from .gemini import messages_request as gemini_request
from .harness_controls import guard_codex_closed_resume
from .json_wire import decode_json, encode_json
from .lenient_stream import portable_answer
from .lifetime import DisconnectWatch
from .model_snapshot import ModelMetadataUnavailable
from .observability import Observer, Outcome, RequestTrace
from .resources import (
    ClientDisconnected,
    DeadlineExceeded,
    DeadlineInput,
    NoAnswer,
    RequestBudget,
    StreamLimitError,
    attach_budget,
)
from .retry import ApiRefused, RetryState, open_with_policy, open_with_retry, retry_after, useful_to_client
from .sse import SSEEvent, encode_sse
from .stream_pipe import StreamTranscoder, StreamValidator
from .stream_writer import StreamHeartbeatWriter
from .streaming import (
    EmptyAnswerError,
    StreamError,
    UnsupportedReasoningError,
    UnsupportedStreamFeatureError,
    UpstreamReportedError,
)
from .token_counting import NativeCountError, count_input
from .tool_policy import ToolPolicyViolation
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


def half_close_and_drain(connection: socket.socket, *, limit: float = math.inf) -> None:
    """Finish a reply sent before the request was read, so close() does not reset.

    Closing a socket with unread request bytes sends RST, which can discard the reply
    the client has not read yet or stop it while it still sends. The wait ends after a second.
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
        self.model_apis = ModelApis()
        self._routes: dict[tuple[Protocol, Protocol], GatewaySession] = {}

    def using(self, client: Protocol, upstream: Protocol) -> GatewaySession:
        """This session for requests of ``client`` that go to the ``upstream`` API."""
        if upstream == self.config.upstream_protocol:
            return self
        route = self._routes.get((client, upstream))
        if route is None:
            route = copy.copy(self)
            route.config = config_for_api(self.config, client, upstream)
            route.adapter = RequestAdapter(upstream, self.config.retry_log)
            route = self._routes.setdefault((client, upstream), route)
        return route

    def note(self, message: str) -> None:
        if self.config.retry_log is not None:
            # Diagnostics must never fail a request.
            with contextlib.suppress(Exception):
                self.config.retry_log(message)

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
    #: The call of a Gemini client, which is a Messages client to everything but the wire.
    _gemini: GeminiCall | None = None
    _request_path: str | None = None
    _context_headers: Mapping[str, str] = {}
    _response_started = False
    _body_read = False
    #: The request body, kept while the request may still be converted for another API.
    _body: bytes | None = None
    #: The refusal of the model's API, and its request; the client gets it when no other API works.
    _api_refusal: tuple[ApiRefused, PreparedRequest] | None = None
    #: The last API that refused the key, and that refusal.
    _api_denial: tuple[ApiRefused, PreparedRequest] | None = None
    _apis_tried: frozenset[Protocol] = frozenset()
    _apis_left: tuple[Protocol, ...] = ()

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
            # The headers are complete; the body follows the request budget.
            self._deadline_input.header_deadline = None
        return parsed

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionError:
            # A client that left before its headers were complete has no trace yet.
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
        if self._response_started:
            # The client stopped reading its answer; a second one would only corrupt the connection.
            self.close_connection = True
            self._trace.outcome = "client_disconnected"
            return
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
        content_type = "application/json; charset=utf-8"
        if status >= 400 and (answer := self._in_client_terms(status, raw, headers)) is not None:
            status, content_type, raw, headers = answer
        self._write_answer(status, content_type, raw, headers)

    def _write_answer(self, status: int, content_type: str, raw: bytes, headers: Any) -> None:
        if self._gemini is not None:
            raw = encode_json(
                gemini_answer(json.loads(raw)) if status < 400 else gemini_error(status, error_message(raw))
            )
        self.send_response(status)
        self.send_header("X-Protoverta-Request-ID", self._trace.request_id)
        if self._trace.outcome == "truncated_output":
            self.send_header("X-Protoverta-Finish-Category", "truncated_output")
        for name, value in getattr(self, "_context_headers", {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._forward_headers(headers)
        self.end_headers()
        self.wfile.write(raw)
        self._trace.mark_first_payload()

    def _in_client_terms(self, status: int, raw: bytes, headers: Any) -> Answer | None:
        """A failure of a CLI's request that will not be repeated, as that CLI shows it best."""
        config = self.session.config
        if not config.cli_notices:
            return None
        if self._gemini is not None:
            return self._in_gemini_terms(status, raw, headers)
        copilot = config.client_profile == "copilot"
        if not self._trace.streaming or (self._protocol == Protocol.CHAT and not copilot):
            return None
        if headers and str(headers.get("x-should-retry") or "").strip().lower() == "true":
            return None
        return failure_answer(self._protocol.value, status, raw, at_once=copilot)

    @staticmethod
    def _in_gemini_terms(status: int, raw: bytes, headers: Any) -> Answer | None:
        """Antigravity CLI repeats a 429 and 503 on its own, and shows the message of any other status."""
        if headers and str(headers.get("x-should-retry") or "").strip().lower() == "true":
            return Answer(503, "application/json; charset=utf-8", raw, {})
        answer = failure_answer(Protocol.MESSAGES.value, status, raw, at_once=True)
        if answer is None:  # The conversation is too long, which this CLI only notices before it sends.
            message = error_message(raw).removeprefix(PROMPT_TOO_LONG_TOKEN).strip()
            advice = (
                f"The conversation is too long for this model: {message} Use /compact, or start a new conversation."
            )
            answer = Answer(status, "application/json; charset=utf-8", encode_json({"error": {"message": advice}}), {})
        return answer

    # -- Requests ------------------------------------------------------------

    def _begin(self, protocol: Protocol, trace: RequestTrace) -> None:
        self._protocol = protocol
        self._gemini = None
        self._trace = trace
        self._request_path = None
        self._context_headers = {}
        self._response_started = self._body_read = False
        self.session = type(self).session
        self._body = self._api_refusal = self._api_denial = None
        self._apis_tried, self._apis_left = frozenset(), ()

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

    def do_POST(self) -> None:
        try:
            target: SplitResult | None = urlsplit(self.path)
        except ValueError:
            target = None
        gemini = gemini_call(target) if target is not None else None
        protocol = Protocol.MESSAGES if gemini is not None else _PATHS.get(target.path) if target is not None else None
        self._begin(
            protocol or Protocol.CHAT,
            RequestTrace(
                protocol.value if protocol is not None else "unknown", self.session.config.upstream_protocol.value
            ),
        )
        self._gemini = gemini
        try:
            if target is None:
                self._error(400, "invalid request target", phase="request")
                return
            self._request_path = target.path
            if protocol is None:
                self._error(404, "unsupported endpoint", phase="request")
                return
            if gemini is not None:
                # Its query only selects the stream format, and may hold the key.
                target = target._replace(query="")
            self._dispatch_post(target)
        except ConnectionError:
            self._trace.outcome = "client_disconnected"
        except Exception:  # noqa: BLE001 - last-resort answer for an unexpected fault
            self._internal_error()
        finally:
            self._trace.emit(self.session.observer)
            if self._response_started and not self._body_read:
                self.close_connection = True
                half_close_and_drain(self.connection)

    def _dispatch_post(self, target: SplitResult) -> None:
        token = self.headers.get("Authorization", "")
        if self._gemini is not None:
            authorized = self._matches_token(self.headers.get("x-goog-api-key"))
        else:
            authorized = token.startswith("Bearer ") and self._matches_token(token[7:])
        if not authorized:
            self._error(401, "unauthorized", phase="request")
            return
        self._correlate()
        if not self._acquire_slot("Local gateway request capacity reached; retry after an active request finishes."):
            return
        try:
            # Read the body, prepare the upstream request, then exchange it.
            length = self._request_length()
            if length is None:
                return
            prepared = self._prepare(target, length)
            if prepared is not None:
                self._exchange(target.query, *prepared)
        except AdmissionDenied as exc:
            self._error(
                429,
                "Shared provider admission exhausted.",
                phase="admission",
                headers={"Retry-After": str(exc.retry_after)},
                outcome="shared_admission",
            )
        except (AdmissionStorageError, AdmissionPolicyError):
            self._error(
                503, "Shared provider admission unavailable.", phase="admission", outcome="admission_unavailable"
            )
        except TimeoutError:
            self._error(408, "Client request body read timed out.", phase="request", headers=_DO_NOT_RETRY)
        except ConnectionError:
            self._trace.outcome = "client_disconnected"
        finally:
            self.session.slots.release()

    def _request_length(self) -> int | None:
        """The body size; None once the client was told why there is none."""
        # Exactly one way to frame the body, so that chunked input is never read as JSON.
        if self.headers.get_all("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            self._error(400, "ambiguous or unsupported request framing", phase="request")
            return None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._error(411, "Content-Length is required", phase="request")
            return None
        if not 0 <= length <= self.session.config.max_body_bytes:
            self._error(413, "request body is too large", phase="request")
            return None
        return length

    def _read_payload(self, length: int) -> dict[str, Any]:
        raw = self.rfile.read(length)
        self._body_read = True
        payload = self._decode_payload(raw)
        if may_change_api(self.session.config, self._protocol):
            self._body = raw
            if (api := self.session.model_apis.get(payload.get("model"))) is not None:
                self._use_api(api)
        return payload

    @property
    def _tolerant(self) -> bool:
        """Whether the client is a coding CLI, for which small mistakes are repaired instead of refused."""
        config = self.session.config
        return config.adapt_requests or config.client_profile != "strict"

    def _decode_payload(self, raw: bytes) -> dict[str, Any]:
        try:
            payload = decode_json(raw)
        except ConversionError:
            if not self._tolerant:
                raise
            payload = decode_json(scrub_unicode(raw))
        if not isinstance(payload, dict):
            raise ConversionError("request body must be a JSON object")
        if self._gemini is not None:
            config = self.session.config
            return gemini_request(
                payload, self._gemini, model=config.gemini_model, max_tokens=config.default_max_output_tokens
            )
        return payload

    def _prepare(self, target: SplitResult, length: int) -> tuple[PreparedRequest, bytes] | None:
        """The converted request and its bytes; None once the client was answered."""
        phase: FailurePhase = "request"
        try:
            payload = self._read_payload(length)
            session = self.session
            model = payload.get("model")
            self._trace.models(model, model, session.identity_salt)
            if target.path in _COUNT_PATHS:
                if target.query:
                    raise ConversionError("count endpoint query parameters are unsupported")
                phase = "preflight"
                self._count_tokens(payload)
                return None
            self._trace.streaming = payload.get("stream") is True
            prepared = prepare_request(
                session.config, payload, self._protocol, query=target.query, compact=target.path == _COMPACT_PATH
            )
            self._trace.models(model, prepared.outbound.get("model"), session.identity_salt)
            phase = "preflight"
            self._context_headers = prepared.check()
            return prepared, prepared.encode(session.route_id)
        except RecursionError:
            self._error(422, "request nesting exceeds the supported depth", phase=phase, headers=_DO_NOT_RETRY)
        except UnsupportedFeatureError as exc:
            self._error(
                422,
                str(exc),
                code="unsupported_feature",
                phase=phase,
                feature=exc.feature,
                headers=_DO_NOT_RETRY,
            )
        except (json.JSONDecodeError, UnicodeError, ConversionError) as exc:
            self._error(422, str(exc), phase=phase, headers=_DO_NOT_RETRY)
        return None

    def _count_tokens(self, payload: dict[str, Any]) -> None:
        session = self.session
        shared = session.shared_admission if session.config.token_count_mode == "native" else None
        lease = shared.acquire() if shared is not None else None
        try:
            count, provenance = count_input(
                session.config, payload, self._protocol, upstream_open=session.count_open, budget=self._budget
            )
        except NativeCountError as exc:
            delay = retry_after(exc.headers)
            if session.shared_admission is not None and exc.status in (429, 503) and delay is not None:
                session.shared_admission.cooldown(delay)
            self._error(exc.status, str(exc), phase="upstream", headers=exc.headers)
            return
        finally:
            session.release_admission(lease)
        exact = provenance in ("provider-native", "operator-exact")
        self._context_headers = {
            "X-Protoverta-Count-Kind": provenance,
            "X-Protoverta-Count-Category": "exact" if exact else "estimate",
        }
        body: dict[str, Any] = {"input_tokens": count}
        if self._protocol == Protocol.RESPONSES:
            body["object"] = "response.input_tokens"
        self._trace.phase = "response"
        self._json(200, body)

    # -- Exchange with the provider ------------------------------------------

    def _upstream_request(self, prepared: PreparedRequest, data: bytes, query: str) -> Request:
        config = self.session.config
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if prepared.streaming else "application/json",
            # Some providers' firewalls block Python's default name.
            "User-Agent": USER_AGENT,
        }
        if config.auth_style == "bearer":
            headers["Authorization"] = f"Bearer {config.upstream_api_key}"
        else:
            headers["x-api-key"] = config.upstream_api_key
        if config.upstream_protocol == Protocol.MESSAGES:
            headers["anthropic-version"] = self.headers.get("anthropic-version", "2023-06-01")
            if not prepared.translated and self.headers.get("anthropic-beta"):
                headers["anthropic-beta"] = self.headers["anthropic-beta"]
        url = config.upstream_url + ("/compact" if prepared.compact else "")
        if query and not prepared.translated:
            url += "?" + query
        return Request(url, data=data, headers=headers, method="POST")

    def _open(
        self, request: Request, prepared: PreparedRequest, data: bytes, leases: _TokenLeases
    ) -> tuple[Any, str | None]:
        """The provider's response and the shared admission lease it holds."""
        session, config = self.session, self.session.config
        adapted = session.adapter.start(data) if session.adapter is not None and not prepared.compact else None
        if adapted is not None:
            adapted.apply_to(request)
        if session.retry_policy is None and adapted is None:
            return open_with_retry(
                leases.open,
                request,
                self._budget,
                attempts=config.retry_attempts,
                max_wait=config.retry_max_wait,
                admission=session.shared_admission,
            )
        client = self._protocol.value
        watched = (
            config.cli_notices
            and config.client_profile != "copilot"
            and self._gemini is None
            and self._protocol != Protocol.CHAT
            and shows_waits(prepared.client_request)
        )
        return open_with_policy(
            leases.open,
            request,
            self._budget,
            session.retry_policy or RetryPolicy(enabled=False),
            config.upstream_protocol.value,
            streaming=prepared.streaming,
            state=session.retry_state,
            admission=session.shared_admission,
            log=config.retry_log,
            max_prefetch_bytes=config.max_body_bytes,
            adapted=adapted,
            client=client if watched else None,
            key=(lambda: request_key(client, prepared.client_request)) if watched else None,
            other_api=self._body is not None and not prepared.compact,
            unproven_api=self._body is not None and session.model_apis.is_assumed(prepared.outbound.get("model")),
        )

    # -- Another API of the provider -----------------------------------------

    def _use_api(self, api: Protocol) -> None:
        self.session = type(self).session.using(self._protocol, api)
        self._trace.upstream_protocol = api.value

    def _change_api(
        self, refusal: ApiRefused, refused: PreparedRequest, query: str
    ) -> tuple[PreparedRequest, bytes] | None:
        """The request converted for the next API its model may have; None when there is none."""
        base = type(self).session
        model, api = refused.outbound.get("model"), refused.config.upstream_protocol
        self._apis_tried |= {api}
        if not refusal.apis and refusal.error.code in (401, 403):
            self._api_denial = (refusal, refused)
        if refusal.apis:
            self._apis_left = tuple(map(Protocol, refusal.apis))
            self._api_refusal = self._api_refusal or (refusal, refused)
        elif self._api_refusal is None:
            # An earlier request assumed this API; only the configured one can name the right one.
            self._apis_left = (base.config.upstream_protocol,)
        for other in self._apis_left:
            if other in self._apis_tried:
                continue
            self._use_api(other)
            payload = self._decode_payload(self._body or b"")
            try:
                prepared = prepare_request(self.session.config, payload, self._protocol, query=query)
                self._context_headers = prepared.check()
                data = prepared.encode(base.route_id)
            except (ConversionError, RecursionError):
                continue  # This request cannot be expressed in that API.
            base.model_apis.assume(model, other)
            self.session.note(
                f"changed API: the provider does not serve {model} through {api.value}; trying {other.value}"
            )
            return prepared, data
        base.model_apis.forget(model)
        return None

    def _reported_refusal(self, last: ApiRefused, refused: PreparedRequest) -> tuple[ApiRefused, PreparedRequest]:
        """The refusal that tells the user most when the model has no usable API."""
        denial = self._api_denial
        # The provider named the only API of the model, so a refused key there is the real problem.
        if denial is not None and self._apis_left == (denial[1].config.upstream_protocol,):
            return denial
        return self._api_refusal or (last, refused)

    def _exchange(self, query: str, prepared: PreparedRequest, data: bytes) -> None:
        """Send the prepared request upstream and relay the response or failure."""
        request = self._upstream_request(prepared, data, query)
        attach_budget(request, self._budget)
        leases = _TokenLeases(self.session, prepared)
        lease = None
        changed: tuple[PreparedRequest, bytes] | None = None
        with DisconnectWatch(self.connection, self._budget.cancel):
            try:
                response, lease = self._open(request, prepared, data, leases)
                self._body = None  # Accepted: no other API is needed.
                self.session.model_apis.accepted(prepared.outbound.get("model"), prepared.config.upstream_protocol)
                with response:
                    self._budget.remaining()
                    if prepared.streaming:
                        self._stream(response, prepared)
                    else:
                        self._answer(response, prepared)
            except AdmissionDenied as exc:
                self._error(
                    429,
                    str(exc),
                    phase="admission",
                    headers={"Retry-After": str(exc.retry_after)},
                    outcome="shared_admission",
                )
            except ClientWait as wait:
                self._hand_back(wait)
            except ClientDisconnected:
                self._trace.outcome = "client_disconnected"
            except (AdmissionStorageError, AdmissionPolicyError):
                self._error(
                    503,
                    "Shared provider admission is unavailable or has conflicting policy.",
                    phase="admission",
                    headers=_DO_NOT_RETRY,
                    outcome="admission_unavailable",
                )
            except ApiRefused as exc:
                changed = self._change_api(exc, prepared, query)
                if changed is None:
                    refusal, refused = self._reported_refusal(exc, prepared)
                    self.session.note(f"not retried: {refusal}")
                    self._upstream_refused(refusal.error, refused)
            except HTTPError as exc:
                self._upstream_refused(exc, prepared)
            except (URLError, TimeoutError, OSError, HTTPException) as exc:
                self._transport_failed(exc)
            except ToolPolicyViolation as exc:
                self._error(
                    502,
                    str(exc),
                    code="tool_policy_violation",
                    phase="response",
                    feature="tool_policy",
                    headers=_DO_NOT_RETRY,
                    outcome="invalid_response",
                )
            except UnsupportedFeatureError as exc:
                self._error(
                    422,
                    str(exc),
                    code="unsupported_feature",
                    phase="response",
                    feature=exc.feature,
                    headers=_DO_NOT_RETRY,
                )
            except (json.JSONDecodeError, UnicodeError, ConversionError, StreamError, RecursionError) as exc:
                self._error(502, str(exc), code="invalid_response", phase="response")
            finally:
                leases.settle(self._trace)
                self.session.release_admission(lease)
        if changed is not None:
            self._exchange(query, *changed)

    def _hand_back(self, wait: ClientWait) -> None:
        """Let the client show the wait; it sends the request again."""
        for secret in (self.session.config.upstream_api_key, self.session.config.inbound_token):
            wait.message = wait.message.replace(secret, "[redacted]")
        self._trace.outcome, self._trace.phase = "upstream_http", "upstream"
        answer = wait_answer(self._protocol.value, wait)
        self._trace.status = answer.status
        self.connection.settimeout(min(self.session.config.timeout, 1))
        self._write_answer(*answer)

    def _read_all(self, response: Any, too_large: str) -> bytes:
        limit = self.session.config.max_body_bytes
        raw = bytearray()
        while len(raw) <= limit:
            chunk = self._budget.read(response, min(4096, limit + 1 - len(raw)), streaming=True)
            if not chunk:
                return bytes(raw)
            raw.extend(chunk)
        raise ConversionError(too_large)

    def _answer(self, response: Any, prepared: PreparedRequest) -> None:
        """Relay a complete JSON answer."""
        config, upstream = self.session.config, self.session.config.upstream_protocol
        raw = self._read_all(response, "upstream response is too large")
        try:
            result = decode_json(raw)
        except ConversionError:
            if not self._tolerant:
                raise
            result = decode_json(scrub_unicode(raw))
        if not isinstance(result, dict):
            raise ConversionError("upstream returned a non-object JSON response")
        # Diagnostics must never reject a native response.
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            usage = _decode_usage(result.get("usage", {}), upstream)
            self._trace.usage(
                usage["input_tokens"],
                usage["output_tokens"],
                usage["cached_input_tokens"],
                usage["cache_creation_input_tokens"],
            )
        if config.provider_profiles is not None:
            result = config.provider_profiles.restore(
                config.upstream_base_url, upstream, prepared.outbound.get("model"), result
            )
        if prepared.translated:
            result = self._convert_answer(result, prepared)
        elif config.codex_model_safe_resume and self._protocol == Protocol.RESPONSES:
            guard_codex_closed_resume(result)
        self._trace.phase = "response"
        if not prepared.compact and _output_truncated(result, self._protocol):
            self._trace.outcome = "truncated_output"
        self._json(200, result, getattr(response, "headers", None))

    def _convert_answer(self, result: dict[str, Any], prepared: PreparedRequest) -> dict[str, Any]:
        config, source = self.session.config, self.session.config.upstream_protocol
        policy = prepared.tool_policy
        custom = policy is not None and any(kind == "custom" for kind, _ in policy.allowed)
        decoder = None if custom else prepared.lenient_decoder(self.session.empty_answers)
        if decoder is not None:
            result, source = portable_answer(result, decoder), Protocol.CHAT
        result = convert_response(
            result,
            source,
            self._protocol,
            public_reasoning=config.public_reasoning,
            text_logprobs=prepared.text_logprobs,
            max_top_logprobs=prepared.max_top_logprobs,
            omit_reasoning=config.reasoning_output == "omit",
            messages_usage_policy=config.messages_usage_policy,
        )
        if policy is not None:
            policy.check_result(result, self._protocol)
        return prepared.restore(result)

    def _upstream_refused(self, exc: HTTPError, prepared: PreparedRequest) -> None:
        """Relay the provider's error status, in the client's own error format."""
        raw, detail = b"", None
        try:
            try:
                raw = self._read_all(exc, "upstream error is too large")
                error = decode_json(raw)
                detail = error.get("error") if isinstance(error, dict) else None
            except (ValueError, TypeError, UnicodeError, OSError, HTTPException, RecursionError):
                pass  # The status alone is still an answer.
            too_long = prompt_too_long(exc.code, raw, asked_output(prepared.outbound))
            if isinstance(detail, dict) and not prepared.translated and 400 <= exc.code < 600 and not too_long:
                self._raw_json(exc.code, raw, exc.headers)
                return
            reason = error_detail(raw)[1]
            if not isinstance(detail, dict):
                reason = "" if reason.lstrip().startswith("<") else " ".join(reason.split())[:500]
            code = "context_length_exceeded" if too_long else detail.get("code") if isinstance(detail, dict) else None
            self._error(
                exc.code,
                reason or f"upstream HTTP {exc.code}",
                code=code if isinstance(code, str) else None,
                phase="upstream",
                headers=exc.headers,
            )
        finally:
            self._trace.outcome = "upstream_http"
            self._trace.phase = "upstream"
            exc.close()

    def _transport_failed(self, exc: Exception) -> None:
        """Report a provider that could not be reached or stopped answering."""
        cause = exc.reason if isinstance(exc, URLError) else exc
        timeout = isinstance(cause, TimeoutError)
        code = "upstream_timeout" if timeout else "upstream_transport"
        self._error(
            504 if timeout else 502,
            str(cause)
            if isinstance(cause, DeadlineExceeded | NoAnswer)
            else f"upstream transport error: {type(exc).__name__}",
            code=cause.kind if isinstance(cause, DeadlineExceeded) else code,
            phase="upstream",
            headers=_DO_NOT_RETRY
            if isinstance(cause, DeadlineExceeded) or self.session.retry_policy is not None
            else None,
        )

    # -- Streams -------------------------------------------------------------

    def _pipeline(self, prepared: PreparedRequest) -> StreamTranscoder | StreamValidator:
        config = self.session.config
        if not prepared.translated:
            guarded = config.codex_model_safe_resume and self._protocol == Protocol.RESPONSES
            return StreamValidator(
                self._protocol,
                event_guard=_guard_resume_event if guarded else None,
                tolerant=self._tolerant,
                max_stream_bytes=config.max_stream_bytes,
                max_stream_items=config.max_stream_items,
                max_tool_argument_bytes=config.max_tool_argument_bytes,
            )
        return StreamTranscoder(
            config.upstream_protocol,
            self._protocol,
            messages_usage_policy=config.messages_usage_policy,
            max_pending_bytes=config.max_body_bytes,
            response_transform=prepared.restore if self._protocol == Protocol.RESPONSES else None,
            public_reasoning=config.public_reasoning,
            tool_name_transform=prepared.tool_name_map.decode if prepared.tool_name_map is not None else None,
            delta_transform=prepared.delta_transform(),
            tool_policy=prepared.tool_policy,
            text_logprobs=prepared.text_logprobs,
            max_top_logprobs=prepared.max_top_logprobs,
            omit_reasoning=config.reasoning_output == "omit",
            max_stream_bytes=config.max_stream_bytes,
            max_stream_items=config.max_stream_items,
            max_tool_argument_bytes=config.max_tool_argument_bytes,
            decoder=prepared.lenient_decoder(self.session.empty_answers),
        )

    def _stream(self, response: Any, prepared: PreparedRequest) -> None:
        """Relay a stream event by event, with keepalives on translated routes."""
        budget = self._budget
        pipeline = self._pipeline(prepared)
        keepalive = (
            None
            if not prepared.translated
            else encode_sse("ping", '{"type":"ping"}')
            if self._protocol == Protocol.MESSAGES
            else b": protoverta keepalive\n\n"
        )
        rewritten = GeminiStream() if self._gemini is not None else None
        if rewritten is not None:
            keepalive = KEEPALIVE
        writer = StreamHeartbeatWriter(self._send_bytes, budget, keepalive, interval=STREAM_HEARTBEAT_INTERVAL)
        headers = getattr(response, "headers", None)

        def write(raw: bytes) -> None:
            if not self._response_started:
                self._send_stream_headers(headers)
            if rewritten is not None:
                raw = rewritten.feed(raw)
            if raw:
                writer.write(raw)
                self._trace.mark_first_payload()
                writer.start()

        # HTTP 200 is sent only once there is content. A first block that is not supported can then
        # still be answered with an HTTP error.
        initial = bytearray()
        lost: Exception | None = None
        try:
            # A CLI's answer is over with its last event, even if the connection stays open.
            while not (self._tolerant and pipeline.decoder.ended):
                try:
                    chunk = budget.read(response, 4096 if hasattr(response, "read1") else 1, streaming=True)
                except (OSError, HTTPException) as exc:
                    if isinstance(exc, ClientDisconnected) or not self._tolerant:
                        raise
                    lost, chunk = exc, b""
                if not chunk:
                    break
                previous_progress = pipeline.limits.progress
                initial += pipeline.feed(chunk)
                if pipeline.limits.progress > previous_progress:
                    budget.progress()
                if not initial:
                    continue
                if not self._response_started:
                    if len(initial) > self.session.config.max_body_bytes:
                        raise StreamError("initial stream metadata exceeds size limit")
                    if not getattr(pipeline, "has_payload", True):
                        continue
                write(bytes(initial))
                initial.clear()
            writer.close()  # No keepalive may follow the last event.
            try:
                rest = pipeline.finish()
            except StreamError:
                if lost is not None:  # The reason why the answer is not whole.
                    raise lost from None
                raise
            write(bytes(initial) + rest)
            self._trace_stream(pipeline.decoder)
        except (StreamError, UnicodeError, OSError, HTTPException) as exc:
            writer.close()
            if isinstance(exc, ClientDisconnected):
                self._trace.outcome = "client_disconnected"
            else:
                self._stream_failed(exc, pipeline, writer)
        finally:
            writer.close()

    def _send_bytes(self, raw: bytes, timeout: float) -> None:
        self.connection.settimeout(timeout)
        self.wfile.write(raw)
        self.wfile.flush()

    def _send_stream_headers(self, upstream_headers: Any) -> None:
        self._trace.status = 200
        self.connection.settimeout(self._budget.remaining())
        self.send_response(200)
        self.send_header("X-Protoverta-Request-ID", self._trace.request_id)
        for name, value in self._context_headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self._forward_headers(upstream_headers)
        try:
            self.end_headers()
        except ConnectionError as exc:
            raise ClientDisconnected("Local HTTP client disconnected.") from exc

    def _trace_stream(self, decoder: Any) -> None:
        """Record how a stream that was relayed to its end turned out."""
        if getattr(decoder, "upstream_error", False):
            # The provider's failure event was passed on unchanged; the request failed although HTTP
            # said 200.
            self._trace.outcome = "upstream_http"
            self._trace.phase = "upstream"
            return
        truncated = (
            getattr(decoder, "reason", None) == "length"
            or "length" in getattr(decoder, "finish_reasons", {}).values()
            or getattr(decoder, "truncated", False)
        )
        self._trace.outcome = "truncated_output" if truncated else "success"
        self._trace.phase = "stream"
        if getattr(decoder, "omitted_reasoning", False):
            self._trace.feature = "reasoning_omitted"
        details = getattr(decoder, "usage_details", {})
        self._trace.usage(
            getattr(decoder, "input_tokens", None),
            getattr(decoder, "output_tokens", None),
            details.get("cached_input_tokens"),
            details.get("cache_creation_input_tokens"),
        )

    def _stream_failed(
        self, exc: Exception, pipeline: StreamTranscoder | StreamValidator, writer: StreamHeartbeatWriter
    ) -> None:
        """Report a broken stream as an HTTP error, or as an error event once it has started."""
        config = self.session.config
        unsupported = isinstance(exc, UnsupportedReasoningError | UnsupportedStreamFeatureError)
        violation = isinstance(exc, ToolPolicyViolation)
        phase: FailurePhase = "stream"
        feature: str | None = None
        status = 422 if unsupported else 504 if isinstance(exc, TimeoutError) else 502
        if isinstance(exc, UnsupportedReasoningError):
            feature = "reasoning"
            message = self._reasoning_message()
        elif isinstance(exc, UnsupportedStreamFeatureError):
            feature = exc.feature
            message = str(exc)
        elif violation:
            feature = "tool_policy"
            message = str(exc)
        else:
            explain = self._tolerant and type(exc) in (StreamError, EmptyAnswerError)
            message = f"upstream stream error: {(str(exc) if explain else '') or type(exc).__name__}"
        code, outcome = _classify_stream_failure(exc, feature)
        if violation:
            code, outcome = "tool_policy_violation", "invalid_response"
        elif isinstance(exc, UpstreamReportedError):
            # The provider's own message, bounded and secret-redacted.
            message, code, outcome = str(exc), "upstream_error", "upstream_http"
            status = exc.status if exc.status is not None and exc.status < 500 else 502
            if prompt_too_long(exc.status, {"error": {"type": exc.kind, "message": exc.detail}}):
                status, code = 400, "context_length_exceeded"
        self._trace.outcome = outcome
        self._trace.phase = "upstream" if isinstance(exc, UpstreamReportedError) else "stream"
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
        try:
            if not self._response_started:
                self._json(failure.status, failure.payload(self._protocol), self._retry_advice(exc, status))
                return
            if self._gemini is not None:
                # A 503 makes Antigravity CLI ask again; without an error it would keep the half answer.
                status = failure.status if self._is_pointless(exc, status) else 503
                writer.write(encode_gemini(gemini_error(status, failure.message)), final_error=True)
                return
            sequence = (
                pipeline.encoder.sequence if isinstance(pipeline, StreamTranscoder) else pipeline.decoder.sequence + 1
            )
            error = json.dumps(failure.stream_payload(self._protocol, sequence_number=max(0, sequence)))
            writer.write(encode_sse("error", error), final_error=True)
            self._trace.mark_first_payload()
        except (ConnectionError, TimeoutError):
            self._trace.outcome = "client_disconnected"

    def _reasoning_message(self) -> str:
        hint = (
            "Messages requires its own thinking/signature contract; use native Messages or a compatible Responses route."
            if self._protocol == Protocol.MESSAGES
            else "For unsigned Chat reasoning_content, enable public_reasoning explicitly on a Chat/Responses route; summaries, signed or encrypted state remain unsupported."
        )
        return (
            f"Upstream reasoning cannot be preserved on this route. {hint}"
            " Alternatively opt into reasoning_output='omit' to drop reasoning the client did not request."
            " No reasoning was dropped or given a fabricated signature."
        )

    def _retry_advice(self, exc: Exception, status: int) -> dict[str, str] | None:
        """Whether the client should repeat a request whose stream never started."""
        if isinstance(exc, EmptyAnswerError):
            # Asking again may help, and a second empty answer is accepted.
            return {"x-should-retry": "true"}
        # With a retry policy the gateway has already retried.
        return _DO_NOT_RETRY if self._is_pointless(exc, status) or self.session.retry_policy is not None else None

    @staticmethod
    def _is_pointless(exc: Exception, status: int) -> bool:
        """Whether the same request would fail in the same way."""
        return isinstance(
            exc,
            ToolPolicyViolation
            | UnsupportedReasoningError
            | UnsupportedStreamFeatureError
            | StreamLimitError
            | DeadlineExceeded,
        ) or (isinstance(exc, UpstreamReportedError) and 400 <= status < 500 and status not in (408, 409, 429))
