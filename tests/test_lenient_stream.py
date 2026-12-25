"""Provider deviations that must not end a Claude Code or Codex turn."""

import json

import pytest

from protoverta.errors import UnsupportedFeatureError
from protoverta.lenient_stream import LenientDecoder, portable_answer
from protoverta.sse import SSEParser
from protoverta.stream_pipe import StreamTranscoder
from protoverta.streaming import StreamError, UnsupportedStreamFeatureError, UpstreamReportedError

OBJECT = '{"c":"x"}'


def decoder(protocol, **options):
    options = {"omit_reasoning": True, "model": "asked", "tool_names": ["Read"], **options}
    return LenientDecoder(protocol, **options)


def wire(events):
    return "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events).encode()


def run(protocol, raw, **options):
    """Text, calls and finish reason a Codex or Claude client receives."""
    raw = raw if isinstance(raw, bytes) else wire(raw)
    target = "responses" if protocol != "responses" else "messages"
    pipe = StreamTranscoder(protocol, target, messages_usage_policy="deferred", decoder=decoder(protocol, **options))
    out = b"".join(pipe.feed(raw[i : i + 7]) for i in range(0, len(raw), 7)) + pipe.finish()
    events = [json.loads(line[6:]) for line in out.decode().splitlines() if line.startswith("data: ")]
    text, calls, reason = "", {}, None
    for event in events:
        kind, item = event["type"], event.get("item") or event.get("content_block") or {}
        delta = event.get("delta")
        if kind == "response.output_text.delta":
            text += delta
        elif kind == "content_block_delta" and delta["type"] == "text_delta":
            text += delta["text"]
        elif kind in ("response.output_item.added", "content_block_start") and "name" in item:
            key = event.get("output_index", event.get("index"))
            calls[key] = [item["name"], item.get("call_id", item["id"]), ""]
        elif kind == "response.function_call_arguments.delta":
            calls[event["output_index"]][2] += delta
        elif kind == "content_block_delta":
            calls[event["index"]][2] += delta["partial_json"]
        elif kind == "message_delta":
            reason = delta["stop_reason"]
        elif kind in ("response.completed", "response.incomplete"):
            reason = event["response"]["status"]
    return text, [tuple(value) for value in calls.values()], reason


