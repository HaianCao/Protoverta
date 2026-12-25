"""Tool calls and reasoning that a model wrote into its answer text."""

import contextlib
import io
import json
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from protoverta.error_classes import RetryPolicy
from protoverta.lenient_stream import LenientDecoder
from protoverta.server import GatewayConfig, make_handler
from protoverta.sse import SSEEvent, encode_sse
from protoverta.streaming import StreamError
from protoverta.tool_policy import BoundToolPolicy, ToolPolicyViolation

SCHEMAS = {
    "Read": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "limit": {"type": "integer"},
            "all": {"type": ["boolean", "null"]},
            "tags": {"type": "array"},
        },
    },
    "Stop": {"type": "object"},
}
ARGS = {"path": "a b.txt", "limit": 3}
JSON = json.dumps(ARGS)

CALLS = {
    "hermes": f'<tool_call>\n{{"name": "Read", "arguments": {JSON}}}\n</tool_call>',
    "hermes_unclosed": f'<tool_call>{{"name": "Read", "arguments": {JSON}}}',
    "hermes_string_arguments": f"<tool_call>{json.dumps({'name': 'Read', 'arguments': JSON})}</tool_call>",
    "openai_shape": f'<tool_calls>[{{"function": {{"name": "Read", "arguments": {JSON}}}}}]</tool_calls>',
    "functions": "<function=Read>\n<parameter=path>\na b.txt\n</parameter>\n<parameter=limit>\n3\n</parameter>\n</function>",
    "functions_wrapped": "<tool_call>\n<function=Read>\n<parameter=path>\na b.txt\n</parameter>\n<parameter=limit>3</parameter>\n</function>\n</tool_call>",
    "invoke": '<function_calls>\n<invoke name="Read">\n<parameter name="path">a b.txt</parameter>\n<parameter name="limit">3</parameter>\n</invoke>\n</function_calls>',
    "invoke_namespaced": '<x:tool_call><x:invoke name="Read"><x:parameter name="path">a b.txt</x:parameter><x:parameter name="limit">3</x:parameter></x:invoke></x:tool_call>',
    "sections": f"<|tool_calls_section_begin|><|tool_call_begin|>functions.Read:0<|tool_call_argument_begin|>{JSON}<|tool_call_end|><|tool_calls_section_end|>",
    "wide_bars": f"<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>Read\n```json\n{JSON}\n```<｜tool▁call▁end｜><｜tool▁calls▁end｜>",
    "wide_bars_plain": f"<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>Read<｜tool▁sep｜>{JSON}<｜tool▁call▁end｜><｜tool▁calls▁end｜>",
    "brackets": f'[TOOL_CALLS][{{"name": "Read", "arguments": {JSON}}}]',
    "brackets_named": f"[TOOL_CALLS]Read[ARGS]{JSON}",
    "keyed": "<tool_call>Read\n<arg_key>path</arg_key>\n<arg_value>a b.txt</arg_value>\n<arg_key>limit</arg_key>\n<arg_value>3</arg_value>\n</tool_call>",
}


def chunk(delta=None, finish=None):
    choice = {"index": 0, "delta": delta or {}, "finish_reason": finish}
    return SSEEvent("message", json.dumps({"id": "c", "model": "m", "choices": [choice]}))


def read(text, *, size=1000, finish="stop", extra=(), **options):
    """The visible text, reasoning and calls of an answer sent in pieces of ``size``."""
    options = {"tool_names": SCHEMAS, "tool_schemas": SCHEMAS, "omit_reasoning": True, **options}
    decoder = LenientDecoder("chat", **options)
    events = [chunk({"content": text[i : i + size]}) for i in range(0, len(text), size)]
    deltas = []
    for event in [*events, *extra, chunk(None, finish), SSEEvent("message", "[DONE]")]:
        deltas += decoder.feed(event)
    calls = {d.position: [d.name, ""] for d in deltas if d.kind == "tool_start"}
    for delta in deltas:
        if delta.kind == "tool_delta":
            calls[delta.position][1] += delta.content
    shown = "".join(d.content for d in deltas if d.kind == "text")
    thoughts = "".join(d.content for d in deltas if d.kind == "reasoning_text")
    return shown, thoughts, [(name, json.loads(raw)) for name, raw in calls.values()], deltas[-1].reason


