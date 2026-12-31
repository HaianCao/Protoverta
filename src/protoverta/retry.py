"""Bounded pre-response retries; never replay a partially delivered stream."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import math
import re
import threading
import time
from collections.abc import Callable
from email.message import Message
from email.utils import parsedate_to_datetime
from functools import partial
from http.client import HTTPException
from typing import TYPE_CHECKING, Any, Protocol, Self, TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request

from .cli_notices import MOST_NOTICES, SHORTEST_NOTICE, ClientWait, wait_message
from .compression import uncompressed
from .error_classes import ErrorClass, RetryPolicy, classify, describe, named_wait, other_apis
from .resources import ClientDisconnected, DeadlineExceeded, NoAnswer
from .sse import SSEParser

if TYPE_CHECKING:
    from .adaptation import AdaptedRequest


class RetryHeaders(Protocol):
    """Anything with a case-insensitive ``get`` for response headers."""

    def get(self, key: str) -> str | None: ...


class RetryBudget(Protocol):
    """The part of a request budget retries use: time left and an interruptible wait."""

    def remaining(self) -> float: ...
    def wait(self, seconds: float) -> None: ...


class Admission(Protocol):
    """The part of a shared admission budget retries use."""

    def acquire(self) -> str: ...
    def release(self, identifier: str | None) -> None: ...
    def cooldown(self, seconds: float) -> None: ...


ResponseT_co = TypeVar("ResponseT_co", covariant=True)


class UpstreamOpener(Protocol[ResponseT_co]):
    """A callable that opens one upstream request with a timeout."""

    def __call__(self, request: Request, *, timeout: float) -> ResponseT_co: ...


#: The share of ``progress_timeout`` after which a first attempt without a single byte is abandoned.
_FIRST_PATIENCE = 0.4
#: Retries for an unknown error that never changes; a passing problem ends or changes sooner.
_MOST_SAME_UNKNOWN = 2
#: Request IDs, times and counters inside an error text.
_VARYING = re.compile(r"\b[\w-]*\d[\w-]*\b")
#: Seconds a CLI may wait silently before it asks again.
_LONGEST_CLIENT_WAIT = 60.0
_MOST_HANDED_BACK = 32
#: A client that comes back later than this after the wait asks something new.
_FORGET_SECONDS = 120.0
#: What is left of a wait when Claude Code comes back is shown again from this length on.
_WORTH_REPEATING = 15.0


def retry_after(headers: RetryHeaders | None, *, now: float | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta seconds or an HTTP date), or ``None``."""
    raw = headers.get("Retry-After") if headers else None
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (ValueError, TypeError):
        try:
            seconds = parsedate_to_datetime(raw).timestamp() - (time.time() if now is None else now)
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def useful_to_client(name: str, value: str) -> bool:
    """Whether a CLI should see this header of a failure that is not retried any more.

    Codex sleeps as long as ``Retry-After`` says without a word to the user, and
    a used-up allowance can name hours.
    """
    return name.lower() != "retry-after" or (retry_after({"Retry-After": value}) or 0) <= _LONGEST_CLIENT_WAIT


