"""Copilot CLI speaks all three protocols and shows failures in its own way."""

import json
from dataclasses import replace

import pytest
from test_cli_notices import ANSWER, CLAUDE, CODEX, gateway, refused
from test_retry_policy import Upstream, call

from protoverta.api_choice import config_for_api, may_change_api
from protoverta.cli_notices import failure_answer
from protoverta.core import Protocol
from protoverta.server import GatewayConfig

CHAT = {
    "model": "m",
    "stream": True,
    "tools": [{"type": "function", "function": {"name": "view", "parameters": {"type": "object", "properties": {}}}}],
    "messages": [{"role": "user", "content": "hi"}],
}
ROUTES = [("/v1/chat/completions", CHAT), ("/v1/messages", CLAUDE), ("/v1/responses", CODEX)]


@pytest.mark.parametrize(("path", "body"), ROUTES)
def test_a_wait_stays_inside_the_gateway(path, body):
    upstream = Upstream(refused(503, "no capacity"), ANSWER)
    with gateway(upstream, "copilot") as address:
        code, _, answer = call(address, path, body)
    assert (code, upstream.calls) == (200, 2) and b"hello" in answer


@pytest.mark.parametrize(("path", "body"), ROUTES)
@pytest.mark.parametrize(
    ("status", "said"),
    [
        (401, "refused the API key or this kind of connection (HTTP 401): no. Check the key in setup."),
        (429, "received too many requests (HTTP 429): no. Wait a little, or choose another model."),
        (500, "The provider has a problem (HTTP 500): no. Try again later, or choose another model."),
    ],
)
def test_a_final_failure_is_shown_once_with_advice(path, body, status, said):
    with gateway(Upstream(refused(status, "no")), "copilot", max_retries=0) as address:
        code, _, answer = call(address, path, body)
    error = json.loads(answer)["error"]
    assert code == 422 and error["type"] == "invalid_request_error" and said in error["message"]


def test_failures_copilot_acts_on_keep_their_status():
    too_long = json.dumps({"error": {"code": "context_length_exceeded", "message": "too long"}}).encode()
    for protocol in ("chat", "messages", "responses"):
        assert failure_answer(protocol, 400, too_long, copilot=True) is None
        answer = failure_answer(protocol, 404, b'{"error":{"message":"model m not found"}}', copilot=True)
        assert answer is not None and answer.status == 404 and b"Choose another model in setup." in answer.body


def test_a_call_of_an_unknown_tool_reaches_copilot():
    events = (
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {"tool_calls": [CALL]}, "finish_reason": None}]},
        {"id": "c", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    )
    stream = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    for path, body in ROUTES[1:]:
        with gateway(Upstream(stream), "copilot") as address:
            code, _, answer = call(address, path, body)
        assert code == 200 and b"invented" in answer


CALL = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "invented", "arguments": "{}"}}


def test_a_chat_client_may_use_another_api_of_the_provider():
    config = GatewayConfig(Protocol.CHAT, "https://example.invalid/v1", "key", "local", adapt_requests=True)
    assert not may_change_api(config, Protocol.CHAT)
    copilot = replace(config, client_profile="copilot")
    assert may_change_api(copilot, Protocol.CHAT)
    for upstream in Protocol:
        assert config_for_api(copilot, Protocol.CHAT, upstream).client_profile == "copilot"
    assert config_for_api(config, Protocol.MESSAGES, Protocol.CHAT).client_profile == "claude"
