"""Show the user of Claude Code or Codex what happens to a failing request.

Both CLIs draw the whole terminal and say nothing while a request is open. A
wait inside the gateway therefore looks like a model that thinks for minutes.
Each CLI has its own display for a failure it will try again, so the gateway
answers with such a failure before it waits, and goes on with the wait when the
same request comes back. The gateway alone still decides when to resend.

A failure that is final gets words that say what to do. Codex would otherwise
repeat the request five times and show the gateway's own address. Claude Code
would tell the user to log in to Anthropic when a provider refuses its key, and
to check the gateway when the provider has a problem.

Copilot CLI shows a failure only after its own five retries, so waits stay
inside the gateway for it. It would also name its own environment variables when
a provider refuses the key. Antigravity CLI shows no reason while it retries, so
waits stay inside the gateway for it too.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

from .error_classes import ErrorClass, classify, error_detail
from .sse import encode_sse

#: How often one request may be handed back; after that the wait is silent.
#: Both CLIs stop on their own after a number of failures (Claude Code 10, Codex as configured).
MOST_NOTICES = {"messages": 8, "responses": 6}
#: Codex must reconnect more often than it is told to wait.
CODEX_STREAM_RETRIES = MOST_NOTICES["responses"] + 3
#: A shorter wait is over before anybody wonders.
SHORTEST_NOTICE = 3.0
#: Claude Code gives up at once when it is asked to wait longer.
LONGEST_CLAUDE_WAIT = 60

_WHAT: dict[ErrorClass, str] = {
    "rate_limit": "The provider received too many requests",
    "overloaded": "The model is busy",
    "server": "The provider has a problem",
    "network": "The provider cannot be reached",
    "stream_interrupted": "The provider stopped before it answered",
    "backend_mismatch": "The provider lost its place in this conversation",
    "auth": "The provider refused the API key or this kind of connection",
    "billing": "The account has no credit or free requests left",
    "model_not_found": "The provider does not have this model",
    "context_length": "The request is too long for this model",
    "content_policy": "The provider's content filter blocked the request",
    "invalid_request": "The provider refused the request",
    "unknown": "The provider reported an error",
}
_WHAT_TO_DO: dict[ErrorClass, str] = {
    "rate_limit": "Wait a little, or choose another model.",
    "overloaded": "Try again later, or choose another model.",
    "server": "Try again later, or choose another model.",
    "network": "Check the internet connection and the provider's address in setup.",
    "stream_interrupted": "Try again, or choose another model.",
    "auth": "Check the key in setup.",
    "billing": "Top up, wait for the reset, or choose another provider.",
    "model_not_found": "Choose another model in setup.",
    "content_policy": "Word the request differently, or choose another model.",
    "invalid_request": "Choose another model or API type in setup.",
}
#: Failures that Claude Code and Copilot CLI do not repeat, or answer with a simpler request.
_CLIENT_KNOWS = frozenset({400, 404, 413, 422})
#: Phases in which the gateway itself refused the request; its message is complete.
_OWN_PHASES = frozenset({"request", "preflight", "admission", "response", "stream"})
_LONGEST_MESSAGE = 500


class ClientWait(Exception):
    """The client is to show ``message`` and send the request again after ``seconds``."""

    def __init__(self, message: str, seconds: float) -> None:
        super().__init__(message)
        self.message = message
        self.seconds = seconds


class Answer(NamedTuple):
    status: int
    content_type: str
    body: bytes
    headers: dict[str, str]


def shows_waits(request: Mapping[str, Any]) -> bool:
    """Whether the user watches this request.

    A request without tools is a side job, such as naming the conversation. The
    CLIs give those up after fewer failures, so they wait silently.
    """
    return request.get("stream") is True and bool(request.get("tools"))


def request_key(client: str, request: Mapping[str, Any]) -> str:
    """The same for a request that the client sends again; Codex changes its metadata."""
    parts = [client, request.get("model"), request.get("messages" if client == "messages" else "input")]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _provider_words(message: str) -> str:
    words = " ".join(message.split())
    return "" if words.startswith("<") else words[:_LONGEST_MESSAGE].rstrip(". ")


def explain(error_class: ErrorClass, status: int | None, message: str) -> str:
    """The failure in plain words, followed by the provider's own."""
    text = _WHAT[error_class] + (f" (HTTP {status})" if status is not None else "")
    words = _provider_words(message)
    return f"{text}: {words}." if words else f"{text}."


