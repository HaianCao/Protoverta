"""Real OpenAI-compatible servers deviate from Chat; a usable answer must survive.

Every case checks the delivered content, not merely the absence of an error.
"""

import json

import pytest

from protoverta import StreamTranscoder, convert_request, convert_response
from protoverta.cli_requests import prepare_claude_request
from protoverta.profiles import prepare_codex_request
from protoverta.sse import SSEParser, encode_sse
from protoverta.streaming import StreamError

TARGETS = ("messages", "responses")
USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


def chunk(delta=None, reason=None, **extra):
    return {
        "object": "chat.completion.chunk",
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        **extra,
    }


def tail(**usage):
    return {"object": "chat.completion.chunk", "model": "m", "choices": [], "usage": {**USAGE, **usage}}


def call(index=0, call_id="a", name="ls", arguments="{}"):
    return {"index": index, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def tools(*calls):
    return {"tool_calls": list(calls)}


def run(chunks, target, *, done=True):
    pipe = StreamTranscoder("chat", target, messages_usage_policy="deferred", omit_reasoning=True)
    raw = b"".join(encode_sse("message", json.dumps(item)) for item in chunks)
    raw += encode_sse("message", "[DONE]") if done else b""
    events = [(e.event, json.loads(e.data)) for e in SSEParser().feed(pipe.feed(raw) + pipe.finish())]
    text, calls, reason = "", [], None
    for kind, body in events:
        if target == "responses" and kind in {"response.completed", "response.incomplete"}:
            for item in body["response"]["output"]:
                if item["type"] == "message":
                    text += item["content"][0]["text"]
                else:
                    calls.append((item["call_id"], item["name"], item["arguments"]))
            reason = body["response"]["status"]
        elif kind == "content_block_start" and body["content_block"]["type"] == "tool_use":
            calls.append((body["content_block"]["id"], body["content_block"]["name"], ""))
        elif kind == "content_block_delta" and body["delta"]["type"] == "text_delta":
            text += body["delta"]["text"]
        elif kind == "content_block_delta":
            calls[-1] = (*calls[-1][:2], calls[-1][2] + body["delta"]["partial_json"])
        elif kind == "message_delta":
            reason = body["delta"]["stop_reason"]
    return text, calls, reason


END_TOOL = {"messages": "tool_use", "responses": "completed"}
LONE = [("a", "ls", '{"p":1}')]
SPLIT = call(arguments='{"p"')


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "chunks,calls",
    [
        ([chunk(tools(SPLIT)), chunk(tools(call(0, None, None, ":1}")))], LONE),
        ([chunk(tools(SPLIT)), chunk(tools(call(0, "", "", ":1}")))], LONE),
        ([chunk(tools(SPLIT)), chunk(tools({"function": {"arguments": ":1}"}}))], LONE),
        ([chunk(tools(call(arguments=None))), chunk(tools(call(0, None, None, '{"p":1}')))], LONE),
        ([chunk(tools(call(arguments="")))], [("a", "ls", "{}")]),
        ([chunk(tools({k: v for k, v in call(arguments='{"p":1}').items() if k != "index"}))], LONE),
        # Parallel calls without indexes, and all sent as index 0.
        (
            [chunk(tools(*({k: v for k, v in call(call_id=i).items() if k != "index"} for i in "ab")))],
            [("a", "ls", "{}"), ("b", "ls", "{}")],
        ),
        ([chunk(tools(call())), chunk(tools(call(call_id="b")))], [("a", "ls", "{}"), ("b", "ls", "{}")]),
    ],
    ids=["null-id", "empty-id", "no-index", "null-args", "no-args", "no-index-first", "two-no-index", "two-index-0"],
)
@pytest.mark.parametrize("reason", ["tool_calls", "stop"])
def test_tool_calls_survive_loose_deltas(target, chunks, calls, reason):
    assert run([*chunks, chunk({}, reason), tail()], target) == ("", calls, END_TOOL[target])


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "chunks",
    [
        [{"model": "", "object": "", "choices": [], "prompt_filter_results": []}, chunk({"content": "hi"}, "stop")],
        [chunk({"content": "hi", "audio": None, "name": "", "tool_calls": None}, ""), chunk(None, "stop")],
        [chunk({"content": "hi"}, service_tier="on_demand"), chunk({}, "stop", service_tier="standard")],
        [chunk({"content": "hi"}, usage=USAGE), chunk({}, "stop", usage=USAGE), chunk({"content": ""}, None)],
        [chunk({"content": "hi"}, "tool_calls")],
    ],
    ids=["azure-preamble", "null-fields", "unknown-tier", "cumulative-usage", "tool-finish-without-call"],
)
@pytest.mark.parametrize("done", [True, False])
def test_text_survives_loose_envelopes(target, chunks, done):
    expected = {"messages": "end_turn", "responses": "completed"}[target]
    assert run([*chunks, tail()], target, done=done) == ("hi", [], expected)


