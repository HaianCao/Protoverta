"""An emoji cut in half, by a server between two events or by a CLI in its history, never stops the work."""

import json
import threading
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_api_choice import TOOL, gateway

from protoverta.half_characters import HalfCharacters
from protoverta.native_answer import AnswerCompleter
from protoverta.sse import SSEEvent, SSEParser

ROUTES = [(client, upstream) for client in ("messages", "responses") for upstream in ("chat", "messages", "responses")]
FIRST, SECOND = "\ud83d", "\ude00"


def chat(first, second):
    def chunk(delta, reason=None):
        choice = {"index": 0, "delta": delta, "finish_reason": reason}
        return {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [choice]}

    def call(arguments, **start):
        return chunk({"tool_calls": [{"index": 0, **start, "function": {"name": "Read", "arguments": arguments}}]})

    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    yield chunk({"role": "assistant", "content": "a" + first})
    yield chunk({"content": second})
    yield call('{"path":"' + first, id="t", type="function")
    yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": second + '"}'}}]})
    yield {**chunk({}, "tool_calls"), "usage": usage}


def messages(first, second):
    usage = {"input_tokens": 1, "output_tokens": 0}
    message = {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [], "stop_reason": None}
    yield {"type": "message_start", "message": {**message, "stop_sequence": None, "usage": usage}}
    text, call = {"type": "text", "text": ""}, {"type": "tool_use", "id": "t", "name": "Read", "input": {}}
    pieces = (
        ("text_delta", "text", "a" + first, second),
        ("input_json_delta", "partial_json", '{"path":"' + first, ""),
    )
    for index, (block, (kind, field, one, two)) in enumerate(zip((text, call), pieces, strict=True)):
        yield {"type": "content_block_start", "index": index, "content_block": block}
        yield {"type": "content_block_delta", "index": index, "delta": {"type": kind, field: one}}
        yield {"type": "content_block_delta", "index": index, "delta": {"type": kind, field: two or second + '"}'}}
        yield {"type": "content_block_stop", "index": index}
    yield {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}}
    yield {"type": "message_stop"}


def responses(first, second):
    base = {"id": "r", "object": "response", "created_at": 1, "model": "m", "output": []}
    part = {"type": "output_text", "text": "a" + first + second, "annotations": []}
    message = {"type": "message", "id": "i", "role": "assistant", "status": "completed", "content": [part]}
    arguments = '{"path":"' + first + second + '"}'
    call = {"type": "function_call", "id": "f", "call_id": "t", "name": "Read", "arguments": arguments}
    yield {"type": "response.created", "response": {**base, "status": "in_progress"}}
    for index, (item, empty, one, two) in enumerate(
        ((message, {"content": []}, "a" + first, second), (call, {"arguments": ""}, '{"path":"' + first, second + '"}'))
    ):
        kind = "output_text" if index == 0 else "function_call_arguments"
        place = {"item_id": item["id"], "output_index": index, **({} if index else {"content_index": 0})}
        yield {"type": "response.output_item.added", "output_index": index, "item": {**item, **empty}}
        if index == 0:
            yield {"type": "response.content_part.added", **place, "part": {**part, "text": ""}}
        yield {"type": f"response.{kind}.delta", **place, "delta": one}
        yield {"type": f"response.{kind}.delta", **place, "delta": two}
        yield {"type": "response.output_item.done", "output_index": index, "item": item}
    usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    yield {
        "type": "response.completed",
        "response": {**base, "status": "completed", "output": [message, call], "usage": usage},
    }


ANSWERS = {"chat": chat, "messages": messages, "responses": responses}


@contextmanager
def provider(raw, received=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if received is not None:
                received.append(json.loads(body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def stream(api, first=FIRST, second=SECOND):
    events = b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in ANSWERS[api](first, second))
    return events + (b"data: [DONE]\n\n" if api == "chat" else b"")


def ask(url, client, text="hi"):
    if client == "messages":
        body = {
            "max_tokens": 50,
            "messages": [{"role": "user", "content": text}],
            "tools": [{"name": "Read", "input_schema": TOOL}],
        }
    else:
        body = {
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}],
            "tools": [{"type": "function", "name": "Read", "parameters": TOOL}],
        }
    connection = HTTPConnection(url.removeprefix("http://").split("/")[0], timeout=10)
    headers = {"Authorization": "Bearer token"}
    connection.request("POST", f"/v1/{client}", json.dumps({"model": "m", "stream": True, **body}), headers)
    response = connection.getresponse()
    raw = response.read()
    assert response.status == 200, raw
    return [json.loads(event.data) for event in SSEParser().feed(raw)]


def seen_by(client, events):
    """The text and the tool input as the CLI reads them."""
    if client == "messages":
        deltas = [event["delta"] for event in events if event["type"] == "content_block_delta"]
        return "".join(d.get("text", "") for d in deltas), "".join(d.get("partial_json", "") for d in deltas)
    message, call = [event["item"] for event in events if event["type"] == "response.output_item.done"]
    return message["content"][0]["text"], call["arguments"]


@pytest.mark.parametrize(("client", "upstream"), ROUTES)
def test_the_halves_of_two_events_are_joined(client, upstream):
    with provider(stream(upstream)) as base, gateway(base, upstream, client) as url:
        text, arguments = seen_by(client, ask(url, client))
    assert (text, json.loads(arguments)) == ("a😀", {"path": "😀"})


@pytest.mark.parametrize(("first", "second"), [(FIRST, "z"), ("z", FIRST), ("z", SECOND)])
@pytest.mark.parametrize(("client", "upstream"), ROUTES)
def test_a_single_half_does_not_break_the_answer(client, upstream, first, second):
    with provider(stream(upstream, first, second)) as base, gateway(base, upstream, client) as url:
        text, arguments = seen_by(client, ask(url, client))
    assert text.startswith("a")
    assert "z" in text
    assert "z" in json.loads(arguments)["path"]


@pytest.mark.parametrize(("client", "upstream"), ROUTES)
def test_a_half_in_the_history_does_not_block_the_conversation(client, upstream):
    received = []
    with provider(stream(upstream, "", "z"), received) as base, gateway(base, upstream, client) as url:
        ask(url, client, "cut " + FIRST)
    json.dumps(received, ensure_ascii=False).encode()
    assert "cut " in json.dumps(received)


def test_a_whole_emoji_written_as_escapes_stays_as_it_is():
    event = SSEEvent("x", json.dumps({"type": "x", "delta": "😀"}))
    assert AnswerCompleter("messages").feed(event) == [event]


def test_only_text_with_escapes_is_looked_at_more_closely():
    halves = HalfCharacters()
    assert not halves.concerns('{"text": "plain"}')
    assert halves.mend({"text": "a" + FIRST}) == {"text": "a"}
    assert halves.concerns('{"text": "plain"}')
    assert halves.mend({"text": SECOND + "b"}) == {"text": "😀b"}


def test_a_second_half_without_a_first_is_replaced():
    halves = HalfCharacters()
    assert halves.mend({"text": SECOND + "b"}) == {"text": "\ufffdb"}
    assert halves.mend({"text": "a" + FIRST}) == {"text": "a"}
    assert halves.mend({"text": "b"}) == {"text": "b"}
    assert not halves.waiting


def test_a_half_in_a_field_name_waits_for_nothing():
    halves = HalfCharacters()
    assert halves.mend({"a" + FIRST: "b"}) == {"a\ufffd": "b"}
    assert not halves.waiting
