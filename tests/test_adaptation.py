"""A provider that refuses optional parts of a request is learned, not listed."""

import io
import itertools
import json
from email.message import Message
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from protoverta.adaptation import RequestAdapter
from protoverta.error_classes import RetryPolicy
from protoverta.resources import RequestBudget
from protoverta.retry import RetryState, open_with_policy

IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}}
SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {"path": {"type": ["string", "null"], "pattern": ".*"}, "type": {"type": "string"}},
    "additionalProperties": False,
}
BODIES = {
    "messages": {
        "model": "m",
        "max_tokens": 32000,
        "stream": True,
        "context_management": {"edits": []},
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
        "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
        "tools": [
            {"name": "Read", "description": "d", "input_schema": SCHEMA, "defer_loading": True},
            {"type": "web_search_20250305", "name": "web_search"},
        ],
        "messages": [
            {"role": "user", "content": "question"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "hm", "signature": "s"},
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "x"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "tool_reference", "tool_name": "WebFetch"}, IMAGE],
                    }
                ],
            },
        ],
    },
    "chat": {
        "model": "m",
        "max_completion_tokens": 32000,
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_effort": "medium",
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "service_tier": "auto",
        "temperature": 1,
        "tools": [{"type": "function", "function": {"name": "Read", "parameters": SCHEMA, "strict": True}}],
        "messages": [
            {"role": "developer", "content": [{"type": "text", "text": "question"}]},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}}]},
        ],
    },
    "responses": {
        "model": "m",
        "max_output_tokens": 32000,
        "stream": True,
        "store": False,
        "prompt_cache_key": "k",
        "client_metadata": {"a": "b"},
        "reasoning": {"effort": "medium"},
        "include": ["reasoning.encrypted_content"],
        "text": {"verbosity": "low"},
        "tools": [{"type": "function", "name": "Read", "parameters": SCHEMA}, {"type": "web_search"}],
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "question"}]},
            {"type": "reasoning", "summary": [], "encrypted_content": "x"},
            {
                "type": "function_call",
                "call_id": "t1",
                "name": "Read",
                "arguments": "{}",
                "id": "fc_1",
                "status": "completed",
            },
            {
                "type": "function_call_output",
                "call_id": "t1",
                "output": [{"type": "input_image", "image_url": "data:image/png;base64,aGk="}],
            },
        ],
    },
}
#: What a provider may dislike, as text found in the request, and the part that carries it.
DISLIKES = {
    "messages": {
        "context_management": "beta features",
        "defer_loading": "beta features",
        "cache_control": "cache hints",
        "tool_reference": "special content blocks",
        '"thinking"': "reasoning settings",
        "$schema": "detailed tool schemas",
        "web_search": "provider-hosted tools",
        '"image"': "pictures and files",
    },
    "chat": {
        "service_tier": "extra settings",
        "stream_options": "usage in streams",
        "max_completion_tokens": "the name of the token limit",
        "parallel_tool_calls": "tool options",
        "reasoning_effort": "reasoning settings",
        "temperature": "sampling settings",
        "developer": "structured message content",
        "additionalProperties": "detailed tool schemas",
        "image_url": "pictures and files",
    },
    "responses": {
        "client_metadata": "extra settings",
        "fc_1": "extra fields in the history",
        "encrypted_content": "reasoning settings",
        "web_search": "provider-hosted tools",
        "input_image": "pictures and files",
    },
}


def refusal(message="Invalid request", status=400):
    body = json.dumps({"error": {"message": message, "type": "invalid_request_error"}}).encode()
    return HTTPError("http://provider.test", status, "Bad Request", Message(), io.BytesIO(body))


def ask(adapter, body, provider):
    """One request the way the gateway and the relay send it; returns (calls, what was accepted)."""
    attempt = adapter.start(json.dumps(body).encode())
    for calls in itertools.count(1):
        assert calls < 6
        error = provider(attempt.data.decode())
        if error is None:
            attempt.accepted()
            return calls, json.loads(attempt.data)
        if not attempt.refused(400, {"error": {"message": error}}):
            return calls, None
    raise AssertionError


@pytest.mark.parametrize("protocol", list(BODIES))
def test_any_combination_of_dislikes_is_learned_exactly(protocol):
    dislikes = DISLIKES[protocol]
    combinations = [set(pair) for size in (1, 2, 3) for pair in itertools.combinations(dislikes, size)]
    for disliked in combinations:
        adapter = RequestAdapter(protocol)

        def provider(data, disliked=disliked):
            return "Invalid request" if any(text in data for text in disliked) else None

        extra = 0
        for _ in range(len(adapter.steps) + 1):
            calls, accepted = ask(adapter, BODIES[protocol], provider)
            assert accepted is not None, disliked
            assert "question" in json.dumps(accepted)
            assert "Read" in json.dumps(accepted)
            extra += calls - 1
        learned = adapter.models["m"]
        assert learned.refused == {dislikes[text] for text in disliked}, disliked
        assert not learned.unsure
        assert extra <= 2 + len(disliked)
        assert ask(adapter, BODIES[protocol], provider)[0] == 1


@pytest.mark.parametrize("protocol", list(BODIES))
def test_an_accepted_request_is_sent_byte_for_byte(protocol):
    raw = json.dumps(BODIES[protocol], indent=1).encode()
    attempt = RequestAdapter(protocol).start(raw)
    attempt.accepted()
    assert attempt.data is raw


