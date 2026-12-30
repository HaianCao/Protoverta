"""A provider that refuses optional parts of a request is learned, not listed."""

import io
import itertools
import json
import re
from email.message import Message
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from protoverta import adaptation
from protoverta.adaptation import RequestAdapter
from protoverta.core import Protocol
from protoverta.error_classes import RetryPolicy, prompt_too_long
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
        for _ in range(len(adapter.steps) + 2):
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


VLLM = (
    "'max_tokens' or 'max_completion_tokens' is too large: {asked}. This model's maximum context length is 131072 "
    "tokens and your request has {prompt} input tokens ({asked} > 131072 - {prompt})."
)
OPENAI = (
    "This model's maximum context length is 131072 tokens. However, you requested {total} tokens "
    "({prompt} in the messages, {asked} in the completion). Please reduce the length of the messages or completion."
)
SGLANG = (
    "Requested token count exceeds the model's maximum context length of 131072 tokens. You requested a total of "
    "{total} tokens: {prompt} tokens from the input messages and {asked} tokens for the completion."
)
ANTHROPIC = (
    "input length and `max_tokens` exceed context limit: {prompt} + {asked} > 131072, "
    "decrease input length or `max_tokens` and try again"
)


@pytest.mark.parametrize("wording", [VLLM, OPENAI, SGLANG, ANTHROPIC])
def test_the_output_limit_follows_the_room_the_conversation_leaves(wording):
    adapter = RequestAdapter("messages")
    prompt = 0

    def provider(data):
        asked = json.loads(data)["max_tokens"]
        too_much = prompt + asked > 131072
        return wording.format(prompt=prompt, asked=asked, total=prompt + asked) if too_much else None

    for prompt, calls, limit in [(12_000, 1, 32000), (110_000, 2, 20651), (125_000, 2, 5951), (12_000, 1, 32000)]:
        made, accepted = ask(adapter, BODIES["messages"], provider)
        assert (made, accepted["max_tokens"]) == (calls, limit)
        assert "context_management" in accepted
    prompt = 131_000
    assert ask(adapter, BODIES["messages"], provider) == (1, None)
    error = {"error": {"message": wording.format(prompt=prompt, asked=32000, total=prompt + 32000)}}
    assert prompt_too_long(400, error, 32000)


