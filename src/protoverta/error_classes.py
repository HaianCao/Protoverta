"""Provider error classes and the retry policy built on them.

One classifier is shared by the gateway (``GatewayConfig.retry_policy``) and by
the launchers' direct-mode relay, so both decide the same way. Classification
uses the HTTP status, the structured ``error.type``/``error.code`` fields and a
small set of message patterns seen from real providers. It never changes what
the client receives; it only decides whether the same request is sent again.
"""

from __future__ import annotations

import json
import math
import random
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal

ErrorClass = Literal[
    "rate_limit",
    "overloaded",
    "server",
    "network",
    "stream_interrupted",
    "backend_mismatch",
    "auth",
    "billing",
    "model_not_found",
    "context_length",
    "content_policy",
    "invalid_request",
    "unknown",
]

ERROR_CLASSES: tuple[ErrorClass, ...] = (
    "rate_limit",
    "overloaded",
    "server",
    "network",
    "stream_interrupted",
    "backend_mismatch",
    "auth",
    "billing",
    "model_not_found",
    "context_length",
    "content_policy",
    "invalid_request",
    "unknown",
)

# Transient failures, and errors whose cause is not known: some of those pass as well.
DEFAULT_RETRY_CLASSES: frozenset[ErrorClass] = frozenset(
    {"rate_limit", "overloaded", "server", "network", "stream_interrupted", "backend_mismatch", "unknown"}
)

_TYPE_CLASSES: dict[str, ErrorClass] = {
    "rate_limit_error": "rate_limit",
    "rate_limit_exceeded": "rate_limit",
    "overloaded_error": "overloaded",
    "server_error": "server",
    "api_error": "server",
    "authentication_error": "auth",
    "permission_error": "auth",
    "invalid_api_key": "auth",
    "billing_error": "billing",
    "insufficient_quota": "billing",
    "model_not_found": "model_not_found",
    "not_found_error": "model_not_found",
    "context_length_exceeded": "context_length",
    "context_window_exceeded": "context_length",
    "request_too_large": "context_length",
    "content_filter": "content_policy",
    "content_policy_violation": "content_policy",
    "policy_refusal": "content_policy",
}

_CONTENT_POLICY = re.compile(r"content (filter|policy|management|safety)|safety (system|screening)|flagged")

# Ordered: the first matching pattern wins. Patterns are lower-case.
_MESSAGE_RULES: tuple[tuple[str, ErrorClass], ...] = (
    (r"different azure openai resource|created under a different|item with id .* not found", "backend_mismatch"),
    (
        r"unauthori[sz]ed client|invalid api key|incorrect api key|invalid x-api-key|api key (is )?(invalid|expired|revoked)",
        "auth",
    ),
    (
        r"insufficient (credits|quota|balance|funds)|payment required|out of credits|exceeded your current quota|billing",
        "billing",
    ),
    (
        r"context (length|window)|maximum context|too many tokens|prompt is too long|input is too long|max_tokens .* exceed",
        "context_length",
    ),
    (
        r"model .*(not found|does not exist|not available|is not supported|no longer (available|supported)|end of life|decommissioned|discontinued)|not a valid model|unknown model|no such model|invalid model",
        "model_not_found",
    ),
    (
        r"无可用渠道|no available (channel|provider|endpoint)|temporarily unavailable|overloaded|capacity|try again later",
        "overloaded",
    ),
    (r"rate.?limit|too many requests", "rate_limit"),
    (_CONTENT_POLICY.pattern, "content_policy"),
    (
        r"\bis required\b|extra inputs|unsupported (parameter|value|field)|invalid (type|value|request|json|(api )?parameter)|must be (a|an|one of)|unexpected value|failed to deserialize|did not match any variant",
        "invalid_request",
    ),
)
_MESSAGE_CLASSES: tuple[tuple[re.Pattern[str], ErrorClass], ...] = tuple(
    (re.compile(pattern), kind) for pattern, kind in _MESSAGE_RULES
)

_STATUS_CLASSES: dict[int, ErrorClass] = {
    401: "auth",
    403: "auth",
    402: "billing",
    404: "model_not_found",
    408: "network",
    409: "server",
    410: "model_not_found",
    413: "context_length",
    451: "auth",
    429: "rate_limit",
    500: "server",
    502: "server",
    503: "overloaded",
    504: "server",
    529: "overloaded",
    # Statements about the request or the address; the same request gets the same answer.
    **dict.fromkeys((301, 302, 303, 307, 308, 405, 406, 411, 414, 415, 417, 431, 501, 505), "invalid_request"),
}