@pytest.mark.parametrize("target", TARGETS)
def test_unfinished_stream_without_done_is_still_an_interruption(target):
    with pytest.raises(StreamError):
        run([chunk({"content": "hi"})], target, done=False)


@pytest.mark.parametrize("target", TARGETS)
def test_text_after_the_finish_is_still_rejected(target):
    with pytest.raises(StreamError, match="after finish_reason"):
        run([chunk({"content": "hi"}, "stop"), chunk({"content": "late"})], target)


@pytest.mark.parametrize("target", TARGETS)
def test_call_cut_by_the_output_limit_reports_the_limit(target):
    _, calls, reason = run([chunk(tools(SPLIT)), chunk({}, "length"), tail()], target)
    assert calls == [("a", "ls", '{"p"')]
    assert reason == {"messages": "max_tokens", "responses": "incomplete"}[target]


def test_contradictory_usage_details_are_unknown_not_zero():
    body = {
        "model": "m",
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {**USAGE, "completion_tokens_details": {"reasoning_tokens": 9}},
    }
    usage = convert_response(body, "chat", "responses")["usage"]
    assert (usage["input_tokens"], usage["output_tokens"]) == (3, 2)
    assert usage.get("output_tokens_details", {}).get("reasoning_tokens") != 9


def test_cached_tokens_without_a_total_are_unknown():
    usage = {"completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 5}}
    body = {
        "model": "m",
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": usage,
    }
    result = convert_response(body, "chat", "messages", messages_usage_policy="deferred")
    assert result["usage"] == {"input_tokens": 0, "output_tokens": 3}


# History that Claude Code and Codex really resend.
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
USE = [{"type": "tool_use", "id": i, "name": "ls", "input": {}} for i in ("a", "b")]


def claude_to_chat(*turns, **extra):
    body = {
        "model": "m",
        "max_tokens": 9,
        "tools": [{"name": "ls", "description": "", "input_schema": {"type": "object", "properties": {}}}],
        "messages": [{"role": "user", "content": "go"}, *turns],
        **extra,
    }
    return convert_request(prepare_claude_request(body), "messages", "chat", arrange_history=True)


def test_images_follow_the_complete_run_of_tool_results():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
    messages = claude_to_chat(
        {"role": "assistant", "content": USE},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": [image]}]},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "b", "content": "ok"}, {"type": "text", "text": "next"}],
        },
    )["messages"]
    assert [message["role"] for message in messages[1:]] == ["assistant", "tool", "tool", "user"]
    assert [message["tool_call_id"] for message in messages[2:4]] == ["a", "b"]
    assert [part["type"] for part in messages[4]["content"]] == ["text", "image_url", "text"]
    assert "tool call a" in messages[4]["content"][0]["text"]


def test_remark_after_a_tool_call_moves_before_it():
    messages = claude_to_chat(
        {"role": "assistant", "content": [USE[0], {"type": "text", "text": "checking"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"}]},
    )["messages"]
    assert messages[1]["content"] == "checking"
    assert messages[1]["tool_calls"][0]["id"] == "a"


def test_foreign_thinking_history_is_left_out():
    thinking = {"type": "thinking", "thinking": "private", "signature": "s"}
    messages = claude_to_chat(
        {"role": "assistant", "content": [thinking]},
        {"role": "assistant", "content": [thinking, {"type": "text", "text": "answer"}]},
        {"role": "user", "content": "more"},
    )["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert "private" not in json.dumps(messages)


@pytest.mark.parametrize("effort,sent", [("low", "low"), ("high", "high"), ("xhigh", "high"), ("max", "high")])
def test_cli_only_effort_levels_use_the_nearest_portable_one(effort, sent):
    assert claude_to_chat(output_config={"effort": effort})["reasoning_effort"] == sent


def test_codex_encrypted_reasoning_history_is_left_out():
    body = {
        "model": "m",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
            {"type": "reasoning", "id": "r", "summary": [], "encrypted_content": "opaque"},
        ],
    }
    assert [item["type"] for item in prepare_codex_request(body, "chat")["input"]] == ["message"]