def pictures(*contents):
    blocks = [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{content}"}} for content in contents]
    return {"model": "m", "temperature": 1, "messages": [{"role": "user", "content": blocks}]}


def test_one_bad_picture_does_not_cost_the_others():
    adapter = RequestAdapter("chat")

    def provider(data):
        return "Invalid image" if "BROKEN" in data else None

    assert ask(adapter, pictures("BROKEN"), provider)[0] == 3
    calls, accepted = ask(adapter, pictures("BROKEN", "GOOD"), provider)
    assert calls == 1
    assert "GOOD" in json.dumps(accepted)
    assert accepted["temperature"] == 1
    calls, accepted = ask(adapter, pictures("BROKEN", "GOOD", "BROKEN2"), provider)
    assert calls == 2
    assert "GOOD" in json.dumps(accepted)
    assert ask(adapter, pictures("BROKEN", "GOOD", "BROKEN2"), provider)[0] == 1


def test_a_part_is_not_blamed_for_a_request_that_fails_without_it_too():
    adapter = RequestAdapter("chat")
    ask(adapter, BODIES["chat"], lambda data: "Invalid request" if "service_tier" in data else None)
    assert ask(adapter, BODIES["chat"], lambda data: "Invalid request")[1] is None
    assert not adapter.models["m"].refused


def test_definitions_are_written_out_in_simple_schemas():
    schema = {
        "type": "object",
        "properties": {"unit": {"$ref": "#/$defs/Unit"}, "tree": {"$ref": "#/$defs/Tree"}},
        "$defs": {
            "Unit": {"type": "string", "enum": ["C", "F"]},
            "Tree": {"type": "object", "properties": {"left": {"$ref": "#/$defs/Tree"}}},
        },
    }
    tool = {"type": "function", "function": {"name": "f", "parameters": schema}}
    attempt = RequestAdapter("chat").start(json.dumps({**BODIES["chat"], "tools": [tool]}).encode())
    assert attempt.refused(400, {"error": {"message": "Invalid request"}})
    assert json.loads(attempt.data)["tools"][0]["function"]["parameters"]["properties"] == {
        "unit": {"type": "string", "enum": ["C", "F"]},
        "tree": {"type": "object", "properties": {"left": {"type": "object"}}},
    }


def test_definitions_that_multiply_stay_small():
    layers = {
        f"L{level}": {"type": "object", "properties": {side: {"$ref": f"#/$defs/L{level + 1}"} for side in "abcd"}}
        for level in range(30)
    }
    tool = {"type": "function", "function": {"name": "f", "parameters": {"$ref": "#/$defs/L0", "$defs": layers}}}
    attempt = RequestAdapter("chat").start(json.dumps({**BODIES["chat"], "tools": [tool]}).encode())
    assert attempt.refused(400, {"error": {"message": "Invalid request"}})
    assert len(attempt.data) < 100_000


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


def test_combined_and_recursive_schemas_stay_correct_when_simplified():
    schema = {
        "type": "object",
        "properties": {
            "both": {
                "allOf": [
                    {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
                    {"type": "object", "properties": {"y": {"type": "integer"}}, "required": ["y"]},
                ]
            },
            "again": {"$ref": "#"},
            "listed": {"$ref": "#/anyOf/0"},
        },
        "anyOf": [{"type": "string"}],
    }
    tool = {"type": "function", "function": {"name": "f", "parameters": schema}}
    attempt = RequestAdapter("chat").start(json.dumps({**BODIES["chat"], "tools": [tool]}).encode())
    assert attempt.refused(400, {"error": {"message": "Invalid request"}})
    simple = json.loads(attempt.data)["tools"][0]["function"]["parameters"]["properties"]
    assert simple["both"]["properties"] == {"x": {"type": "string"}, "y": {"type": "integer"}}
    assert sorted(simple["both"]["required"]) == ["x", "y"]
    assert simple["again"] == {"type": "object"}
    assert simple["listed"] == {"type": "string"}


def test_a_model_without_refusals_is_sent_unchanged():
    adapter = RequestAdapter("chat")
    raw = json.dumps(BODIES["chat"], indent=1).encode()
    first = adapter.start(raw)
    first.refused(400, {"error": {"message": "max_tokens must be at most 8192 output tokens"}})
    first.accepted()
    adapter.models["m"].token_limit = None
    assert adapter.start(raw).data is raw


def test_the_current_output_limit_is_available_to_the_relay():
    """The launchers read it to tell a too long conversation from a too large limit."""
    sent = {"model": "m", "max_tokens": 900, "messages": [{"role": "user", "content": "q"}]}
    adapter = RequestAdapter("chat")
    request = adapter.start(json.dumps(sent).encode())
    assert request.asked_output == 900
    assert request.refused(400, "max_tokens: 900 > 512, which is the maximum allowed number of output tokens")
    assert request.asked_output == json.loads(request.data)["max_tokens"] < 900
    assert adapter.start(b"not json").asked_output is None


def test_store_is_left_out_only_when_the_provider_names_it():
    """``store: false`` is a privacy setting, so another refusal must not remove it."""
    raw = json.dumps(BODIES["responses"]).encode()
    adapter = RequestAdapter("responses")
    request = adapter.start(raw)
    assert request.refused(400, "something is wrong") and json.loads(request.data)["store"] is False
    request = adapter.start(raw)
    persisted = "Item 'rs_1' not found. Items are not persisted when `store` is set to false."
    request.refused(400, persisted)
    assert json.loads(request.data)["store"] is False
    request = adapter.start(raw)
    assert request.refused(400, "Unsupported parameter: 'store'")
    expected = {key: value for key, value in BODIES["responses"].items() if key != "store"}
    assert json.loads(request.data) == expected
    request.accepted()
    assert "store" not in json.loads(adapter.start(raw).data)


NO_SCREENING = {"error": {"message": "content safety screening is temporarily unavailable"}}


def serve(adapter, body, provider):
    """The statuses a request met, and what was accepted; a failure is waited out and sent again."""
    attempt, met = adapter.start(json.dumps(body).encode()), []
    while len(met) < 8:
        failure = provider(attempt.data.decode())
        if failure is None:
            attempt.accepted()
            return met, json.loads(attempt.data)
        met.append((failure[0], attempt.refused(*failure)))
    return met, None


def test_pictures_the_provider_fails_on_do_not_block_the_conversation(monkeypatch):
    clock, log = [1000.0], []
    monkeypatch.setattr("protoverta.adaptation.time.monotonic", lambda: clock[0])
    adapter = RequestAdapter("chat", log.append)
    down = [True]

    def provider(data):
        return (503, NO_SCREENING) if down[0] and "data:image" in data else None

    met, accepted = serve(adapter, pictures("ONE"), provider)
    assert met == [(503, False), (503, True)]  # Waits once, then leaves the picture out at once.
    assert "left out" in json.dumps(accepted) and "fails on pictures" in log[0]
    # The picture stays in the history, so later questions start without it.
    assert serve(adapter, pictures("ONE"), provider)[0] == []
    # Another picture is tried, and the first one again after ten minutes.
    assert len(serve(adapter, pictures("ONE", "TWO"), provider)[0]) == 2
    down[0] = False
    clock[0] += 601
    met, accepted = serve(adapter, pictures("ONE", "TWO"), provider)
    assert met == [] and json.dumps(accepted).count("data:image") == 2


def test_a_provider_that_is_down_or_busy_keeps_the_pictures():
    adapter = RequestAdapter("chat")
    failures = [(500, {"error": {"message": "Internal error"}})] * 4
    met, accepted = serve(adapter, pictures("ONE"), lambda data: failures.pop() if failures else None)
    assert met == [(500, False), (500, True), (500, False), (500, False)]
    assert accepted == pictures("ONE")  # Without pictures it failed too, so they were not the cause.
    busy = [(529, {"error": {"message": "Overloaded"}})] * 4
    met, accepted = serve(adapter, pictures("ONE"), lambda data: busy.pop() if busy else None)
    assert met == [(529, False)] * 4 and accepted == pictures("ONE")
    assert not any(adapter.models.values())


def test_the_name_of_a_messages_error_does_not_hide_a_picture_failure():
    failure = {"type": "error", "error": {"type": "overloaded_error", **NO_SCREENING["error"]}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": [IMAGE]}
    body = {"model": "m", "max_tokens": 100, "messages": [{"role": "user", "content": [result]}]}

    def provider(data):
        return (503, failure) if '"image"' in data else None

    met, accepted = serve(RequestAdapter("messages"), body, provider)
    assert met == [(503, False), (503, True)] and accepted is not None


def history(protocol, *turns):
    """A conversation in which each turn makes the given calls and answers them in order."""
    items = [{"role": "user", "content": "go"}]
    for calls in turns:
        if protocol == "responses":
            items += [{"type": "function_call", "call_id": call, "name": "f", "arguments": "{}"} for call in calls]
            items += [{"type": "function_call_output", "call_id": call, "output": "ok"} for call in calls]
        elif protocol == "messages":
            uses = [{"type": "tool_use", "id": call, "name": "f", "input": {}} for call in calls]
            results = [{"type": "tool_result", "tool_use_id": call, "content": "ok"} for call in calls]
            items += [{"role": "assistant", "content": uses}, {"role": "user", "content": results}]
        else:
            function = {"name": "f", "arguments": "{}"}
            uses = [{"id": call, "type": "function", "function": function} for call in calls]
            items.append({"role": "assistant", "content": None, "tool_calls": uses})
            items += [{"role": "tool", "tool_call_id": call, "content": "ok"} for call in calls]
    return {"model": "m", "input" if protocol == "responses" else "messages": items}


def call_ids(protocol, body):
    """The IDs of the calls and of the results, each in order."""
    if protocol == "responses":
        items = [item for item in body["input"] if "call_id" in item]
        return tuple([i["call_id"] for i in items if (i["type"] == "function_call") == call] for call in (True, False))
    if protocol == "chat":
        messages = body["messages"]
        calls = [call["id"] for message in messages for call in message.get("tool_calls", [])]
        return calls, [message["tool_call_id"] for message in messages if message["role"] == "tool"]
    blocks = [block for message in body["messages"][1:] for block in message["content"]]
    return [b["id"] for b in blocks if "id" in b], [b["tool_use_id"] for b in blocks if "tool_use_id" in b]


@pytest.mark.parametrize(
    ("protocol", "accepted"),
    [("chat", r"[A-Za-z0-9]{9}"), ("messages", r"[A-Za-z0-9_-]{1,64}"), ("responses", r"[A-Za-z0-9_-]{1,64}")],
)
def test_call_ids_of_another_provider_do_not_block_the_conversation(protocol, accepted):
    """A strict server wants its own form of ID, and every ID once."""

    def provider(body):
        calls, results = call_ids(protocol, body)
        return len(set(calls)) == len(calls) and all(re.fullmatch(accepted, call) for call in calls + results)

    adapter = RequestAdapter(protocol)
    turns = [["functions.f:0", "abcdefghi"], ["functions.f:0", "x" * 80, "é"]]
    first = history(protocol, *turns)
    earlier = None
    for body in (first, history(protocol, *turns, ["functions.f:0"])):
        request = adapter.start(json.dumps(body).encode())
        while not provider(json.loads(request.data)):
            assert request.refused(400, refusal("invalid tool call id"))
        request.accepted()
        calls, results = call_ids(protocol, json.loads(request.data))
        assert calls == results
        assert "abcdefghi" in calls
        assert earlier is None or calls[: len(earlier)] == earlier
        earlier = calls


def test_blank_text_and_system_messages_in_a_conversation_can_be_left_out():
    blank = {"type": "text", "text": "\n\n"}
    body = history("messages", ["t1"])
    body["messages"][1]["content"].insert(0, blank)
    body["messages"][2]["content"][0]["content"] = [blank]
    body["messages"] += [{"role": "assistant", "content": [blank]}, {"role": "system", "content": "reminder"}]
    body["messages"].append({"role": "user", "content": " "})
    request = RequestAdapter("messages").start(json.dumps(body).encode())
    assert request.refused(400, refusal("text content blocks must be non-empty"))
    messages = json.loads(request.data)["messages"]
    assert [block["type"] for block in messages[1]["content"]] == ["tool_use"]
    assert messages[2]["content"][0]["content"] == []
    assert messages[3]["content"][0]["text"].strip()
    assert messages[4] == {"role": "user", "content": "reminder"}
    assert messages[5]["content"][0]["text"].strip()


@pytest.mark.parametrize(
    ("protocol", "wanted", "instruction"),
    [
        (
            "chat",
            {"response_format": {"type": "json_schema", "json_schema": {"name": "n", "schema": SCHEMA}}},
            lambda body: body["messages"][0]["content"],
        ),
        (
            "messages",
            {"output_config": {"format": {"type": "json_schema", "schema": SCHEMA}}, "system": "sys"},
            lambda body: body["system"][-1]["text"],
        ),
        (
            "responses",
            {"text": {"format": {"type": "json_schema", "name": "n", "schema": SCHEMA}}, "instructions": "sys"},
            lambda body: body["instructions"],
        ),
    ],
)
def test_json_output_that_cannot_be_enforced_is_asked_for_in_words(protocol, wanted, instruction):
    """The CLI still parses the answer as JSON."""
    history_field = "input" if protocol == "responses" else "messages"
    body = {"model": "m", history_field: [{"role": "user", "content": "q"}], **wanted}
    request = RequestAdapter(protocol).start(json.dumps(body).encode())
    assert request.refused(400, refusal())
    sent = json.loads(request.data)
    assert not {"response_format", "output_config", "text"} & set(sent)
    assert '"path"' in instruction(sent)


def test_alternatives_constants_and_lists_survive_in_simple_schemas():
    properties = {
        "one": {"anyOf": [{"type": "integer"}, {"type": "null"}], "description": "d"},
        "many": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "number", "minimum": 1}}]},
        "fixed": {"const": "x"},
        "maybe": {"type": ["string", "null"], "enum": ["a", None]},
        "never": {"type": ["string", "null"], "enum": [None]},
    }
    tool = {"name": "Read", "input_schema": {"type": "object", "properties": properties, "$schema": "s"}}
    body = {"model": "m", "messages": [{"role": "user", "content": "q"}], "tools": [tool]}
    request = RequestAdapter("messages").start(json.dumps(body).encode())
    assert request.refused(400, refusal())
    simple = json.loads(request.data)["tools"][0]["input_schema"]["properties"]
    assert simple["one"] == {"type": "integer", "description": "d"}
    assert simple["many"] == {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "number"}}]}
    assert simple["fixed"]["enum"] == ["x"]
    assert simple["maybe"] == {"type": "string", "enum": ["a"]}
    assert simple["never"] == {"type": "string"}