# Many gateways refuse an account without credit with 401 or 403, as they refuse a wrong key.
_NO_CREDIT = re.compile(
    r"insufficient[ _](\w{1,20}[ _]){0,2}(credit|quota|balance|funds)|out of credit|额度不足|余额不足", re.IGNORECASE
)

# A used-up allowance answers 429 like a short burst limit, but waiting a minute
# does not help. When the provider names a wait itself, that wait counts.
_LONG_QUOTA = re.compile(r"\b(per[- _]?(day|week|month)|daily|weekly|monthly)\b")
_ALLOWANCE = r"(allowance|quota|free[- ](tier|usage|plan|credits?|limit)|trial)"
_SPENT = r"(used|reached|exceeded|exhausted|ran out|depleted|no (more|remaining))"
_USED_UP = re.compile(rf"\b{_SPENT}\b[^.]*\b{_ALLOWANCE}\b|\b{_ALLOWANCE}\b[^.]*\b{_SPENT}\b")
_SHORT_LIMIT = re.compile(r"\b(per[- _]?(second|minute|hour)|[rt]p[sm]|concurren\w+)\b")


#: The APIs a provider may offer, by protocol name, in the order they are tried.
_APIS = ("chat", "responses", "messages")
_API = r"(?:(chat)[ _/-]?completions?\b|/(responses|messages)\b|\b(responses|messages)[ _-](?:api|endpoint)\b)"
_NEGATION = r"(?:\bnot\b|\bcannot\b|n['\u2019]t\b|\bunsupported\b)"
# Only these words may stand between the negation, the API and the model, so that "does not
# support images in the messages API" is not read as a statement about the whole API.
_LINK = (
    r"(?:[\W_]+(?:support(?:s|ed)?|be|accessible|available|offered|served|usable|used|called|compatible|work"
    r"|currently|via|with|in|on|by|for|through|using|the|this|your|requested|selected|specified|v1)\b)*[\W_]*"
)
_WHOLE_API = r"(?![\W_]+(?:with|when|while|if|using|that)\b)"
_REFUSED_API = (
    re.compile(rf"\bmodel\b.{{0,200}}?{_NEGATION}{_LINK}{_API}{_WHOLE_API}", re.DOTALL),
    re.compile(
        rf"{_API}(?:[\W_]+(?:api|endpoint|operation|is|are|does|do|was)\b)*[\W_]*{_NEGATION}{_LINK}\bmodel\b", re.DOTALL
    ),
)
_ONLY_API = re.compile(rf"\bmodel\b.{{0,200}}?\bonly\b{_LINK}{_API}{_WHOLE_API}", re.DOTALL)
_NAMED_API = re.compile(_API)
_NEVER_ABOUT_THE_API = frozenset({401, 402, 408, 429, 529})
_LISTED_API = re.compile(r"\b(?:(chat)[ _/-]?completions?|(responses|messages))\b")
_LIST = re.compile(r"\b(?:any|one) of\b")


def _apis_left(message: str) -> tuple[str, ...]:
    """The APIs a refusal leaves for its model, best guess first; empty for any other error."""
    text = message.lower()
    if only := _ONLY_API.search(text):
        return tuple(filter(None, only.groups()))
    refused = next(filter(None, (pattern.search(text) for pattern in _REFUSED_API)), None)
    if refused is None:
        return ()
    name = next(filter(None, refused.groups()))
    rest = text[refused.end() :]
    names = _LISTED_API if _LIST.search(rest) else _NAMED_API
    offered = {next(filter(None, found.groups())) for found in names.finditer(rest)} - {name}
    return tuple(api for api in _APIS if (api in offered if offered else api != name))


def other_apis(status: int | None, body: object, current: str) -> tuple[str, ...]:
    """The APIs to try instead of ``current`` when a provider serves a model only through others.

    Empty when the error says something else. The wording decides, because providers
    send it with many statuses; ``status`` is None for an error inside a stream.
    """
    if status in _NEVER_ABOUT_THE_API:
        return ()
    return tuple(api for api in _apis_left(error_detail(body)[1]) if api != current)


