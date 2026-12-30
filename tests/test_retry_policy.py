"""Error classes and the gateway's error-class retry policy; loopback only."""

import io
import json
import socket
import threading
import time
from contextlib import contextmanager
from email.message import Message
from urllib.error import HTTPError, URLError

import pytest

from protoverta.core import Protocol
from protoverta.error_classes import DEFAULT_RETRY_CLASSES, RetryPolicy, classify, describe, named_wait, other_apis
from protoverta.retry import RetryRun, RetryState, _stream_verdict, read_until_output
from protoverta.server import GatewayConfig, GatewayHTTPServer, make_handler
from protoverta.sse import SSEEvent

# Messages seen from real providers (2026-11-07 .. 2026-11-10 live checks).
AZURE = {
    "error": {
        "message": "The requested item was created under a different Azure OpenAI resource.",
        "type": "invalid_request_error",
    }
}
AGENTROUTER_NO_CHANNEL = {
    "error": {
        "message": "当前分组 default 下对于模型 no-such-model 无可用渠道 (request id: x)",
        "type": "new_api_error",
    }
}
OPENROUTER_BAD_MODEL = {
    "error": {"message": "nonexistent-vendor/no-such-model-xyz is not a valid model ID", "code": 400}
}
AGENTROUTER_CLIENT = {"error": {"message": "unauthorized client detected, contact support", "type": "new_api_error"}}
NIM_REQUIRED = {"error": {"message": "model field is required", "type": "invalid_request_error"}}
OPENROUTER_MESSAGES_400 = {
    "type": "error",
    "error": {"type": "invalid_request_error", "message": "Invalid Anthropic Messages API request"},
}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, AZURE, "backend_mismatch"),
        (503, AGENTROUTER_NO_CHANNEL, "overloaded"),
        (400, OPENROUTER_BAD_MODEL, "model_not_found"),
        (401, AGENTROUTER_CLIENT, "auth"),
        (403, {"error": {"message": "Your input was flagged by the safety system"}}, "content_policy"),
        (422, {"error": {"message": "input rejected by content safety screening"}}, "content_policy"),
        (503, {"error": {"message": "content safety screening is temporarily unavailable"}}, "overloaded"),
        (400, NIM_REQUIRED, "invalid_request"),
        (
            400,
            {"error": {"message": "[1210][Invalid API parameter, please check the documentation.]"}},
            "invalid_request",
        ),
        (400, OPENROUTER_MESSAGES_400, "invalid_request"),
        (429, {"error": {"message": "too many tokens per minute"}}, "rate_limit"),
        (
            429,
            {"error": {"message": "Rate limit exceeded: free-models-per-day-high-balance. ", "code": 429}},
            "billing",
        ),
        (429, {"error": {"message": "Daily limit reached"}}, "billing"),
        (429, {"error": {"message": "Quota exceeded", "code": "insufficient_quota"}}, "billing"),
        (403, {"error": {"message": "Insufficient balance"}}, "billing"),
        (403, {"error": {"message": "quota is used up", "code": "insufficient_user_quota"}}, "billing"),
        (401, {"error": {"message": "用户额度不足, 剩余额度: 0", "type": "new_api_error"}}, "billing"),
        (403, {"error": {"message": "insufficient permissions"}}, "auth"),
        (
            429,
            {"error": {"message": "Limit on tokens per day (TPD) reached. Please try again in 7m12s."}},
            "rate_limit",
        ),
        (429, {"error": {"message": "Rate limit exceeded: free-models-per-min."}}, "rate_limit"),
        (
            429,
            {
                "error": {
                    "message": "You've used this period's free allowance. Your next rolling 7-day period starts on 31 Dec."
                }
            },
            "billing",
        ),
        (429, {"error": {"message": "Free tier limit reached"}}, "billing"),
        (429, {"error": {"message": "Your free quota is exhausted"}}, "billing"),
        (429, {"error": {"message": "Quota exceeded for requests per minute"}}, "rate_limit"),
        (429, {"error": {"message": "You exceeded your current quota. Please retry in 21s."}}, "rate_limit"),
        (429, {"error": {"message": "Model is rate-limited. Add your own key to use your own limits"}}, "rate_limit"),
        (402, {"error": {"message": "Payment required"}}, "billing"),
        (400, {"error": {"message": "insufficient credits for this request"}}, "billing"),
        (400, {"error": {"message": "This model's maximum context length is 128000 tokens"}}, "context_length"),
        (404, {"error": {"message": "Not found"}}, "model_not_found"),
        (500, {"type": "error", "error": {"type": "api_error", "message": "Internal server error"}}, "server"),
        (529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}, "overloaded"),
        (418, b"<html>teapot</html>", "unknown"),
        (400, {"error": {"type": "api_error", "message": "upstream said no"}}, "unknown"),
    ],
)
def test_real_provider_errors_are_classified(status, body, expected):
    raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
    assert classify(status, raw) == expected