def test_leaving_out_blank_text_keeps_everything_else():
    body = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "keep me"}, {"type": "text", "text": " "}]},
            {"role": "assistant", "content": []},
            {"role": "user", "content": [{"type": "text", "text": "\n"}]},
        ]
    }
    adaptation._messages_unusual_content(body)
    assert body["messages"][0]["content"] == [{"type": "text", "text": "keep me"}]
    assert body["messages"][1]["content"] == []
    assert body["messages"][2]["content"][0]["text"]


def test_replaced_call_ids_do_not_touch_what_is_not_a_call():
    body = {
        "messages": [
            {"role": "assistant", "tool_calls": [{"id": "bad id!", "function": {"name": "f"}}, {"id": 5}]},
            {"role": "tool", "tool_call_id": "bad id!", "content": "a"},
            {"role": "tool", "tool_call_id": "unknown", "content": "b"},
        ]
    }
    adaptation._plain_call_ids(body, Protocol.CHAT)
    calls, known, unknown = body["messages"]
    assert known["tool_call_id"] == calls["tool_calls"][0]["id"] != "bad id!"
    assert calls["tool_calls"][1]["id"] == 5
    assert unknown["tool_call_id"] == "unknown"


def test_a_goal_note_of_codex_does_not_block_the_conversation():
    """Codex keeps its goal as the output of no call, which strict servers cannot read."""
    refused = "Failed to deserialize the JSON body: data did not match any variant of untagged enum InputItem"
    note = {"type": "function_call_output", "id": "o", "name": "goal", "namespace": "agent", "output": "Rename add"}
    body = {"model": "m", "input": [{"type": "message", "role": "user", "content": "Hi"}, note]}
    adapter = RequestAdapter("responses")
    request = adapter.start(json.dumps(body).encode())
    assert request.refused(400, refusal(refused))
    while any(i["type"] == "function_call_output" for i in json.loads(request.data)["input"]):
        assert request.refused(400, refusal(refused))
    request.accepted()
    hi, goal = json.loads(request.data)["input"]
    assert hi["content"] == "Hi"
    assert (goal["type"], goal["role"]) == ("message", "user")
    assert "agent.goal" in json.dumps(goal) and "Rename add" in json.dumps(goal)


