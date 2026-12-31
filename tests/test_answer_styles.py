"""The same answer in the ways different servers write it; the CLI must get exactly that answer."""

import itertools
import json

import pytest
from test_same_api_repairs import (
    CALL,
    MESSAGE,
    RESPONSE,
    RESPONSES,
    TEXT,
    USAGE,
    chunk,
    converted,
    item,
    relayed,
    understood,
    wire,
)

INPUTS = [{"a": 1}, {}, {"p": 'x"y', "q": [1, None]}]
NAMES = ["Read", "Bash", "Write"]
CALLS = list(zip(NAMES, INPUTS, strict=True))


def both(protocol, raw):
    """What the CLI understands on the same-API path and on the converting one."""
    for target, out in ((protocol, relayed(protocol, raw)), converted(protocol, raw)):
        yield [
            entry if isinstance(entry, str) else (entry[0], json.loads(entry[1])) for entry in understood(target, out)
        ]


def chat_call(position, name, arguments, *, index, call_id):
    call = {"type": "function", "function": {"name": name, "arguments": arguments}}
    if index is not None:
        call["index"] = index(position)
    return {**call, "id": f"c{position}"} if call_id else call


@pytest.mark.parametrize("index", [None, lambda _: 0, lambda position: position], ids=["none", "zero", "counted"])
@pytest.mark.parametrize("call_id", [True, False], ids=["id", "no-id"])
@pytest.mark.parametrize("form", [json.dumps, dict], ids=["text", "object"])
@pytest.mark.parametrize("together", [True, False], ids=["one-chunk", "chunks"])
@pytest.mark.parametrize("ends", [True, False], ids=["with-finish", "then-finish"])
def test_parallel_chat_calls_stay_apart(index, call_id, form, together, ends):
    calls = [
        chat_call(place, name, form(given), index=index, call_id=call_id) for place, (name, given) in enumerate(CALLS)
    ]
    groups = [calls] if together else [[call] for call in calls]
    chunks = [chunk({"tool_calls": group}) for group in groups]
    if ends:
        chunks[-1]["choices"][0]["finish_reason"] = "tool_calls"
    else:
        chunks.append(chunk({}, "tool_calls"))
    for answer in both("chat", wire("chat", chunks)):
        assert answer == CALLS


def test_a_repeated_name_does_not_split_a_call():
    pieces = ['{"a"', ":1", "}"]
    chunks = [chunk({"tool_calls": [chat_call(0, "Read", piece, index=None, call_id=False)]}) for piece in pieces]
    for answer in both("chat", wire("chat", [*chunks, chunk({}, "tool_calls")])):
        assert answer == [("Read", {"a": 1})]


@pytest.mark.parametrize("arguments", ["", None, "missing"])
def test_a_call_without_input_in_the_last_chunk(arguments):
    call = chat_call(0, "Read", arguments, index=lambda _: 0, call_id=True)
    if arguments == "missing":
        del call["function"]["arguments"]
    for answer in both("chat", wire("chat", [chunk({"tool_calls": [call]}, "tool_calls")])):
        assert answer == [("Read", {})]


@pytest.mark.parametrize("text", ["<", "<tool_call>?", '{"a": 1}', "<think"])
def test_text_that_might_be_a_call_is_not_repeated(text):
    last = chunk({}, "stop")
    last["choices"][0]["message"] = {"role": "assistant", "content": text}
    for answer in both("chat", wire("chat", [chunk({"content": text}), last])):
        assert answer == [text]
    message = {**TEXT, "id": "other", "content": [{"type": "output_text", "text": text}]}
    end = {**RESPONSES[-1], "response": {**RESPONSE, "status": "completed", "output": [message], "usage": USAGE}}
    events = [RESPONSES[0], {**RESPONSES[2], "output_index": 1, "delta": text}, end]
    for answer in both("responses", wire("responses", events)):
        assert answer == [text]


@pytest.mark.parametrize("streamed", list(itertools.product([True, False], repeat=2)))
@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize("call_id", [True, False], ids=["other-id", "no-id"])
def test_unfinished_calls_take_their_input_from_the_final_list(streamed, backwards, call_id):
    """The calls have the same name, no end, and other IDs in the list; none may run twice."""
    inputs = ['{"a": 1}', '{"a": 2}']
    events = [RESPONSES[0]]
    for index, given in enumerate(inputs):
        start = {"type": "function_call", "name": "Read", "arguments": ""}
        events.append(item("added", index, {**start, "call_id": f"s{index}"} if call_id else start))
        if streamed[index]:
            events.append({"type": "response.function_call_arguments.delta", "output_index": index, "delta": given})
    listed = [{**CALL, "id": f"i{n}", "call_id": f"l{n}", "arguments": given} for n, given in enumerate(inputs)]
    listed = listed[::-1] if backwards else listed
    events.append({**RESPONSES[-1], "response": {**RESPONSE, "status": "completed", "output": listed, "usage": USAGE}})
    for answer in both("responses", wire("responses", events)):
        assert sorted(answer, key=str) == [("Read", {"a": 1}), ("Read", {"a": 2})]


def test_text_in_the_start_of_an_endless_block_comes_before_the_call():
    events = [
        {"type": "message_start", "message": MESSAGE},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "Hello"}},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "t", "name": "Read", "input": {"a": 1}},
        },
        {"type": "message_stop"},
    ]
    kinds = [line for line in relayed("messages", wire("messages", events)).splitlines() if b"_delta" in line]
    assert [b"text_delta" in line for line in kinds if line.startswith(b"data") and b"content" in line] == [True, False]


@pytest.mark.parametrize("identified", [True, False], ids=["id", "no-id"])
@pytest.mark.parametrize("form", [json.dumps, dict], ids=["text", "object"])
def test_whole_json_answers_are_repaired(identified, form):
    chat = [chat_call(place, *call, index=None, call_id=identified) for place, call in enumerate(CALLS)]
    for call in chat:
        call["function"]["arguments"] = form(call["function"]["arguments"])
    responses = [{"type": "function_call", "name": name, "arguments": form(given)} for name, given in CALLS]
    messages = [{"type": "tool_use", "name": name, "input": given} for name, given in CALLS]
    if identified:
        responses = [{**call, "call_id": f"c{place}"} for place, call in enumerate(responses)]
        messages = [{**call, "id": f"c{place}"} for place, call in enumerate(messages)]
    text = {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]}
    message = {"role": "assistant", "content": "Hello", "tool_calls": chat}
    bodies = {
        "chat": {"id": "c", "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]},
        "responses": {**RESPONSE, "status": "completed", "output": [text, *responses], "usage": USAGE},
        "messages": {**MESSAGE, "content": [{"type": "text", "text": "Hello"}, *messages], "stop_reason": "tool_use"},
    }
    for protocol, body in bodies.items():
        for answer in both(protocol, json.dumps(body).encode()):
            assert answer == ["Hello", *CALLS], protocol