def wait_message(error_class: ErrorClass, status: int | None, message: str, seconds: float, turn: str) -> str:
    return f"{explain(error_class, status, message)} Next try in {math.ceil(seconds)}s ({turn})."


def _codex_failure(code: str, message: str) -> Answer:
    response = {
        "id": "resp_failed",
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "output": [],
    }
    failed = {**response, "status": "failed", "error": {"code": code, "message": message}}
    events = [("response.created", response), ("response.failed", failed)]
    body = b"".join(
        encode_sse(kind, json.dumps({"type": kind, "sequence_number": number, "response": value}))
        for number, (kind, value) in enumerate(events)
    )
    return Answer(200, "text/event-stream; charset=utf-8", body, {})


def _claude_failure(status: int, kind: str, message: str, headers: dict[str, str]) -> Answer:
    body = {"type": "error", "error": {"type": kind, "message": message}}
    return Answer(status, "application/json; charset=utf-8", json.dumps(body).encode(), headers)


def wait_answer(client: str, wait: ClientWait) -> Answer:
    """The failure that makes the client show the wait and come back."""
    if client == "messages":
        seconds = min(LONGEST_CLAUDE_WAIT, max(1, math.ceil(wait.seconds)))
        return _claude_failure(503, "api_error", wait.message, {"Retry-After": str(seconds), "x-should-retry": "true"})
    # Codex comes back at once and keeps the message on the screen while it waits for the answer.
    return _codex_failure("server_error", wait.message)


def _shown_at_once(protocol: str, status: int, message: str) -> Answer:
    # These CLIs repeat 429 and some 5xx, but show the message of a 422 at once.
    error = {"type": "invalid_request_error", "message": message}
    body = {"type": "error", "error": error} if protocol == "messages" else {"error": error}
    status = status if status in _CLIENT_KNOWS else 422
    return Answer(status, "application/json; charset=utf-8", json.dumps(body).encode(), {})


def failure_answer(client: str, status: int, raw: bytes, *, at_once: bool = False) -> Answer | None:
    """A final failure in the client's terms; None when the client shows it well as it is.

    ``client`` is the protocol it speaks. ``at_once`` is for CLIs that have no display of
    their own for a failure and would repeat it: Copilot CLI and Antigravity CLI.
    """
    _, message = error_detail(raw)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        payload = None
    detail = payload.get("error") if isinstance(payload, dict) else None
    code, phase = (detail.get("code"), detail.get("phase")) if isinstance(detail, dict) else (None, None)
    error_class = classify(status, raw)
    if error_class == "context_length" or code == "context_length_exceeded":
        return None  # The client compacts the conversation.
    if code == "upstream_transport" or (code == "upstream_timeout" and message.startswith("upstream transport error")):
        text = f"{explain('network', None, '')} {_WHAT_TO_DO['network']}"
    elif phase in _OWN_PHASES or code in ("upstream_timeout", "progress_timeout", "request_deadline"):
        text = message
    else:
        text = f"{explain(error_class, status, message)} {_WHAT_TO_DO.get(error_class, '')}".rstrip()
    if at_once:
        return _shown_at_once(client, status, text)
    if client == "responses":
        return _codex_failure("invalid_prompt", text)  # The one code after which Codex does not reconnect.
    if status in _CLIENT_KNOWS:
        return None
    return _claude_failure(422, "invalid_request_error", text, {"x-should-retry": "false"})