FOREIGN_ITEMS = {
    "custom_tool_call": [
        {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "PATCH"},
        {"type": "custom_tool_call_output", "call_id": "c1", "output": "DONE"},
    ],
    "local_shell_call": [
        {"type": "local_shell_call", "id": "c1", "call_id": None, "action": {"type": "exec", "command": ["PATCH"]}},
        {"type": "local_shell_call_output", "call_id": "c1", "output": "DONE"},
    ],
    "tool_search_call": [
        {"type": "tool_search_call", "call_id": "c1", "execution": "client", "arguments": {"query": "PATCH"}},
        {"type": "tool_search_output", "call_id": "c1", "tools": [{"type": "function", "name": "DONE"}]},
    ],
}


@pytest.mark.parametrize("kind", FOREIGN_ITEMS)
def test_calls_made_with_another_model_do_not_block_the_conversation(kind):
    """A session that began with an OpenAI model holds items that other Responses servers cannot read."""
    known = {"message", "function_call", "function_call_output"}
    user = {"type": "message", "role": "user", "content": "Hi"}
    adapter = RequestAdapter("responses")
    request = adapter.start(json.dumps({"model": "m", "input": [user, *FOREIGN_ITEMS[kind]]}).encode())
    while {item["type"] for item in json.loads(request.data)["input"]} - known:
        assert request.refused(400, refusal("data did not match any variant of untagged enum InputItem"))
    request.accepted()
    _, call, output = json.loads(request.data)["input"]
    assert call["call_id"] == output["call_id"] == "c1"
    assert "PATCH" in call["arguments"] and "DONE" in output["output"]