def open_with_retry(
    opener: UpstreamOpener[ResponseT_co],
    request: Request,
    budget: RetryBudget,
    *,
    attempts: int = 1,
    max_wait: float = 5.0,
    admission: Admission | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[ResponseT_co, str | None]:
    """Retry only explicit transient HTTP rejection before response/body delivery.

    Transport errors are not retried: whether a generation reached upstream is
    unknown. Each explicit retry consumes a new shared admission attempt.
    """
    for index in range(attempts):
        lease = admission.acquire() if admission else None
        try:
            response = uncompressed(opener(request, timeout=budget.remaining()))
            return response, lease
        except HTTPError as exc:
            delay = retry_after(exc.headers)
            should_retry = exc.headers.get("x-should-retry", "").strip().lower() if exc.headers else ""
            if admission:
                try:
                    try:
                        if exc.code in (429, 503) and delay is not None:
                            admission.cooldown(delay)
                    finally:
                        admission.release(lease)
                except BaseException:
                    exc.close()
                    raise
            if index + 1 >= attempts or exc.code not in (429, 502, 503, 504) or should_retry == "false":
                raise
            delay = delay if delay is not None else min(max_wait, 0.25 * 2**index)
            try:
                remaining = budget.remaining()
            except BaseException:
                exc.close()
                raise
            if delay > max_wait or delay >= remaining:
                raise
            exc.close()
            (sleep or budget.wait)(delay)
        except BaseException:
            if admission:
                admission.release(lease)
            raise
    raise AssertionError("unreachable retry state")


# --- Error-class retry policy (``GatewayConfig.retry_policy``) -------------

_PENDING_EVENTS = {
    "responses": frozenset({"response.created", "response.in_progress", "response.queued"}),
    "messages": frozenset({"message_start", "ping"}),
}
_FAILED_EVENTS = {"responses": frozenset({"error", "response.failed"}), "messages": frozenset({"error"})}
_CHAT_OUTPUT_FIELDS = ("content", "tool_calls", "function_call", "refusal", "reasoning_content", "reasoning")
_ERROR_BODY_BYTES = 65536


class RetryState:
    """Per-gateway memory of the last give-up.

    A CLI may resend a request right after the gateway gave up on it (its own
    reconnect, or Claude Code resending a 400 with fewer features). For a short
    window those follow-ups are answered at once instead of running another
    full retry cycle each.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.gave_up_at: float | None = None
        #: Requests handed back to the client for the time of a wait, oldest first.
        self._handed_back: dict[str, RetryRun] = {}
        self._lock = threading.Lock()

    def hand_back(self, key: str, run: RetryRun) -> None:
        with self._lock:
            self._handed_back.pop(key, None)
            while len(self._handed_back) >= _MOST_HANDED_BACK:
                del self._handed_back[next(iter(self._handed_back))]
            self._handed_back[key] = run

    def come_back(self, key: Callable[[], str]) -> RetryRun | None:
        """The attempts so far, when the client sends a request again that was handed back."""
        with self._lock:
            run = self._handed_back.pop(key(), None) if self._handed_back else None
        return run if run is not None and self.clock() - run.due < _FORGET_SECONDS else None

    def may_retry(self, window: float) -> bool:
        gave_up = self.gave_up_at
        return gave_up is None or self.clock() - gave_up > window

    def give_up(self) -> None:
        self.gave_up_at = self.clock()

    def succeeded(self) -> None:
        self.gave_up_at = None


class PrefixedResponse:
    """An upstream response whose first bytes were read to decide on a retry."""

    def __init__(self, response: Any, prefix: bytes) -> None:
        self._response = response
        self._prefix = bytearray(prefix)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def read1(self, size: int = -1) -> bytes:
        if self._prefix:
            count = len(self._prefix) if size is None or size < 0 else size
            chunk = bytes(self._prefix[:count])
            del self._prefix[:count]
            return chunk
        reader = getattr(self._response, "read1", None) or self._response.read
        result: bytes = reader(size)
        return result

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            rest: bytes = self._response.read()
            data = bytes(self._prefix) + rest
            self._prefix.clear()
            return data
        if self._prefix:
            return self.read1(size)
        result: bytes = self._response.read(size)
        return result

    def close(self) -> None:
        self._response.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _stream_verdict(protocol: str, event: Any) -> str:
    """``pending``, ``ok`` (output started), ``failed`` or ``ended`` for one SSE event."""
    if event.data == "[DONE]":
        return "ended"
    try:
        payload = json.loads(event.data)
    except ValueError:
        return "ok"  # Not ours to judge; the stream validator reports it.
    if not isinstance(payload, dict):
        return "ok"
    if protocol == "chat":
        if payload.get("error"):
            return "failed"
        choices = payload.get("choices")
        for choice in choices if isinstance(choices, list) else []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if choice.get("finish_reason") or (
                isinstance(delta, dict) and any(delta.get(key) for key in _CHAT_OUTPUT_FIELDS)
            ):
                return "ok"
        return "pending"
    kind = event.event if event.event and event.event != "message" else payload.get("type")
    if kind in _FAILED_EVENTS.get(protocol, frozenset()):
        return "failed"
    return "pending" if kind in _PENDING_EVENTS.get(protocol, frozenset()) else "ok"


def _plain_verdict(raw: bytes) -> tuple[str, str | None]:
    """The verdict for a body without events, from a server that ignored ``stream: true``."""
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return "ended", None
    if not isinstance(payload, dict):
        return "ended", None
    failed = payload.get("error") or payload.get("type") == "error"
    return ("failed", raw.decode("utf-8", "replace")) if failed else ("ok", None)


def read_until_output(read: Callable[[], bytes], protocol: str, limit: int) -> tuple[bytes, str, str | None]:
    """Read a stream until it produces output, fails or ends.

    Returns every byte read, the verdict (``ok``, ``failed`` or ``ended``) and the
    data of the event that failed.
    """
    parser = SSEParser(errors="replace")
    prefix = bytearray()
    events_seen = False
    while len(prefix) <= limit:
        chunk = read()
        if not chunk:
            return bytes(prefix), *(("ended", None) if events_seen else _plain_verdict(bytes(prefix)))
        prefix += chunk
        try:
            events = parser.feed(chunk)
        except ValueError:
            break  # Not ours to judge; the stream validator reports it.
        events_seen = events_seen or bool(events)
        for event in events:
            verdict = _stream_verdict(protocol, event)
            if verdict == "failed":
                return bytes(prefix), "failed", event.data
            if verdict in ("ok", "ended"):
                return bytes(prefix), verdict, None
    return bytes(prefix), "ok", None  # Large metadata-only start: the pipeline decides.


class RetryRun:
    """The attempts at one request: whether to make another, and what the log says.

    ``wait`` sleeps until the next attempt and may raise when the client is gone.
    ``time_left`` is the time the whole request still has.

    With ``client`` (``messages`` or ``responses``) and ``key``, a wait raises
    :class:`~protoverta.cli_notices.ClientWait` instead: the client shows the wait
    and sends the request again, which then goes on from ``RetryState.come_back``.
    """

    def __init__(
        self,
        policy: RetryPolicy,
        state: RetryState,
        log: Callable[[str], None] | None,
        wait: Callable[[float], None],
        *,
        time_left: Callable[[], float] = lambda: math.inf,
        client: str | None = None,
        key: Callable[[], str] | None = None,
        earlier: RetryRun | None = None,
    ) -> None:
        self.policy = policy
        self.state = state
        self.log = log
        self.wait = wait
        self.time_left = time_left
        self.client = client
        self.key = key
        self.retries: int = earlier.retries if earlier else 0
        self.waited: float = earlier.waited if earlier else 0.0
        self.notices: int = earlier.notices if earlier else 0
        self.due: float = earlier.due if earlier else 0.0
        #: The request as adapted so far; the caller sets and reads it.
        self.adapted: AdaptedRequest | None = earlier.adapted if earlier else None
        self._notice: tuple[ErrorClass, int | None, str] | None = earlier._notice if earlier else None
        self._last_unknown: str | None = earlier._last_unknown if earlier else None
        self._same_unknown: int = earlier._same_unknown if earlier else 0

    def _repeats_itself(self, error_class: ErrorClass, reason: str) -> bool:
        """Whether an error of unknown cause keeps coming back in the same words."""
        words = _VARYING.sub("", reason) if error_class == "unknown" else None
        self._same_unknown = self._same_unknown + 1 if words == self._last_unknown else 0
        self._last_unknown = words
        return words is not None and self._same_unknown >= _MOST_SAME_UNKNOWN

    def note(self, message: str) -> None:
        if self.log is not None:
            # Diagnostics must never fail a request.
            with contextlib.suppress(Exception):
                self.log(message)

    def again(
        self,
        error_class: ErrorClass,
        reason: str,
        *,
        status: int | None = None,
        headers: Any = None,
        at_once: bool = False,
    ) -> bool:
        """Wait and return True when the request should be sent again.

        ``at_once`` skips the wait after a provider that was silent: the client
        has waited long enough already.
        """
        policy = self.policy
        if self.retries >= policy.max_retries or not policy.retryable(error_class, status, headers):
            return False
        if self._repeats_itself(error_class, reason):
            return False
        if not self.state.may_retry(policy.give_up_window_seconds):
            return False
        asked = retry_after(headers)
        if asked is None:
            asked = named_wait(reason)
        delay = 0.0 if at_once else policy.delay(asked, self.retries)
        if self.waited + delay > policy.max_total_seconds or delay >= self.time_left() - 1:
            return False
        self.retries += 1
        self.note(f"{reason}; retry {self.retries}/{policy.max_retries} in {delay:.0f}s")
        self.waited += delay
        message = reason.partition("): ")[2]
        self._notice = (error_class, status, message)
        self.due = self.state.clock() + delay
        if delay >= SHORTEST_NOTICE:
            self._tell(delay)
        self.wait(delay)
        return True

    def _tell(self, seconds: float) -> None:
        """Hand the request back to a client that shows the wait."""
        if self.client is None or self.key is None or self._notice is None:
            return
        if self.notices >= MOST_NOTICES[self.client]:
            return
        self.notices += 1
        self.state.hand_back(self.key(), self)
        turn = f"{self.retries} of {self.policy.max_retries}"
        raise ClientWait(wait_message(*self._notice, seconds, turn), seconds)

    def finish_wait(self) -> None:
        """Wait for what is left when the client is back before the time."""
        left = self.due - self.state.clock()
        if left <= 0:
            return
        if self.client == "messages" and left >= _WORTH_REPEATING:
            self._tell(left)
        self.wait(left)

    def give_up(self, reason: str) -> None:
        if not self.state.may_retry(self.policy.give_up_window_seconds):
            self.note(f"{reason}; passed through (retries ran out moments ago)")
        elif self.retries:
            self.note(f"gave up after {self.retries} retries: {reason}")
            self.state.give_up()
        else:
            self.note(f"not retried: {reason}")

    def succeeded(self) -> None:
        self.state.succeeded()
        if self.retries:
            self.note(f"succeeded after {self.retries} retries")


def _final_error(exc: HTTPError, body: bytes, *, retried_here: bool = True) -> HTTPError:
    """The last provider error, readable again; not retryable if retries already ran here."""
    headers: Message = copy.copy(exc.headers) if exc.headers is not None else Message()
    if retried_here:
        del headers["x-should-retry"]
        headers["x-should-retry"] = "false"
    exc.close()
    return HTTPError(exc.url, exc.code, exc.msg, headers, io.BytesIO(body))


class ApiRefused(Exception):
    """The provider does not serve this model through the API of the request.

    ``apis`` are the others to try; empty when the API itself does not seem to exist.
    """

    def __init__(self, error: HTTPError, reason: str, apis: tuple[str, ...]) -> None:
        super().__init__(reason)
        self.error = error
        self.apis = apis


def _is_missing_api(status: int, body: bytes) -> bool:
    """Whether a provider answers like this at the address of an API it does not have."""
    return (status in (401, 403, 404, 405) or 300 <= status < 400) and classify(status, body) != "content_policy"


def _is_web_page(response: Any) -> bool:
    content_type = getattr(response, "headers", None) and response.headers.get("Content-Type")
    return isinstance(content_type, str) and content_type.lower().startswith("text/html")


def _is_local(exc: BaseException) -> bool:
    """Whether a time limit or the client ended the attempt, and not the provider."""
    cause = getattr(exc, "reason", exc)
    return isinstance(cause, DeadlineExceeded | NoAnswer | ClientDisconnected)


def open_with_policy(
    opener: UpstreamOpener[Any],
    request: Request,
    budget: Any,
    policy: RetryPolicy,
    protocol: str,
    *,
    streaming: bool,
    state: RetryState,
    admission: Admission | None = None,
    log: Callable[[str], None] | None = None,
    max_prefetch_bytes: int = 8 * 1024 * 1024,
    adapted: AdaptedRequest | None = None,
    client: str | None = None,
    key: Callable[[], str] | None = None,
    other_api: bool = False,
    unproven_api: bool = False,
) -> tuple[Any, str | None]:
    """Send ``request``, waiting and resending while the failure class is retryable.

    A stream is read until it produces output; a stream that fails or ends
    before that counts as a failed attempt. Output is never resent. The last
    failure reaches the caller unchanged except for ``x-should-retry: false``.
    A provider that goes silent before any output is asked once more, sooner when
    it sent nothing at all; a slow model gets the full time then. Other local
    deadlines and client disconnects are never retried. With ``adapted``,
    a request the provider refuses as invalid is resent without its optional parts.
    ``client`` and ``key`` let the client show the waits, see :class:`RetryRun`.
    With ``other_api``, a model the provider serves only through another API
    raises :class:`ApiRefused`. ``unproven_api`` does the same for an API that
    was only assumed and that the provider does not have.
    """
    asked_again = False
    response: Any = None
    lease: str | None = None

    def end_attempt() -> None:
        """Give back what the attempt holds; safe to call twice."""
        nonlocal response, lease
        ended, response = response, None
        held, lease = lease, None
        try:
            if ended is not None:
                ended.close()
        finally:
            if admission is not None and held is not None:
                admission.release(held)

    def wait(seconds: float) -> None:
        end_attempt()  # Others may use the slot meanwhile, and the client may leave.
        budget.wait(seconds)
        budget.progress()  # A deliberate wait is not a stalled provider.

    earlier = state.come_back(key) if key is not None else None
    run = RetryRun(
        policy,
        state,
        log,
        wait,
        time_left=lambda: budget.total_timeout - (budget.clock() - budget.started),
        client=client,
        key=key,
        earlier=earlier,
    )
    # The model may have moved to another API meanwhile, for which the request was converted anew.
    if earlier is not None and earlier.adapted is not None and earlier.adapted.adapter.protocol == protocol:
        adapted = earlier.adapted
        adapted.apply_to(request)
    run.adapted = adapted

    def ask_again(exc: BaseException) -> bool:
        """Whether to resend after the provider went silent."""
        nonlocal asked_again
        cause = getattr(exc, "reason", exc)
        if not isinstance(cause, NoAnswer) and getattr(cause, "kind", None) != "progress_timeout":
            return False
        reason = f"network (the provider sent no answer for {budget.clock() - budget.last_progress:.0f}s)"
        if streaming and not asked_again:
            asked_again = True
            budget.begin_attempt(None)
            if run.again("network", reason, at_once=True):
                return True
        run.give_up(reason)
        return False

    def adapt(status: int | None, body: object) -> bool:
        if adapted is None:
            return False
        again = adapted.refused(status, body)
        adapted.apply_to(request)  # Also when it only waits: pictures left out on trial may be back.
        return again

    def accept() -> None:
        if adapted is not None:
            adapted.accepted()
        run.succeeded()

    def read_chunk(response: Any) -> bytes:
        chunk: bytes = budget.read(response, 4096, streaming=True)
        budget.heard()
        return chunk

    def attempt() -> bool:
        """Open the request once; False to do it again."""
        nonlocal response, lease
        lease = admission.acquire() if admission else None
        if streaming and policy.enabled:
            budget.begin_attempt(None if asked_again else _FIRST_PATIENCE * budget.progress_timeout)
        try:
            response = uncompressed(opener(request, timeout=budget.remaining()))
        except HTTPError as exc:
            end_attempt()
            try:
                body = uncompressed(exc).read(_ERROR_BODY_BYTES) if exc.fp is not None else b""
            except (OSError, ValueError, HTTPException):
                body = b""
            exc.close()
            if other_api and (apis := other_apis(exc.code, body, protocol)):
                raise ApiRefused(_final_error(exc, body), describe("invalid_request", exc.code, body), apis) from None
            if unproven_api and _is_missing_api(exc.code, body):
                raise ApiRefused(
                    _final_error(exc, body), describe(classify(exc.code, body), exc.code, body), ()
                ) from None
            if adapt(exc.code, body):
                return False
            error_class = classify(exc.code, body)
            reason = describe(error_class, exc.code, body)
            if run.again(error_class, reason, status=exc.code, headers=exc.headers):
                return False
            run.give_up(reason)
            raise _final_error(exc, body, retried_here=policy.enabled) from None
        except (URLError, OSError, HTTPException) as exc:
            end_attempt()
            if ask_again(exc):
                return False
            if _is_local(exc):
                raise
            reason = f"network ({type(exc).__name__})"
            if run.again("network", reason):
                return False
            run.give_up(reason)
            raise
        if unproven_api and _is_web_page(response):
            missing = HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO())
            raise ApiRefused(missing, "model_not_found (the provider answered with a web page)", ())
        if not streaming:
            accept()
            return True
        try:
            prefix, verdict, data = read_until_output(partial(read_chunk, response), protocol, max_prefetch_bytes)
        except (OSError, HTTPException) as exc:
            if _is_local(exc):
                end_attempt()
                if ask_again(exc):
                    return False
                raise
            prefix, verdict, data = b"", "ended", None
        if verdict == "ok":
            accept()
            response = PrefixedResponse(response, prefix)
            return True
        if data and other_api and (apis := other_apis(None, data, protocol)):
            raise ApiRefused(
                HTTPError(request.full_url, 400, "Bad Request", Message(), io.BytesIO(data.encode())),
                describe("invalid_request", None, data),
                apis,
            )
        if data and adapt(None, data):
            end_attempt()
            return False
        error_class = classify(None, data, stream_before_output=True) if data else "stream_interrupted"
        reason = describe(error_class, None, data) if data else "stream_interrupted (stream ended before output)"
        if run.again(error_class, reason):
            return False
        run.give_up(reason)
        response = PrefixedResponse(response, prefix)
        return True

    try:
        if earlier is not None:
            run.finish_wait()
        while not attempt():
            pass
    except BaseException:
        end_attempt()
        raise
    return response, lease