@pytest.mark.parametrize("status", [405, 406, 410, 411, 414, 415, 417, 431, 451, 501, 505])
def test_a_status_that_will_not_change_is_not_retried(status):
    assert not RetryPolicy().retryable(classify(status, b"no"), status)


@pytest.mark.parametrize(
    ("status", "body", "kind", "words"),
    [
        # NVIDIA NIM, 2026-12-25: the session hung on a model that had been removed.
        (
            410,
            {
                "type": "about:blank",
                "title": "Gone",
                "status": 410,
                "detail": "The model 'a/b' has reached its end of life on 2026-10-03 and is no longer available.",
            },
            "model_not_found",
            "end of life",
        ),
        (400, {"error": {"message": "The model x has been decommissioned"}}, "model_not_found", "decommissioned"),
        (422, {"detail": [{"loc": ["body"], "msg": "field is required"}]}, "invalid_request", "field is required"),
        (400, {"code": 1001, "msg": "unknown model"}, "model_not_found", "unknown model"),
    ],
)
def test_other_error_shapes_are_read(status, body, kind, words):
    raw = json.dumps(body).encode()
    assert classify(status, raw) == kind
    assert words in describe(kind, status, raw)


def test_a_web_page_is_not_quoted_in_the_log():
    assert (
        describe("server", 502, b"\n<!DOCTYPE html><html><title>502 Bad Gateway</title></html>") == "server (HTTP 502)"
    )


def test_stream_and_transport_failures():
    assert classify(None, transport=True) == "network"
    assert classify(None, None, stream_before_output=True) == "stream_interrupted"
    failed = {
        "type": "response.failed",
        "response": {"status": "failed", "error": {"code": "server_error", "message": "backend busy"}},
    }
    assert classify(None, json.dumps(failed), stream_before_output=True) == "server"


def test_policy_from_config_table():
    assert RetryPolicy.from_mapping({}).retry_classes == DEFAULT_RETRY_CLASSES
    policy = RetryPolicy.from_mapping(
        {
            "max_retries": 3,
            "delay_seconds": 5,
            "retry_classes": ["auth"],
            "no_retry_classes": ["unknown"],
            "skip_status": [418],
        }
    )
    assert policy.max_retries == 3 and policy.delay_seconds == 5
    assert "auth" in policy.retry_classes and "unknown" not in policy.retry_classes
    assert not policy.retryable("server", 418)
    for bad in (
        {"max_retries": -1},
        {"delay_seconds": 4000},
        {"retry_classes": ["nope"]},
        {"enabled": 1},
        {"surprise": 1},
        {"skip_status": "429"},
    ):
        with pytest.raises(ValueError):
            RetryPolicy.from_mapping(bad)


def test_retry_hints_and_delay():
    policy = RetryPolicy(delay_seconds=60, jitter=0.2, random=lambda: 1.0)
    assert not policy.retryable("server", 500, {"x-should-retry": "false"})
    assert policy.retryable("auth", 401, {"x-should-retry": "true"})
    assert not policy.retryable("auth", 401)
    assert policy.delay() == pytest.approx(72)
    assert policy.delay(retry_after=120) == 120
    assert [policy.delay(10, retries) for retries in range(5)] == [10, 20, 40, pytest.approx(72), pytest.approx(72)]
    assert policy.delay(retry_after=0) == 5
    assert RetryPolicy(delay_seconds=0).delay(0) == 0
    assert not RetryPolicy(enabled=False).retryable("server", 500)


@pytest.mark.parametrize(
    ("message", "seconds"),
    [
        ("All slots are busy. Please retry in 10 seconds (exponential backoff if it repeats).", 10),
        ("Rate limit reached. Please try again in 1m30.5s.", 90.5),
        ("Please try again in 120ms. Visit the limits page.", 0.12),
        ("Try again after 2 hours", 7200),
        ("Retry in 250 milliseconds", 0.25),
        ("Please try again in a moment", None),
        ("retry in 3 steps", None),
        ("", None),
    ],
)
def test_waits_named_in_the_message(message, seconds):
    assert named_wait(message) == (None if seconds is None else pytest.approx(seconds))


def test_the_description_beside_a_generic_message_is_read():
    body = {"code": 529, "message": "Server error", "description": "Server overloaded. Please retry in 10 seconds."}
    waits = []
    run = RetryRun(RetryPolicy(jitter=0), RetryState(), None, waits.append)
    while run.again(classify(529, body), describe("overloaded", 529, body), status=529):
        pass
    assert waits == [10, 20, 40] + [60] * 7