@pytest.mark.parametrize("size", [1, 7, 1000])
@pytest.mark.parametrize("text", CALLS.values(), ids=CALLS)
def test_a_written_call_becomes_a_call(text, size):
    assert read(text, size=size) == ("", "", [("Read", ARGS)], "tool_calls")
    shown, _, calls, _ = read("Let me look.\n" + text + "\n", size=size)
    assert shown.strip() == "Let me look." and calls == [("Read", ARGS)]


@pytest.mark.parametrize("text", CALLS.values(), ids=CALLS)
def test_what_is_not_surely_a_call_stays_text(text):
    for sample in (
        text + "\nThis is how a call looks.",
        f"Use `{text}`",
        f"```\n{text}\n```",
        text.replace("Read", "Unknown"),
        text[: len(text) // 2],
    ):
        for size in (1, 1000):
            assert read(sample, size=size) == (sample, "", [], "stop")
    assert read(text, finish="length")[0] == text
    assert read(text, tool_names=())[0] == text


def test_several_calls_and_a_call_without_input():
    call = '<tool_call>{"name": "Read", "arguments": {"path": "%s"}}</tool_call>\n'
    text = call % "a" + call % "b" + "<tool_call>Stop</tool_call>"
    assert read(text, size=5)[2] == [("Read", {"path": "a"}), ("Read", {"path": "b"}), ("Stop", {})]


def test_input_may_contain_markup():
    body = "x < y\n<b>[1]</b> </parameter> `code`\n\n<tool_call>\n"
    text = f"<function=Read>\n<parameter=path>\n{body}\n</parameter>\n</function>"
    assert read(text, size=3)[2] == [("Read", {"path": body})]


def test_types_come_from_the_schema():
    pairs = {"path": "7", "all": "true", "tags": '["a"]', "limit": "many", "other": "1"}
    text = "<function=Read>" + "".join(f"<parameter={k}>{v}</parameter>" for k, v in pairs.items()) + "</function>"
    expected = {"path": "7", "all": True, "tags": ["a"], "limit": "many", "other": "1"}
    assert read(text)[2] == [("Read", expected)]


def test_a_real_call_leaves_written_ones_as_text():
    real = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "Stop", "arguments": "{}"}}]}
    shown, _, calls, _ = read(CALLS["hermes"], extra=[chunk(real)])
    assert shown == CALLS["hermes"] and calls == [("Stop", {})]


@pytest.mark.parametrize(
    "text", ["a < b", "a <b> c", "list[0]", "x [TOOL", "<", "`<tool_call>` is a tag", "<tool_call> is a tag"]
)
def test_ordinary_text_is_untouched(text):
    for size in (1, 1000):
        assert read(text, size=size)[0] == text


def test_ordinary_text_is_not_held_back():
    decoder = LenientDecoder("chat", tool_names=SCHEMAS, omit_reasoning=True)
    text = "see <tool_call> tags in text"
    assert "".join(d.content for d in decoder.feed(chunk({"content": text})) if d.kind == "text") == text


def test_a_long_written_input_is_read_quickly():
    started = time.perf_counter()
    text = "<function=Read>\n<parameter=path>\n" + "line of < text\n" * 20000 + "</parameter>\n</function>"
    assert len(read(text, size=15)[2][0][1]["path"]) > 250000
    assert time.perf_counter() - started < 15  # It took 43 s when all of it was searched for every piece.