def _allowance_used_up(kind: str, text: str) -> bool:
    if kind == "insufficient_quota":
        return True
    used_up = _LONG_QUOTA.search(text) or _USED_UP.search(text)
    return bool(used_up) and not _NAMED_WAIT.search(text) and not _SHORT_LIMIT.search(text)


_PROMPT_TOO_LONG = re.compile(
    r"context (length|window)|maximum context|too many (input )?tokens|(prompt|input) is too long|prompt_too_long"
)
_OUTPUT_LIMIT = re.compile(r"max_(completion_|output_)?tokens")
_CONTEXT_CODES = frozenset({"context_length_exceeded", "context_window_exceeded", "max_context_length_exceeded"})


#: With less room than this for the answer, the conversation has to be shortened.
SMALLEST_OUTPUT = 2048
_NUMBER = re.compile(r"\d[\d,]*")
_SUM = re.compile(r"(\d[\d,]*) \+ (\d[\d,]*) > (\d[\d,]*)")
_WINDOW = re.compile(r"context(?: (?:length|window|size|limit))?\D{0,40}(\d[\d,]*)")
LIMIT_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def _number(digits: str) -> int:
    return int(digits.replace(",", ""))


def asked_output(body: Mapping[str, object]) -> int | None:
    """The output limit a request in any of the three protocols sets."""
    return next((value for name in LIMIT_FIELDS if type(value := body.get(name)) is int), None)


def output_room(message: str, asked: int | None) -> int | None:
    """The output tokens that still fit beside the prompt, from a provider's refusal.

    Many servers add the prompt and the requested output limit, and refuse the
    request when the sum exceeds the context window. They name the window and
    either the prompt or the sum. None means that the message says no such thing.
    """
    text = message.lower()
    if asked is None:
        return None
    if found := _SUM.search(text):
        prompt, _, window = map(_number, found.groups())
        return window - prompt
    if not (found := _WINDOW.search(text)):
        return None
    window = _number(found[1])
    others = [number for number in map(_number, _NUMBER.findall(text)) if number not in (window, asked)]
    total = max((number for number in others if window < number < window + asked), default=None)
    if total is not None:
        return asked - (total - window)
    prompt = max((number for number in others if window - asked < number < window), default=0)
    return window - prompt if prompt else None


def prompt_too_long(status: int | None, body: object, asked: int | None = None) -> bool:
    """Whether the conversation itself no longer fits the model.

    Shortening the history helps only then, so an oversized *output* limit
    (``max_tokens``) and an unrelated status do not count. ``asked`` is the
    output limit of the request, for providers that count it with the prompt.
    """
    if status not in (None, 400, 413, 422):
        return False
    kind, message = error_detail(body)
    room = output_room(message, asked)
    if room is not None and room < SMALLEST_OUTPUT:
        return True
    text = message.lower()
    return kind in _CONTEXT_CODES or bool(_PROMPT_TOO_LONG.search(text) and not _OUTPUT_LIMIT.search(text))


_AMOUNT = re.compile(r"(\d{1,6}(?:\.\d{1,9})?)\s*(milli|ms|h|m|s)", re.IGNORECASE)
_NAMED_WAIT = re.compile(
    r"\b(?:retry|try again) (?:in|after) ((?:\d{1,6}(?:\.\d{1,9})?\s*"
    r"(?:milliseconds?|ms|hours?|h|minutes?|min|m|seconds?|sec|s)(?![a-z])\s*)+)",
    re.IGNORECASE,
)
_UNIT_SECONDS = {"milli": 0.001, "ms": 0.001, "s": 1, "m": 60, "h": 3600}