# --- Gateway integration -------------------------------------------------

CHAT_OK = b'{"model":"m","choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}'


def http_error(status, body, headers=None):
    message = Message()
    for name, value in (headers or {"Content-Type": "application/json"}).items():
        message[name] = value
    raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
    return HTTPError("https://example.invalid/v1", status, "error", message, io.BytesIO(raw))


class Upstream:
    """Scripted upstream: each call returns or raises the next reply (the last repeats)."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def __call__(self, request, *, timeout):
        self.calls += 1
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        reply = reply() if callable(reply) else reply
        if isinstance(reply, BaseException):
            raise reply
        return io.BytesIO(reply)


@contextmanager
def gateway(upstream, protocol=Protocol.CHAT, logs=None, **policy):
    config = GatewayConfig(
        protocol,
        "https://example.invalid/v1",
        "upstream-key",
        "local",
        retry_policy=RetryPolicy(**{"delay_seconds": 0, "jitter": 0, **policy}),
        retry_log=logs.append if logs is not None else None,
    )
    server = GatewayHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def call(address, path, body):
    raw = json.dumps(body).encode()
    with socket.create_connection(address, timeout=10) as client:
        client.sendall(
            f"POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer local\r\nContent-Type: application/json\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n".encode()
            + raw
        )
        chunks = []
        while chunk := client.recv(65536):
            chunks.append(chunk)
    head, _, payload = b"".join(chunks).partition(b"\r\n\r\n")
    head = head.decode("latin-1")
    return int(head.split()[1]), head.lower(), payload


CHAT_REQUEST = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def test_retryable_http_error_is_resent_until_success():
    logs = []
    upstream = Upstream(lambda: http_error(400, AZURE), lambda: http_error(503, AGENTROUTER_NO_CHANNEL), CHAT_OK)
    with gateway(upstream, logs=logs) as address:
        status, _, payload = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert status == 200 and json.loads(payload)["choices"][0]["message"]["content"] == "ok"
    assert upstream.calls == 3
    assert any("backend_mismatch (HTTP 400)" in line and "retry 1/10" in line for line in logs)
    assert any("succeeded after 2 retries" in line for line in logs)


def test_upstream_retry_hint_overrides_the_class():
    # An explicit upstream ``x-should-retry: true`` makes even a 401 retryable.
    upstream = Upstream(
        lambda: http_error(401, AGENTROUTER_CLIENT, {"Content-Type": "application/json", "x-should-retry": "true"}),
        CHAT_OK,
    )
    with gateway(upstream) as address:
        status, _, _ = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert (status, upstream.calls) == (200, 2)


def test_deterministic_errors_are_not_retried_and_marked_final():
    upstream = Upstream(lambda: http_error(400, OPENROUTER_BAD_MODEL), CHAT_OK)
    with gateway(upstream) as address:
        status, head, payload = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert (status, upstream.calls) == (400, 1)
    assert "x-should-retry: false" in head
    assert "not a valid model id" in payload.decode().lower()


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (b'{"title":"Gone","status":410,"detail":"The model has reached its end of life."}', "end of life"),
        (b"model switched off", "model switched off"),
        (b"<html><body>Gone</body></html>", "upstream HTTP 410"),
        (b"", "upstream HTTP 410"),
    ],
)
def test_the_reason_reaches_the_client_whatever_its_form(raw, shown):
    with gateway(Upstream(http_error(410, raw))) as address:
        status, _, answer = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert status == 410
    assert shown in json.loads(answer)["error"]["message"]


def test_an_unknown_error_that_never_changes_is_given_up_early():
    upstream = Upstream(lambda: http_error(400, {"error": {"message": f"Kaputt (request {upstream.calls}a7)"}}))
    with gateway(upstream) as address:
        status, _, payload = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert (status, upstream.calls) == (400, 3)
    assert b"Kaputt" in payload


def test_an_unknown_error_that_changes_is_retried():
    replies = [http_error(400, {"error": {"message": word}}) for word in ("one", "two", "three", "four")]
    upstream = Upstream(*replies, CHAT_OK)
    with gateway(upstream) as address:
        status, _, _ = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert (status, upstream.calls) == (200, 5)


def test_a_chat_chunk_that_says_there_is_no_error_is_not_a_failure():
    event = SSEEvent("message", '{"error":null,"choices":[{"delta":{"content":"hi"}}]}')
    assert _stream_verdict("chat", event) == "ok"


def test_exhausted_retries_return_the_last_error_and_open_a_give_up_window():
    logs = []
    upstream = Upstream(lambda: http_error(503, AGENTROUTER_NO_CHANNEL))
    with gateway(upstream, logs=logs, max_retries=2) as address:
        status, head, _ = call(address, "/v1/chat/completions", CHAT_REQUEST)
        assert (status, upstream.calls) == (503, 3)
        assert "x-should-retry: false" in head
        # The CLI resends at once: answered without another retry cycle.
        status, _, _ = call(address, "/v1/chat/completions", CHAT_REQUEST)
        assert (status, upstream.calls) == (503, 4)
    assert any("gave up after 2 retries" in line for line in logs)
    assert any("passed through" in line for line in logs)


def test_network_failure_is_retried():
    upstream = Upstream(URLError(ConnectionRefusedError("refused")), CHAT_OK)
    with gateway(upstream) as address:
        status, _, _ = call(address, "/v1/chat/completions", CHAT_REQUEST)
    assert (status, upstream.calls) == (200, 2)


def sse(*events):
    return b"".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events)


CREATED = {
    "type": "response.created",
    "response": {"id": "r", "object": "response", "status": "in_progress", "model": "m", "output": []},
}
FAILED = {
    "type": "response.failed",
    "response": {"id": "r", "status": "failed", "error": {"code": "server_error", "message": "backend busy"}},
}


def test_stream_failing_before_output_is_retried_on_a_native_route(monkeypatch):
    from protoverta import gateway_handler

    good = sse(
        CREATED,
        {"type": "response.output_text.delta", "item_id": "m", "output_index": 0, "content_index": 0, "delta": "PONG"},
    )
    upstream = Upstream(sse(CREATED, FAILED), b"", good)
    # The native validator would reject this deliberately short stream; only
    # the retry decision is under test, so let it pass bytes through.
    monkeypatch.setattr(gateway_handler, "StreamValidator", _PassThrough)
    with gateway(upstream, Protocol.RESPONSES) as address:
        status, _, payload = call(address, "/v1/responses", {"model": "m", "input": "hi", "stream": True})
    assert status == 200 and upstream.calls == 3
    assert b"PONG" in payload and b"backend busy" not in payload


class _PassThrough:
    def __init__(self, *args, **kwargs):
        from protoverta.resources import StreamLimits

        self.limits = StreamLimits()
        self.has_payload = True
        self.decoder = type("Decoder", (), {"sequence": 0})()

    def feed(self, chunk):
        self.limits.progress += 1
        return chunk

    def finish(self):
        return b""


def test_a_server_that_ignores_streaming_is_read_at_the_first_attempt():
    error = json.dumps({"error": {"message": "model is overloaded"}}).encode()
    upstream = Upstream(error, CHAT_OK)
    config = GatewayConfig(
        Protocol.CHAT,
        "https://example.invalid/v1",
        "upstream-key",
        "local",
        retry_policy=RetryPolicy(delay_seconds=0, jitter=0),
        client_profile="codex",
        messages_usage_policy="deferred",
    )
    server = GatewayHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream))
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        status, _, payload = call(server.server_address, "/v1/responses", {"model": "m", "input": "hi", "stream": True})
    finally:
        server.shutdown()
        server.server_close()
    assert status == 200 and b"response.completed" in payload
    assert upstream.calls == 2  # The error is retried, the answer is not.


@pytest.mark.parametrize(
    ("body", "verdict"),
    [(b"", "ended"), (b"<html>", "ended"), (b"[]", "ended"), (b'{"id": 1}', "ok"), (b'{"error": "busy"}', "failed")],
)
def test_the_verdict_on_a_body_without_events(body, verdict):
    chunks = iter([body, b""])
    assert read_until_output(lambda: next(chunks), "chat", 1000)[1] == verdict


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_tried_again(status):
    assert classify(status, b"") == "invalid_request"


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "auth"), (402, "billing"), (408, "network"), (429, "rate_limit"), (529, "overloaded")],
)
def test_statuses_that_never_speak_about_the_api(status, expected):
    refusal = {"error": {"message": "The model m is only available via the /v1/responses endpoint"}}
    assert classify(status, refusal) == expected
    assert other_apis(status, refusal, "chat") == ()
    assert other_apis(400, refusal, "chat") == ("responses",)


def test_a_long_odd_message_is_classified_quickly():
    started = time.monotonic()
    for text in ("insufficient_" * 1000, "insufficient_" + "_" * 9000, "insufficient_" + "a_" * 6000):
        assert classify(403, {"error": {"message": text}}) == "auth"
    assert time.monotonic() - started < 1


def test_a_request_the_server_cannot_read_is_not_an_unknown_failure():
    message = "Failed to deserialize the JSON body into the target type: data did not match any variant"
    assert classify(400, {"error": {"message": message}}) == "invalid_request"
