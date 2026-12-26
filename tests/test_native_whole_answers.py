"""A provider that ignores ``stream: true`` and sends its answer as one JSON object."""

import json

import pytest

from protoverta.sse import SSEParser
from protoverta.stream_pipe import StreamValidator
from protoverta.streaming import StreamError

ANSWERS = {
    "chat": {
        "id": "c",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "hello",
                    "tool_calls": [{"id": "t", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
                },
                "finish_reason": "tool_calls",
            }
        ],
    },
    "messages": {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "hm", "signature": "s"},
            {"type": "text", "text": "hello"},
            {"type": "tool_use", "id": "t", "name": "f", "input": {"a": 1}},
        ],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 4},
    },
    "responses": {
        "id": "r",
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]}],
    },
}


def stream(protocol, raw, size=7, whole_answers=True):
    pipe = StreamValidator(protocol, whole_answers=whole_answers)
    wire = b"".join(pipe.feed(raw[at : at + size]) for at in range(0, len(raw), size)) + pipe.finish()
    return SSEParser().feed(wire)


@pytest.mark.parametrize("protocol", ANSWERS)
def test_a_whole_answer_becomes_a_valid_stream(protocol):
    raw = b"\n " + json.dumps(ANSWERS[protocol]).encode()
    events = stream(protocol, raw)
    again = StreamValidator(protocol)
    for event in events:
        again.decoder.feed(event)
    again.finish()
    text = "".join(event.data for event in events)
    assert "hello" in text and '"t"' in text or protocol == "responses"
    with pytest.raises(StreamError):
        stream(protocol, raw, whole_answers=False)


def test_message_blocks_are_sent_the_way_a_client_puts_them_together():
    events = [json.loads(event.data) for event in stream("messages", json.dumps(ANSWERS["messages"]).encode())]
    assert events[0]["message"]["content"] == [] and events[0]["message"]["stop_reason"] is None
    deltas = [event["delta"] for event in events if event["type"] == "content_block_delta"]
    assert [delta["type"] for delta in deltas] == [
        "thinking_delta",
        "signature_delta",
        "text_delta",
        "input_json_delta",
    ]
    assert json.loads(deltas[-1]["partial_json"]) == {"a": 1}
    assert events[-2]["delta"]["stop_reason"] == "tool_use" and events[-2]["usage"]["output_tokens"] == 4


@pytest.mark.parametrize("status", ["incomplete", "failed"])
def test_a_response_keeps_its_status(status):
    body = {**ANSWERS["responses"], "status": status}
    assert stream("responses", json.dumps(body).encode())[-1].event == f"response.{status}"


@pytest.mark.parametrize("protocol", ANSWERS)
@pytest.mark.parametrize("raw", [b"", b"{", b"{}x", b"<html>", b'{"choices": [1], "content": 5}'])
def test_anything_else_is_a_stream_error_or_an_empty_answer(protocol, raw):
    try:
        events = stream(protocol, raw)
    except StreamError:
        return
    assert raw.startswith(b'{"choices"') and protocol != "chat" and events