@pytest.mark.parametrize(("limit", "budget"), [(8192, 4096), (2048, 1024), (2000, None)])
def test_the_thinking_budget_stays_below_a_lowered_output_limit(limit, budget):
    body = {"model": "m", "max_tokens": 32000, "thinking": {"type": "enabled", "budget_tokens": 31999}, "messages": []}
    request = RequestAdapter("messages").start(json.dumps(body).encode())
    assert request.refused(
        400, {"error": {"message": f"max_tokens: 32000 > {limit}, the maximum allowed number of output tokens"}}
    )
    sent = json.loads(request.data)
    assert sent["max_tokens"] == limit
    assert sent.get("thinking", {}).get("budget_tokens") == budget


@pytest.mark.parametrize("depth", [50, 2_000, 100_000])
def test_deeply_nested_requests_do_not_break_the_adaptation(depth):
    nested = b'{"a":' * depth + b"1" + b"}" * depth
    raw = (
        b'{"model":"m","top_p":1,"input":[{"type":"function_call_output","call_id":"c","output":"x"}],"x":%b}' % nested
    )
    request = RequestAdapter("responses").start(raw)
    assert request.refused(400, refusal("unknown field x")) is (depth == 50)


@pytest.mark.parametrize("arguments", ['{"path": "a', "[1]", "text", ""])
def test_a_broken_tool_call_of_the_model_does_not_block_the_conversation(arguments):
    def readable(item):
        try:
            return item["type"] != "function_call" or isinstance(json.loads(item["arguments"]), dict)
        except ValueError:
            return False

    call = {"type": "function_call", "call_id": "c1", "name": "f", "arguments": arguments}
    output = {"type": "function_call_output", "call_id": "c1", "output": "failed to parse function arguments"}
    request = RequestAdapter("responses").start(json.dumps({"model": "m", "input": [call, output]}).encode())
    while not all(map(readable, json.loads(request.data)["input"])):
        assert request.refused(400, {"error": {"message": "arguments must be a valid JSON object string"}})
    sent = json.loads(request.data)["input"]
    assert arguments in json.loads(sent[0]["arguments"]).get("invalid_arguments", "")
    assert sent[1]["output"] == output["output"]


