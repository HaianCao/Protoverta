"""Claude Code and Codex show waits and final failures themselves when the gateway tells them."""

import io
import json
import threading
import time
from contextlib import contextmanager
from email.message import Message
from urllib.error import HTTPError, URLError

import pytest
from test_retry_policy import Upstream, call

from protoverta.cli_notices import MOST_NOTICES, ClientWait, failure_answer, request_key, shows_waits, wait_answer
from protoverta.core import Protocol
from protoverta.error_classes import RetryPolicy
from protoverta.retry import RetryRun, RetryState
from protoverta.server import GatewayConfig, GatewayHTTPServer, make_handler

TOOL = {"name": "shell", "description": "", "input_schema": {"type": "object", "properties": {}}}
CLAUDE = {
    "model": "m",
    "max_tokens": 100,
    "stream": True,
    "tools": [TOOL],
    "messages": [{"role": "user", "content": "hi"}],
}
CODEX = {
    "model": "m",
    "stream": True,
    "tools": [{"type": "function", "name": "shell", "parameters": {"type": "object", "properties": {}}}],
    "input": "hi",
}
ANSWER = b"".join(
    b"data: " + json.dumps(event).encode() + b"\n\n"
    for event in (
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}]},
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    )
)


def refused(status, message, **headers):
    def reply():
        fields = Message()
        for name, value in {"Content-Type": "application/json", **headers}.items():
            fields[name.replace("_", "-")] = value
        body = io.BytesIO(json.dumps({"error": {"message": message}}).encode())
        return HTTPError("https://example.invalid/v1", status, "error", fields, body)

    return reply


@contextmanager
def gateway(upstream, client, *, notices=True, **policy):
    config = GatewayConfig(
        Protocol.CHAT,
        "https://example.invalid/v1",
        "upstream-key",
        "local",
        client_profile=client,
        messages_usage_policy="deferred",
        default_max_output_tokens=100,
        cli_notices=notices,
        retry_policy=RetryPolicy(**{"delay_seconds": 3, "jitter": 0, **policy}),
    )
    server = GatewayHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize(
    ("client", "path", "request_body", "status"),
    [("claude", "/v1/messages", CLAUDE, 503), ("codex", "/v1/responses", CODEX, 200)],
)
def test_a_wait_is_shown_and_the_repeated_request_continues_it(client, path, request_body, status):
    upstream = Upstream(refused(503, "no capacity for upstream-key"), ANSWER)
    with gateway(upstream, client) as address:
        code, head, body = call(address, path, request_body)
        assert code == status
        assert b"The model is busy (HTTP 503): no capacity for [redacted]. Next try in 3s (1 of 10)." in body
        if client == "claude":
            assert "retry-after: 3" in head and "x-should-retry: true" in head
        assert upstream.calls == 1
        started = time.monotonic()
        code, _, body = call(address, path, request_body)
    assert code == 200 and b"hello" in body and upstream.calls == 2
    assert time.monotonic() - started > 2


def test_a_side_request_waits_silently_and_other_clients_are_not_told():
    for body, notices in (({**CLAUDE, "tools": []}, True), (CLAUDE, False)):
        upstream = Upstream(refused(503, "no capacity"), ANSWER)
        with gateway(upstream, "claude", notices=notices) as address:
            code, _, _ = call(address, "/v1/messages", body)
        assert (code, upstream.calls) == (200, 2)


@pytest.mark.parametrize(
    ("status", "message", "said"),
    [
        (401, "invalid api key", "refused the API key or this kind of connection (HTTP 401): invalid api key. Check"),
        (402, "Insufficient credits", "no credit or free requests left (HTTP 402): Insufficient credits. Top up"),
        (500, "Internal error", "The provider has a problem (HTTP 500): Internal error. Try again later"),
    ],
)
def test_final_failures_say_what_to_do(status, message, said):
    for client, path, body, code in (
        ("claude", "/v1/messages", CLAUDE, 422),
        ("codex", "/v1/responses", CODEX, 200),
    ):
        with gateway(Upstream(refused(status, message)), client, max_retries=0) as address:
            answer = call(address, path, body)
        assert answer[0] == code and said.encode() in answer[2]
        assert client == "claude" or b'"code": "invalid_prompt"' in answer[2]


def test_an_unreachable_provider_is_named_as_such():
    with gateway(Upstream(URLError("no route")), "claude", max_retries=0) as address:
        code, _, body = call(address, "/v1/messages", CLAUDE)
    assert code == 422 and b"The provider cannot be reached. Check the internet connection" in body


def test_failures_the_clients_handle_themselves_stay_as_they_are():
    too_long = json.dumps({"error": {"code": "context_length_exceeded", "message": "too long"}}).encode()
    assert failure_answer("responses", 400, too_long) is None  # Codex compacts.
    for status in (400, 404):
        assert failure_answer("messages", status, b'{"error":{"message":"no"}}') is None
    own = json.dumps({"error": {"message": "This route has no pictures.", "phase": "preflight"}}).encode()
    answer = failure_answer("responses", 422, own)
    assert answer is not None and b'"message": "This route has no pictures."' in answer.body
    page = failure_answer("responses", 502, b"<html>Bad gateway</html>")
    assert page is not None and b"html" not in page.body


def test_claude_code_is_never_asked_to_wait_longer_than_it_accepts():
    assert wait_answer("messages", ClientWait("busy", 300.2)).headers["Retry-After"] == "60"
    assert wait_answer("messages", ClientWait("busy", 4.1)).headers["Retry-After"] == "5"


def test_the_same_request_is_recognized_without_its_metadata():
    assert request_key("responses", CODEX) == request_key("responses", {**CODEX, "client_metadata": {"turn": "2"}})
    assert request_key("responses", CODEX) != request_key("responses", {**CODEX, "input": "other"})
    assert shows_waits(CLAUDE) and not shows_waits({**CLAUDE, "stream": False})


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def wait(self, seconds):
        self.now += seconds


def test_notices_stop_before_the_client_gives_up():
    clock = Clock()
    state = RetryState(clock)
    policy, shown = RetryPolicy(delay_seconds=60, jitter=0, max_retries=10), 0

    def key():
        return "request"

    while True:
        earlier = state.come_back(key)
        run = RetryRun(policy, state, None, clock.wait, client="messages", key=key, earlier=earlier)
        try:
            run.finish_wait()
            while run.again("overloaded", "overloaded (HTTP 503): busy", status=503):
                pass
            break
        except ClientWait as wait:
            shown += 1
            clock.now += wait.seconds
    assert (shown, run.retries, clock.now) == (MOST_NOTICES["messages"], 10, 600)


def test_a_long_wait_is_shown_again_and_a_late_client_starts_anew():
    clock = Clock()
    state = RetryState(clock)
    policy = RetryPolicy(delay_seconds=60, jitter=0)

    def run():
        earlier = state.come_back(lambda: "request")
        return RetryRun(policy, state, None, clock.wait, client="messages", key=lambda: "request", earlier=earlier)

    with pytest.raises(ClientWait) as wait:
        run().again("rate_limit", "rate_limit (HTTP 429): try again in 150s", status=429)
    assert "Next try in 150s" in wait.value.message
    clock.now = 60
    with pytest.raises(ClientWait) as wait:
        run().finish_wait()
    assert "Next try in 90s" in wait.value.message
    clock.now = 140
    second = run()
    second.finish_wait()
    assert (clock.now, second.retries) == (150, 1)  # The short rest passes silently.
    state.hand_back("request", second)
    clock.now = 400
    assert run().retries == 0