@pytest.mark.parametrize("size", [1, 4, 1000])
def test_written_reasoning_is_not_part_of_the_answer(size):
    text = "<think>\nplan <b>\n</think>\n\nThe answer </think> is 4."
    assert read(text, size=size)[:2] == ("The answer </think> is 4.", "")
    shown, thoughts, _, _ = read(text, size=size, public_reasoning=True, omit_reasoning=False)
    assert shown == "The answer </think> is 4." and thoughts.strip() == "plan <b>"
    assert read("<think>a</think>" + CALLS["hermes"], size=size)[2] == [("Read", ARGS)]
    assert read("No <think>tag</think>", size=size)[0] == "No <think>tag</think>"


def test_reasoning_that_never_ends_is_shown():
    assert read("<think>it is 4")[0] == "it is 4"
    assert read("<th")[0] == "<th"


@pytest.mark.parametrize("extra", [[], [chunk({"reasoning_content": "hm"})], [chunk({"content": " \n"})]])
def test_an_empty_answer_is_refused_once(extra):
    refused = []
    with pytest.raises(StreamError, match="empty answer"):
        read("", extra=extra, on_empty=lambda: refused.append(1))
    assert refused == [1]
    assert read("", extra=extra, allow_empty=True)[3] == "stop"
    assert read("", extra=extra, finish="length")[3] == "length"


def test_a_call_without_a_name_reaches_the_cli():
    call = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "", "arguments": "{}"}}]}
    assert read("", extra=[chunk(call)], finish="tool_calls")[2] == [("unnamed_tool", {})]


@pytest.mark.parametrize("client,path", [("claude", "/v1/messages"), ("codex", "/v1/responses")])
def test_the_client_is_told_to_ask_again_after_an_empty_answer(client, path):
    """The gateway's own retry policy must not keep the client from doing so."""
    seen = []

    def upstream(request, *, timeout):
        seen.append(request)
        events = [chunk({}), chunk(None, "stop"), SSEEvent("message", "[DONE]")]
        response = io.BytesIO(b"".join(encode_sse("message", event.data) for event in events))
        response.headers, response.status = {"Content-Type": "text/event-stream"}, 200
        return response

    config = GatewayConfig(
        "chat",
        "https://example.invalid/v1",
        "synthetic",
        "local",
        client_profile=client,
        messages_usage_policy="deferred",
        retry_policy=RetryPolicy(),
    )
    question = {"role": "user", "content": "hi"}
    body = {"model": "m", "stream": True}
    body |= {"messages": [question], "max_tokens": 9} if client == "claude" else {"input": [question]}
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, upstream_open=upstream))
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        for expected in (502, 200):
            connection = HTTPConnection(*server.server_address, timeout=10)
            connection.request("POST", path, json.dumps(body), {"Authorization": "Bearer local"})
            answer = connection.getresponse()
            assert answer.status == expected, answer.read()
            assert answer.getheader("x-should-retry") == ("true" if expected == 502 else None)
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
    assert len(seen) == 2


@pytest.mark.parametrize("lenient", [False, True])
def test_a_required_call_that_did_not_come_is_left_to_the_cli(lenient):
    tool = {"type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}}
    policy = BoundToolPolicy({"tools": [tool], "tool_choice": "required"}, "chat", client_checks_calls=lenient)
    with contextlib.nullcontext() if lenient else pytest.raises(ToolPolicyViolation):
        policy.finish()


@pytest.mark.parametrize(
    "text",
    [
        "<tool_call>Read" + "<arg_key>a</arg_key><arg_value>b</arg_value>" * 500,
        "<tool_call>Read" + "<arg_key>a</arg_key>" * 500,
        "<function=Read>" + "<parameter=a>" * 20_000 + "</function>",
        '<invoke name="Read">' + '<parameter name="a">' * 10_000 + "</invoke>",
    ],
)
def test_missing_closing_tags_do_not_stall_the_answer(text):
    started = time.monotonic()
    shown, _, calls, _ = read(text)
    assert time.monotonic() - started < 5
    assert not calls
    assert shown == text