def test_a_media_type_the_provider_does_not_support_is_left_out():
    picture = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    body = {"model": "m", "input": [{"type": "message", "role": "user", "content": [picture]}]}
    request = RequestAdapter("responses").start(json.dumps(body).encode())
    while b"input_image" in request.data:
        assert request.refused(415, {"error": {"message": "Unsupported Media Type"}})
    assert "left out" in request.data.decode()


def test_a_history_that_belongs_to_another_provider_does_not_block_the_conversation():
    foreign = {"error": {"message": "The item was created under a different Azure OpenAI resource."}}
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "x"}
    body = {"model": "m", "reasoning": {"effort": "low"}, "input": [reasoning, {"role": "user", "content": "Hi"}]}
    raw = json.dumps(body).encode()
    adapter = RequestAdapter("responses")
    request = adapter.start(raw)
    # The same request may still reach the server that wrote the item.
    assert not request.refused(400, foreign)
    assert request.data == raw
    assert request.refused(400, foreign)
    sent = json.loads(request.data)
    assert [item.get("type") for item in sent["input"]] == [None]
    assert sent["reasoning"] == body["reasoning"]
    request.accepted()
    # Later requests find out at once, and then stop asking.
    following = adapter.start(raw)
    for _ in range(3):
        if b"rs_1" in following.data:
            assert following.refused(400, foreign)
    assert b"rs_1" not in following.data
    following.accepted()
    assert b"rs_1" not in adapter.start(raw).data