def chat(delta=None, finish=None, **extra):
    return {"id": "c", "model": "m", "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra}


def chat_call(name="Read", call_id="c1", arguments=OBJECT, index=0):
    call = {"index": index, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
    return {"tool_calls": [{key: value for key, value in call.items() if value is not None}]}


@pytest.mark.parametrize(
    "events",
    [
        [chat({"content": "a", "annotations": [1], "images": [{}], "vendor": 1}), chat(None, "stop"), "[DONE]"],
        [chat({"content": [{"type": "text", "text": "a"}]}), chat(None, "eos"), "[DONE]"],
        [chat({"content": "a"}), "[DONE]"],
        [chat({"content": "a"}), chat(None, "stop")],
        [chat({"content": "a"}, model=None), chat(None, "stop", usage={"prompt_tokens": -1}), "[DONE]"],
        [chat({"content": "a"}), chat(None, "stop", usage={"prompt_tokens": 5.0, "completion_tokens": 1.0})],
        [{"id": "c", "model": "m"}, chat({"refusal": "a"}), chat(None, "stop"), "[DONE]"],
        [{"id": "c", "model": "m", "choices": [{"message": {"content": "a"}, "finish_reason": "stop"}]}, "[DONE]"],
        [chat(None, "stop"), chat({"content": "a"}), "[DONE]"],
        [chat({"content": "a"}), chat({"content": "", "reasoning_content": "late"}), chat(None, "stop"), "[DONE]"],
    ],
)
def test_chat_text_survives_deviations(events):
    assert run("chat", events) == ("a", [], "completed")


@pytest.mark.parametrize(
    "events,expected",
    [
        ([chat(chat_call("functions.Read"))], ("Read", "c1", OBJECT)),
        ([chat(chat_call(" read "))], ("Read", "c1", OBJECT)),
        ([chat(chat_call("Read<|channel|>json"))], ("Read", "c1", OBJECT)),
        ([chat(chat_call("Unknown"))], ("Unknown", "c1", OBJECT)),
        ([chat(chat_call(arguments={"c": "x"}))], ("Read", "c1", '{"c": "x"}')),
        ([chat(chat_call(arguments=json.dumps(OBJECT)))], ("Read", "c1", OBJECT)),
        ([chat(chat_call(arguments='{"c": cut'))], ("Read", "c1", '{"c": cut')),
        ([chat(chat_call(arguments="")), chat(chat_call(None, "other", OBJECT))], ("Read", "c1", OBJECT)),
        ([chat(chat_call(None, "c1", '{"c":')), chat(chat_call("Read", None, '"x"}'))], ("Read", "c1", OBJECT)),
    ],
)
def test_chat_calls_survive_deviations(events, expected):
    assert run("chat", [*events, chat(None, "tool_calls"), "[DONE]"]) == ("", [expected], "completed")


@pytest.mark.parametrize("call_id", [None, "", "c1", "used"])
def test_missing_and_repeated_call_ids_are_replaced(call_id):
    events = [chat(chat_call()), chat(chat_call(call_id=call_id, index=1)), chat(None, "tool_calls"), "[DONE]"]
    _, calls, _ = run("chat", events, used_call_ids=["used"])
    ids = [call[1] for call in calls]
    assert ids[0] == "c1" and ids[1].startswith("call_") and len(set(ids)) == 2


def test_line_breaks_around_calls_do_not_become_text_blocks():
    events = [chat({"content": "\n\n"}), chat(chat_call()), chat({"content": "\n"}), chat(None, "tool_calls"), "[DONE]"]
    assert run("chat", events)[0] == ""
    events = [chat({"content": "\n"}), chat({"content": " a"}), chat({"content": "\n"}), chat(None, "stop"), "[DONE]"]
    assert run("chat", events)[0] == "\n a\n"


@pytest.mark.parametrize(
    "events,error",
    [
        ([chat({"content": "a"})], StreamError),
        ([], StreamError),
        (["[DONE]"], StreamError),
        ([chat({}), chat(None, "tool_calls"), "[DONE]"], StreamError),
        ([chat({"content": "a"}), chat(None, "error"), "[DONE]"], UpstreamReportedError),
        ([{"error": "boom"}], UpstreamReportedError),
        ([{"object": "error", "message": "boom"}], UpstreamReportedError),
        ([chat({"content": "a"}), chat(None, "content_filter"), "[DONE]"], UnsupportedStreamFeatureError),
    ],
)
def test_unfinished_failed_and_filtered_answers_still_fail(events, error):
    with pytest.raises(error):
        run("chat", events)


def block(index, start, *deltas):
    yield {"type": "content_block_start", "index": index, "content_block": start}
    yield from ({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas)
    yield {"type": "content_block_stop", "index": index}


def messages(*blocks, stop="end_turn"):
    return [
        {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 5, "output_tokens": 1}}},
        {"type": "vendor.notice"},
        *(event for index, parts in enumerate(blocks) for event in block(index, *parts)),
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]


TEXT = ({"type": "text", "text": ""}, {"type": "text_delta", "text": "a"})
CITED = ({"type": "text", "text": "", "citations": []}, {"type": "citations_delta", "citation": {}}, TEXT[1])
HOSTED = (
    {"type": "server_tool_use", "id": "s", "name": "web_search"},
    {"type": "input_json_delta", "partial_json": "{}"},
)


@pytest.mark.parametrize(
    "events",
    [
        messages(HOSTED, TEXT),
        messages(({"type": "fallback"},), CITED),
        messages(TEXT, stop="stop_sequence"),
        messages(TEXT, stop="pause_turn"),
        messages(TEXT, stop=None),
        messages(TEXT)[:-1],
        [*messages(TEXT), "[DONE]"],
        [event for event in messages(TEXT) if event["type"] != "content_block_stop"],
        messages(TEXT)[2:],
    ],
)
def test_messages_text_survives_deviations(events):
    assert run("messages", events) == ("a", [], "completed")


def test_messages_tool_input_may_arrive_in_the_opening_event_or_be_cut_short():
    tool = {"type": "tool_use", "id": "t", "name": "Read"}
    assert run("messages", messages(({**tool, "input": {"c": "x"}},), stop="tool_use"))[1][0][2] == '{"c": "x"}'
    cut = messages(({**tool, "input": {}}, {"type": "input_json_delta", "partial_json": '{"c'}), stop="max_tokens")
    assert run("messages", cut) == ("", [("Read", "t", '{"c')], "incomplete")
    with pytest.raises(UnsupportedStreamFeatureError):
        run("messages", messages(TEXT, stop="refusal"))


MESSAGE = {
    "type": "message",
    "phase": "final_answer",
    "content": [{"type": "output_text", "text": "ab", "annotations": [1]}],
}
CALL = {"type": "function_call", "call_id": "c1", "name": "Read", "arguments": OBJECT}


def responses(*events, output=(), status="completed", **extra):
    final = {"id": "r", "model": "m", "status": status, "output": list(output), **extra}
    return [
        {"type": "response.created", "response": {"model": "m"}},
        *events,
        {"type": f"response.{status}", "response": final},
    ]


def done(item, index=0):
    return {"type": "response.output_item.done", "output_index": index, "item": item}


@pytest.mark.parametrize(
    "events",
    [
        responses(output=[MESSAGE]),
        responses(done(MESSAGE), output=[MESSAGE]),
        responses({"type": "response.output_text.delta", "delta": "a"}, done(MESSAGE), output=[MESSAGE]),
        responses(
            {"type": "response.output_text.delta", "delta": "ab"}, {"type": "response.output_text.done", "text": "ab"}
        ),
        responses(
            {"type": "keepalive"}, {"type": "response.vendor"}, done({"type": "web_search_call"}), done(MESSAGE, 1)
        ),
        responses(done({"type": "reasoning", "encrypted_content": "x"}), done(MESSAGE, 1), usage={"input_tokens": "x"}),
        responses(done(MESSAGE))[1:],
    ],
)
def test_responses_text_survives_deviations(events):
    assert run("responses", events) == ("ab", [], "end_turn")


@pytest.mark.parametrize(
    "events",
    [
        responses(output=[CALL]),
        responses(done(CALL), output=[CALL]),
        responses({"type": "response.output_item.added", "item": {**CALL, "arguments": ""}}, done(CALL), output=[CALL]),
        responses(
            {"type": "response.output_item.added", "item": {**CALL, "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "delta": OBJECT},
            {"type": "response.function_call_arguments.done", "arguments": OBJECT},
            done(CALL),
        ),
    ],
)
def test_responses_calls_survive_deviations(events):
    assert run("responses", events) == ("", [("Read", "c1", OBJECT)], "tool_use")


def test_responses_failures_and_limits():
    assert run("responses", responses(done(MESSAGE), status="incomplete"))[2] == "max_tokens"
    with pytest.raises(UpstreamReportedError, match="boom"):
        run("responses", responses(status="failed", error={"message": "boom"}))
    with pytest.raises(UnsupportedStreamFeatureError):
        run("responses", responses(status="incomplete", incomplete_details={"reason": "content_filter"}))


ANSWERS = {
    "chat": {"model": "m", "choices": [{"message": {"content": "ab", **chat_call()}, "finish_reason": "tool_calls"}]},
    "messages": {
        "model": "m",
        "content": [
            {"type": "text", "text": "ab"},
            {"type": "tool_use", "id": "c1", "name": "Read", "input": {"c": "x"}},
        ],
        "stop_reason": "tool_use",
    },
    "responses": {"model": "m", "status": "completed", "output": [MESSAGE, CALL]},
}


@pytest.mark.parametrize("protocol", ANSWERS)
def test_a_json_answer_is_read_both_as_json_and_instead_of_a_stream(protocol):
    body = ANSWERS[protocol]
    message = portable_answer(body, decoder(protocol))["choices"][0]["message"]
    assert message["content"] == "ab"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"c": "x"}
    text, calls, _ = run(protocol, json.dumps(body, indent=1).encode())
    assert text == "ab" and calls[0][:2] == ("Read", "c1")


def test_json_answers_that_are_not_answers_fail_clearly():
    with pytest.raises(UpstreamReportedError, match="web page"):
        run("chat", b"<!doctype html><html></html>")
    with pytest.raises(UpstreamReportedError, match="boom"):
        run("chat", b'{"error": {"message": "boom"}}')
    with pytest.raises(UnsupportedFeatureError):
        portable_answer({"choices": [{"message": {}, "finish_reason": "content_filter"}]}, decoder("chat"))


def test_last_event_without_a_blank_line_and_broken_utf8():
    raw = wire([chat({"content": "a"}), chat(None, "stop")]) + b"data: [DONE]"
    assert run("chat", raw) == ("a", [], "completed")
    assert run("chat", raw.replace(b'"a"', b'"\xff"'))[0] == "\ufffd"


def answer(raw, step=5):
    pipe = StreamTranscoder("chat", "messages", decoder=decoder("chat"), messages_usage_policy="deferred")
    out = b"".join(pipe.feed(raw[index : index + step]) for index in range(0, len(raw), step)) + pipe.finish()
    events = [json.loads(event.data) for event in SSEParser().feed(out)]
    return "".join(event["delta"].get("text", "") for event in events if event["type"] == "content_block_delta")


def piece(text):
    return b"data: " + json.dumps({"choices": [{"delta": {"content": text}}]}).encode() + b"\n\n"


STOP = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (b"\xef\xbb\xbf" + piece("hello") + STOP, "hello"),
        (b"data:\n\n" + piece("hel") + b"data: \n\n" + piece("lo") + STOP, "hello"),
        (piece("hi \ud83d") + piece("\ude00!") + STOP, "hi \U0001f600!"),
        (piece("cut \ud83d") + piece("off") + STOP, "cut off"),
        (piece("\ude00 end") + STOP, "\ufffd end"),
    ],
)
def test_marks_empty_events_and_split_emoji_do_not_break_an_answer(raw, text):
    assert answer(raw) == text


def test_one_event_may_hold_a_large_file():
    assert len(answer(piece("x" * 3_000_000) + STOP, 4096)) == 3_000_000