@pytest.mark.parametrize("protocol", list(BODIES))
def test_a_request_that_is_wrong_anyway_costs_two_more_attempts_and_teaches_nothing(protocol):
    adapter = RequestAdapter(protocol)
    calls, accepted = ask(adapter, BODIES[protocol], lambda data: "Invalid request")
    assert (calls, accepted) == (3, None)
    assert not any(learned.refused or learned.unsure for learned in adapter.models.values())


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "Invalid API key"),
        (402, "Payment required"),
        (404, "model not found"),
        (400, "no-such-model is not a valid model ID"),
        (429, "Rate limit exceeded"),
        (500, "Internal server error"),
        (400, "This model's maximum context length is 8000 tokens"),
        (400, "Your input was flagged by the content policy"),
        (None, "The server had an error"),
    ],
)
def test_other_failures_are_not_adapted(status, message):
    attempt = RequestAdapter("chat").start(json.dumps(BODIES["chat"]).encode())
    assert not attempt.refused(status, {"error": {"message": message}})


@pytest.mark.parametrize(
    ("status", "message"), [(404, "No endpoints found that support image input"), (None, "Invalid request")]
)
def test_refusals_with_another_status_are_recognized(status, message):
    attempt = RequestAdapter("chat").start(json.dumps(BODIES["chat"]).encode())
    assert attempt.refused(status, {"error": {"message": message}})


def test_output_limit_named_by_the_provider_is_used_from_then_on():
    adapter = RequestAdapter("messages")

    def provider(data):
        return "max_tokens: 32000 > 8192, the maximum allowed" if json.loads(data)["max_tokens"] > 8192 else None

    assert ask(adapter, BODIES["messages"], provider)[0] == 2
    calls, accepted = ask(adapter, BODIES["messages"], provider)
    assert (calls, accepted["max_tokens"]) == (1, 8192)
    assert "context_management" in accepted


def test_models_are_learned_separately_and_the_log_names_what_was_left_out():
    lines = []
    adapter = RequestAdapter("messages", lines.append)
    ask(adapter, BODIES["messages"], lambda data: "Invalid API parameter" if "tool_reference" in data else None)
    assert "Invalid API parameter" in lines[0]
    assert "special content blocks" in lines[0]
    other = adapter.start(json.dumps({**BODIES["messages"], "model": "other"}).encode())
    assert "tool_reference" in other.data.decode()


def test_tool_parameters_named_like_schema_keywords_survive():
    attempt = RequestAdapter("chat").start(json.dumps(BODIES["chat"]).encode())
    assert attempt.refused(400, {"error": {"message": "Invalid request"}})
    parameters = json.loads(attempt.data)["tools"][0]["function"]["parameters"]
    assert parameters == {"type": "object", "properties": {"path": {"type": "string"}, "type": {"type": "string"}}}


def test_grouped_tools_are_given_up_last():
    group = {"type": "namespace", "name": "mcp", "tools": [{"type": "function", "name": "a", "parameters": SCHEMA}]}
    body = {**BODIES["responses"], "tools": [*BODIES["responses"]["tools"], group]}
    calls, accepted = ask(RequestAdapter("responses"), body, lambda d: "Unsupported tool" if "namespace" in d else None)
    assert calls == 4
    assert [tool["name"] for tool in accepted["tools"]] == ["Read"]


def test_requests_that_are_not_json_objects_are_left_alone():
    for raw in (b"{", b"[]"):
        attempt = RequestAdapter("chat").start(raw)
        assert not attempt.refused(400, {"error": {"message": "Invalid request"}})
        assert attempt.data is raw


@pytest.mark.parametrize("in_stream", [False, True])
def test_retry_loop_resends_at_once_and_drops_the_beta_header(in_stream):
    sent = []

    class Stream(io.BytesIO):
        headers = Message()

    def opener(request, *, timeout):
        sent.append((request.data, request.get_header("Anthropic-beta")))
        if b"tool_reference" in request.data:
            if not in_stream:
                raise refusal()
            return Stream(b'event: error\ndata: {"type":"error","error":{"message":"Invalid request"}}\n\n')
        return Stream(b'event: content_block_start\ndata: {"type":"content_block_start"}\n\n')

    raw = json.dumps(BODIES["messages"]).encode()
    request = Request("http://provider.test", data=raw, headers={"anthropic-beta": "x"}, method="POST")
    budget = RequestBudget(total_timeout=30, io_timeout=30, progress_timeout=30)
    waits = []
    budget.wait = waits.append
    response, _ = open_with_policy(
        opener,
        request,
        budget,
        RetryPolicy(),
        "messages",
        streaming=True,
        state=RetryState(),
        adapted=RequestAdapter("messages").start(raw),
    )
    assert b"content_block_start" in response.read()
    assert [header for _, header in sent] == ["x", None]
    assert not waits


@pytest.mark.parametrize("protocol", ["chat", "messages", "responses"])
@pytest.mark.parametrize("kind", [None, 1, {}, ["text"]])
def test_a_type_that_is_not_text_does_not_break_the_adaptation(protocol, kind):
    odd = {"type": kind, "text": "x"}
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": [odd]}],
        "input": [odd],
        "tools": [odd],
        "max_tokens": 5,
        "temperature": 1,
    }
    request = RequestAdapter(protocol).start(json.dumps(body).encode())
    assert request.refused(400, b'{"error":{"message":"Invalid request"}}')
    assert json.loads(request.data)["model"] == "m"