def _provider_reason(error: dict[object, object]) -> str:
    """The provider's own words, which OpenRouter puts beside a generic message."""
    metadata = error.get("metadata")
    raw = metadata.get("raw") if isinstance(metadata, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        decoded = json.loads(raw)
    except ValueError:
        return "" if raw.lstrip().startswith("<") else raw.strip()[:500]  # Not an HTML error page.
    if isinstance(decoded, dict):
        inner = decoded.get("error")
        source = inner if isinstance(inner, dict) else decoded
        for value in (source.get("message"), source.get("detail"), inner):
            if isinstance(value, str) and value:
                return value[:500]
    return ""


def _wording(error: dict[object, object]) -> str:
    """The message, also where servers put it that follow another convention."""
    for key in ("message", "msg", "detail", "title"):  # The last two are RFC 9457 and FastAPI.
        value = error.get(key)
        if isinstance(value, list):
            value = "; ".join(str(item["msg"]) for item in value if isinstance(item, dict) and "msg" in item)
        if isinstance(value, str) and value:
            return value[:2000]
    return ""


def error_detail(body: object) -> tuple[str, str]:
    """Return ``(type_or_code, message)`` from any common provider error shape."""
    payload: object = body
    if isinstance(body, bytes | bytearray):
        body = bytes(body[:65536]).decode("utf-8", "replace")
    if isinstance(body, str):
        try:
            payload = json.loads(body)  # Error bodies and SSE event data are usually JSON.
        except ValueError:
            return "", body[:2000]
    if isinstance(payload, str):
        return "", payload[:2000]
    if not isinstance(payload, dict):
        return "", ""
    error = payload.get("error")
    if isinstance(payload.get("response"), dict) and isinstance(payload["response"].get("error"), dict):
        error = payload["response"]["error"]  # Responses ``response.failed``.
    if isinstance(error, str):
        return "", error[:2000]
    if not isinstance(error, dict):
        error = payload
    kind = next((value for key in ("code", "type") if isinstance(value := error.get(key), str) and value), "")
    text = _wording(error)
    for reason in (_provider_reason(error), error.get("description")):
        if isinstance(reason, str) and reason and reason not in text:
            text = f"{text}: {reason[:500]}" if text else reason[:500]
    return kind.lower(), text


def named_wait(message: str) -> float | None:
    """Seconds from wording such as "try again in 1m30s", for providers without ``Retry-After``."""
    found = _NAMED_WAIT.search(message)
    if found is None:
        return None
    return sum(float(amount) * _UNIT_SECONDS[unit.lower()] for amount, unit in _AMOUNT.findall(found[1]))


def classify(
    status: int | None, body: object = None, *, transport: bool = False, stream_before_output: bool = False
) -> ErrorClass:
    """Classify one failed attempt.

    ``transport`` marks a connection failure (no HTTP answer); ``stream_before_output``
    marks a stream that failed or ended before producing any output.
    """
    if transport:
        return "network"
    kind, message = error_detail(body)
    text = message.lower()
    if status not in _NEVER_ABOUT_THE_API and _apis_left(message):
        return "invalid_request"
    # Statuses whose meaning is unambiguous win over message wording: a 429
    # "too many tokens per minute" is a rate limit, not a context overflow.
    if status in (401, 403):
        if _NO_CREDIT.search(kind) or _NO_CREDIT.search(text):
            return "billing"
        return "content_policy" if _CONTENT_POLICY.search(text) else "auth"
    if status == 429 and _allowance_used_up(kind, text):
        return "billing"
    if status in (402, 429, 529):
        return _STATUS_CLASSES[status]
    for pattern, error_class in _MESSAGE_CLASSES:
        if pattern.search(text):
            return error_class
    if kind in _TYPE_CLASSES:
        mapped = _TYPE_CLASSES[kind]
        # ``api_error``/``server_error`` say little on a 4xx; trust the status.
        if not (mapped == "server" and status is not None and 400 <= status < 500):
            return mapped
    if status is not None and status in _STATUS_CLASSES:
        return _STATUS_CLASSES[status]
    if stream_before_output:
        return "stream_interrupted"
    if status is not None and 500 <= status < 600:
        return "server"
    if status in (400, 422) and kind in ("invalid_request_error", "invalid_request"):
        # A structured "invalid request" whose wording matched no transient
        # pattern above (such as a backend mismatch) is the request itself.
        return "invalid_request"
    return "unknown"


def _bounded_int(value: object, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def _bounded_number(value: object, name: str, low: float, high: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise ValueError(f"{name} must be a number from {low} to {high}")
    return float(value)


def _classes(values: Iterable[object], name: str) -> frozenset[ErrorClass]:
    result: set[ErrorClass] = set()
    for value in values:
        if value not in ERROR_CLASSES:
            raise ValueError(f"{name} contains an unknown error class: {value!r}")
        result.add(value)
    return frozenset(result)


#: Seconds between attempts at least, whatever the provider names.
_SHORTEST_WAIT = 5.0


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How long to keep resending one request whose provider attempt failed.

    Attempts wait ``delay_seconds`` (± ``jitter`` as a fraction), or as long as
    the provider asks for. When that is shorter, each further retry waits twice
    as long, up to ``delay_seconds``. They stop after ``max_retries`` retries or
    ``max_total_seconds`` of waiting. ``skip_status`` keeps older configs
    working: those statuses are never retried whatever their class.
    """

    enabled: bool = True
    max_retries: int = 10
    delay_seconds: float = 60.0
    jitter: float = 0.2
    max_total_seconds: float = 1800.0
    retry_classes: frozenset[ErrorClass] = DEFAULT_RETRY_CLASSES
    skip_status: frozenset[int] = frozenset()
    give_up_window_seconds: float = 30.0
    random: Callable[[], float] = field(default=random.random, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("retry enabled must be a boolean")
        _bounded_int(self.max_retries, "max_retries", 0, 100)
        _bounded_number(self.delay_seconds, "delay_seconds", 0, 3600)
        _bounded_number(self.jitter, "jitter", 0, 1)
        _bounded_number(self.max_total_seconds, "max_total_seconds", 0, 86400)
        _bounded_number(self.give_up_window_seconds, "give_up_window_seconds", 0, 3600)
        object.__setattr__(self, "retry_classes", _classes(self.retry_classes, "retry_classes"))
        object.__setattr__(
            self, "skip_status", frozenset(_bounded_int(status, "skip_status", 400, 599) for status in self.skip_status)
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> RetryPolicy:
        """Build from a ``[retry]`` config table; unknown keys are rejected."""
        allowed = {
            "enabled",
            "max_retries",
            "delay_seconds",
            "jitter",
            "max_total_seconds",
            "retry_classes",
            "no_retry_classes",
            "skip_status",
        }
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"[retry] has unknown settings: {', '.join(sorted(unknown))}")
        classes = set(DEFAULT_RETRY_CLASSES)
        for key, add in (("retry_classes", True), ("no_retry_classes", False)):
            values = raw.get(key, [])
            if not isinstance(values, list):
                raise ValueError(f"{key} must be a list of error classes")  # noqa: TRY004 - config errors are ValueError
            chosen = _classes(values, key)
            classes = classes | chosen if add else classes - chosen
        statuses = raw.get("skip_status", [])
        if not isinstance(statuses, list):
            raise ValueError("skip_status must be a list of HTTP status codes")  # noqa: TRY004 - config errors are ValueError
        return cls(
            enabled=raw.get("enabled", True),  # type: ignore[arg-type]
            max_retries=raw.get("max_retries", 10),  # type: ignore[arg-type]
            delay_seconds=raw.get("delay_seconds", 60),  # type: ignore[arg-type]
            jitter=raw.get("jitter", 0.2),  # type: ignore[arg-type]
            max_total_seconds=raw.get("max_total_seconds", 1800),  # type: ignore[arg-type]
            retry_classes=frozenset(classes),
            skip_status=frozenset(statuses),
        )

    def retryable(
        self, error_class: ErrorClass, status: int | None = None, headers: Mapping[str, str] | None = None
    ) -> bool:
        if not self.enabled or self.max_retries == 0 or (status is not None and status in self.skip_status):
            return False
        hint = (headers.get("x-should-retry") or "").strip().lower() if headers is not None else ""
        if hint == "false":
            return False
        return hint == "true" or error_class in self.retry_classes

    def delay(self, retry_after: float | None = None, retries: int = 0) -> float:
        """Seconds before the next attempt, after ``retries`` earlier ones."""
        usual = self.delay_seconds * (1 + self.jitter * (2 * self.random() - 1))
        if retry_after is None:
            return usual
        if retry_after >= usual:
            return retry_after
        return min(usual, max(retry_after, _SHORTEST_WAIT) * 2.0 ** min(retries, 10))


def describe(error_class: ErrorClass, status: int | None, body: object) -> str:
    """One bounded log line: class, status and the provider's message."""
    _, message = error_detail(body)
    if message.lstrip().startswith("<"):
        message = ""  # An HTML error page.
    label = f"HTTP {status}" if status is not None else "no HTTP answer"
    return f"{error_class} ({label}){': ' + ' '.join(message.split())[:300] if message else ''}"
