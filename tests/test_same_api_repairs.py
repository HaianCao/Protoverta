"""A CLI gets the same answer whether its provider speaks its own API or another one.

Every field of a valid stream is removed, emptied or written in another type, and every
event is left out or sent twice. What the converting reader understands must also reach
the CLI when the stream is only passed on.
"""

import copy
import itertools
import json

import pytest

from protoverta.lenient_stream import LenientDecoder
from protoverta.native_answer import AnswerCompleter
from protoverta.sse import SSEEvent, SSEParser, encode_sse
from protoverta.stream_pipe import StreamTranscoder, StreamValidator

INPUT = '{"a":1}'


def block(kind, index, **fields):
    return {"type": f"content_block_{kind}", "index": index, **fields}


MESSAGE = {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [], "stop_reason": None}
MESSAGES = [
    {"type": "message_start", "message": {**MESSAGE, "usage": {"input_tokens": 9, "output_tokens": 1}}},
    block("start", 0, content_block={"type": "text", "text": ""}),
    block("delta", 0, delta={"type": "text_delta", "text": "Hello"}),
    block("stop", 0),
    block("start", 1, content_block={"type": "tool_use", "id": "t1", "name": "Read", "input": {}}),
    block("delta", 1, delta={"type": "input_json_delta", "partial_json": INPUT}),
    block("stop", 1),
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
    {"type": "message_stop"},
]
TEXT = {"type": "message", "id": "i1", "role": "assistant", "content": [{"type": "output_text", "text": "Hello"}]}
CALL = {"type": "function_call", "id": "i2", "call_id": "c1", "name": "Read", "arguments": INPUT}
RESPONSE = {"id": "r1", "object": "response", "status": "in_progress", "output": []}
USAGE = {"input_tokens": 9, "output_tokens": 5, "total_tokens": 14}


def item(kind, index, value):
    return {"type": f"response.output_item.{kind}", "output_index": index, "item": value}


RESPONSES = [
    {"type": "response.created", "response": RESPONSE},
    item("added", 0, {**TEXT, "content": []}),
    {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "Hello"},
    item("done", 0, TEXT),
    item("added", 1, {**CALL, "arguments": ""}),
    {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": INPUT},
    item("done", 1, CALL),
    {
        "type": "response.completed",
        "response": {**RESPONSE, "status": "completed", "output": [TEXT, CALL], "usage": USAGE},
    },
]


def chunk(delta, finish=None):
    return {"id": "c", "model": "m", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


CHAT = [
    chunk({"role": "assistant", "content": "Hello"}),
    chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "Read"}}]}),
    chunk({"tool_calls": [{"index": 0, "function": {"arguments": INPUT}}]}),
    chunk({}, "tool_calls"),
]
STREAMS = {"messages": MESSAGES, "responses": RESPONSES, "chat": CHAT}
EXPECTED = ["Hello", ("Read", INPUT)]


def wire(protocol, events, originals=None):
    names = [event.get("type", "message") for event in originals or events]
    done = b"data: [DONE]\n\n" if protocol == "chat" else b""
    return b"".join(encode_sse(name, json.dumps(event)) for name, event in zip(names, events, strict=True)) + done


def relayed(protocol, raw):
    pipe = StreamValidator(protocol, tolerant=True)
    return pipe.feed(raw) + pipe.finish()


def converted(protocol, raw):
    decoder = LenientDecoder(protocol, omit_reasoning=True, model="m", tool_names=["Read"])
    target = "responses" if protocol == "messages" else "messages"
    pipe = StreamTranscoder(protocol, target, messages_usage_policy="deferred", omit_reasoning=True, decoder=decoder)
    return target, pipe.feed(raw) + pipe.finish()


def understood(protocol, raw):
    """The text and calls a CLI takes from a stream, read as directly as the CLIs do."""
    bodies = [json.loads(event.data) for event in SSEParser().feed(raw) if event.data != "[DONE]"]
    if protocol == "messages":
        return _from_messages(bodies)
    return _from_responses(bodies) if protocol == "responses" else _from_chat(bodies)


def _from_messages(bodies):
    blocks, ended, stopped = {}, [], False
    for body in bodies:
        if body["type"] == "message_start":
            assert body["message"]["usage"]["input_tokens"] >= 0
        elif body["type"] == "content_block_start":
            blocks[body["index"]] = [body["content_block"], ""]
        elif body["type"] == "content_block_delta":
            blocks[body["index"]][1] += body["delta"].get("text") or body["delta"].get("partial_json") or ""
        elif body["type"] == "content_block_stop":
            ended.append(blocks[body["index"]])
        elif body["type"] == "message_delta":
            stopped = stopped or bool(body["delta"]["stop_reason"])
            assert body["usage"]["output_tokens"] >= 0
    assert bodies[0]["type"] == "message_start" and bodies[-1]["type"] == "message_stop" and stopped
    assert all(start["id"] for start, _ in ended if start["type"] == "tool_use")
    return [(start["name"], text or "{}") if start["type"] == "tool_use" else text for start, text in ended if text]


def _from_responses(bodies):
    items = [body["item"] for body in bodies if body["type"] == "response.output_item.done"]
    assert bodies[-1]["type"] == "response.completed" and bodies[-1]["response"]["id"]
    assert all(value["call_id"] for value in items if value["type"] == "function_call")
    return [
        (value["name"], value["arguments"]) if value["type"] == "function_call" else value["content"][0]["text"]
        for value in items
    ]


def _from_chat(bodies):
    text, calls, finished = "", {}, False
    for choice in (choice for body in bodies for choice in body["choices"]):
        text += choice["delta"].get("content") or ""
        for call in choice["delta"].get("tool_calls") or []:
            known = calls.setdefault(call["index"], {"id": "", "name": "", "arguments": ""})
            known["id"] = known["id"] or call.get("id", "")
            for name, value in call.get("function", {}).items():
                known[name] += value
        finished = finished or bool(choice.get("finish_reason"))
    assert finished and all(call["id"] for call in calls.values())
    return [*([text] if text else []), *((call["name"], call["arguments"]) for call in calls.values())]


def places(value, path=()):
    for key, part in value.items() if isinstance(value, dict) else enumerate(value):
        yield (*path, key)
        if isinstance(part, dict | list):
            yield from places(part, (*path, key))


def damaged(events):
    """Each copy of ``events`` with one mistake, and a name for the mistake."""
    for number, event in enumerate(events):
        yield f"without {number}", [*events[:number], *events[number + 1 :]], None
        yield f"twice {number}", [*events[: number + 1], *events[number:]], None
        for path in places(event):
            for change in ("missing", "null", "float", "text"):
                copied = copy.deepcopy(events)
                holder = copied[number]
                for key in path[:-1]:
                    holder = holder[key]
                value = holder[path[-1]]
                if change == "missing":
                    del holder[path[-1]]
                elif change == "null":
                    holder[path[-1]] = None
                elif type(value) is int:
                    holder[path[-1]] = float(value) if change == "float" else str(value)
                else:
                    continue
                yield f"{change} {number} {path}", copied, events


@pytest.mark.parametrize("protocol", STREAMS)
def test_a_provider_that_makes_no_mistake_is_passed_on_unchanged(protocol):
    raw = wire(protocol, STREAMS[protocol])
    if protocol != "chat":
        assert relayed(protocol, raw) == raw
    assert understood(protocol, relayed(protocol, raw)) == EXPECTED


@pytest.mark.parametrize("protocol", STREAMS)
def test_a_mistake_does_not_cost_the_answer(protocol):
    for name, events, originals in damaged(STREAMS[protocol]):
        raw = wire(protocol, events, originals)
        if protocol == "responses" and name == f"without {len(RESPONSES) - 1}":
            continue  # Cut off.
        target, other = converted(protocol, raw)
        if understood(target, other) == EXPECTED:
            assert sorted(map(str, understood(protocol, relayed(protocol, raw)))) == sorted(map(str, EXPECTED)), name


@pytest.mark.parametrize("protocol", ["messages", "responses"])
def test_blocks_without_any_numbers_keep_all_calls(protocol):
    events = copy.deepcopy(STREAMS[protocol])
    second = json.loads(json.dumps(events[4:7]).replace('"t1"', '"t2"').replace("c1", "c2").replace("i2", "i3"))
    events[7:7] = second
    if protocol == "responses":
        events[-1]["response"]["output"] = []
    for event in events:
        event.pop("index", None)
        event.pop("output_index", None)
    raw = wire(protocol, events)
    expected = [*EXPECTED, EXPECTED[1]]
    assert understood(protocol, relayed(protocol, raw)) == expected
    target, other = converted(protocol, raw)
    assert understood(target, other) == expected


def test_every_block_with_the_number_zero_keeps_all_blocks():
    events = json.loads(json.dumps(MESSAGES).replace('"index": 1', '"index": 0'))
    raw = wire("messages", events)
    assert understood("messages", relayed("messages", raw)) == EXPECTED
    assert understood("responses", converted("messages", raw)[1]) == EXPECTED


@pytest.mark.parametrize("repeated", [False, True])
def test_content_in_the_start_of_a_block_becomes_a_delta(repeated):
    """The CLI reads only the deltas."""
    events = copy.deepcopy(MESSAGES)
    events[1]["content_block"]["text"] = "Hello"
    events[4]["content_block"]["input"] = {"a": 1}
    if not repeated:
        del events[5], events[2]
    text, (name, arguments) = understood("messages", relayed("messages", wire("messages", events)))
    assert (text, name, json.loads(arguments)) == ("Hello", "Read", {"a": 1})


def test_a_start_and_different_deltas_are_joined():
    events = copy.deepcopy(MESSAGES)
    events[1]["content_block"]["text"] = "Hel"
    events[2]["delta"]["text"] = "lo"
    assert understood("messages", relayed("messages", wire("messages", events))) == EXPECTED


def test_a_usage_report_in_the_middle_does_not_end_the_blocks():
    events = copy.deepcopy(MESSAGES)
    events.insert(5, {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 2}})
    assert understood("messages", relayed("messages", wire("messages", events))) == EXPECTED


def test_a_block_after_the_stop_reason_is_kept():
    events = [*MESSAGES[:4], MESSAGES[7], *MESSAGES[4:7], MESSAGES[8]]
    assert understood("messages", relayed("messages", wire("messages", events))) == EXPECTED


def test_usage_after_the_stop_reason_is_reported_with_it():
    stop = {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"input_tokens": 9}}
    usage = {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 5}}
    raw = relayed("messages", wire("messages", [*MESSAGES[:7], stop, usage, MESSAGES[8]]))
    ends = [json.loads(event.data) for event in SSEParser().feed(raw) if event.event == "message_delta"]
    assert ends == [{**usage, "delta": stop["delta"], "usage": {"input_tokens": 9, "output_tokens": 5}}]


def test_thinking_keeps_its_signature():
    thinking = {"type": "thinking", "thinking": "", "signature": ""}
    events = [
        MESSAGES[0],
        block("start", 0, content_block=thinking),
        block("delta", 0, delta={"type": "thinking_delta", "thinking": "a"}),
        block("delta", 0, delta={"type": "signature_delta", "signature": "s"}),
        block("stop", 0),
        *MESSAGES[7:],
    ]
    raw = wire("messages", events)
    assert relayed("messages", raw) == raw


def test_a_response_with_deltas_only_still_has_its_text():
    events = [RESPONSES[2], {"type": "response.completed", "response": {"id": "r", "output": []}}]
    assert understood("responses", relayed("responses", wire("responses", events))) == ["Hello"]


def test_a_call_cut_off_by_the_output_limit_never_runs():
    events = copy.deepcopy(RESPONSES[:6])
    events[-1]["delta"] = '{"a":'
    end = {"type": "response.incomplete", "response": {**RESPONSE, "status": "incomplete"}}
    completer = AnswerCompleter("responses")
    sent = [ready for body in [*events, end] for ready in completer.feed(SSEEvent(body["type"], json.dumps(body)))]
    done = [json.loads(event.data)["item"]["type"] for event in sent if event.event == "response.output_item.done"]
    assert done == ["message"]


def test_chat_text_after_the_finish_reason_is_kept():
    events = [chunk({}, "stop"), chunk({"content": "Hello"}, "stop")]
    assert understood("chat", relayed("chat", wire("chat", events))) == ["Hello"]


def test_a_byte_that_is_not_text_does_not_cost_the_answer():
    raw = wire("messages", MESSAGES).replace(b"Hello", b"He\xffo")
    assert understood("messages", relayed("messages", raw))[0] == "He\N{REPLACEMENT CHARACTER}o"


def test_a_connection_closed_after_the_stop_reason_is_a_whole_answer():
    for protocol, events in (("messages", MESSAGES[:-1]), ("chat", CHAT)):
        raw = wire(protocol, events).removesuffix(b"data: [DONE]\n\n")
        assert understood(protocol, relayed(protocol, raw)) == EXPECTED
    assert AnswerCompleter("messages").finish() == AnswerCompleter("chat").finish() == []


FINAL = RESPONSES[-1]
SECOND = {**CALL, "id": "i3", "call_id": "c2", "arguments": '{"a":2}'}
CALLED = ("Read", INPUT)


def with_output(*items):
    return {**FINAL, "response": {**FINAL["response"], "output": list(items)}}


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([*RESPONSES[:4], FINAL], ["Hello", CALLED]),
        ([RESPONSES[2], FINAL], ["Hello", CALLED]),
        ([*RESPONSES[:7], with_output(TEXT, CALL, SECOND)], ["Hello", CALLED, ("Read", '{"a":2}')]),
        ([*RESPONSES[4:7], with_output(CALL, TEXT)], ["Hello", CALLED]),
        ([*RESPONSES[4:7], with_output(TEXT, CALL)], ["Hello", CALLED]),
        # The list names the call anew; it must not run twice.
        ([*RESPONSES[:7], with_output(TEXT, {**CALL, "call_id": "new", "id": "new", "arguments": '{ "a": 1 }'})], None),
        ([*RESPONSES[:7], with_output(CALL, TEXT)], None),
        # Cut off.
        ([*RESPONSES[:4], with_output(TEXT, {**CALL, "arguments": '{"a":'})], ["Hello"]),
    ],
)
def test_what_only_the_final_list_has_is_delivered_once(events, expected):
    raw = wire("responses", copy.deepcopy(events))
    expected = sorted(EXPECTED if expected is None else expected, key=str)
    assert sorted(understood("responses", relayed("responses", raw)), key=str) == expected
    assert sorted(understood(*converted("responses", raw)), key=str) == expected


def test_a_freeform_call_only_in_the_final_list_reaches_codex():
    patch = {"type": "custom_tool_call", "id": "x", "call_id": "cx", "name": "apply_patch", "input": "*** Begin Patch"}
    raw = relayed("responses", wire("responses", [*RESPONSES[:4], with_output(TEXT, patch)]))
    assert raw.count(b'"type": "response.output_item.done"') == 2
    assert b'"output_index": 1, "item": {"type": "custom_tool_call"' in raw


def test_a_last_chunk_with_the_whole_message_does_not_repeat_it():
    last = chunk({}, "stop")
    last["choices"][0]["message"] = {"role": "assistant", "content": "Hello"}
    for events in ([chunk({"content": "Hello"}), last], [last]):
        raw = wire("chat", events)
        assert understood("chat", relayed("chat", raw)) == ["Hello"]
        assert understood(*converted("chat", raw)) == ["Hello"]


def test_a_call_without_input_gets_an_empty_object():
    named = CHAT[:2]
    for end, arguments in ((CHAT[3], "{}"), (chunk({}, "length"), "")):
        assert understood("chat", relayed("chat", wire("chat", [*named, end]))) == ["Hello", ("Read", arguments)]
    assert understood("chat", relayed("chat", wire("chat", named))) == ["Hello", ("Read", "{}")]
    events = [*RESPONSES[:5], with_output()]
    assert understood("responses", relayed("responses", wire("responses", events))) == ["Hello", ("Read", "{}")]


def test_an_answer_cut_off_inside_a_call_keeps_its_text():
    events = copy.deepcopy(RESPONSES[:6])
    events[-1]["delta"] = '{"a":'
    details = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
    end = {"type": "response.incomplete", "response": {**RESPONSE, **details}}
    raw = relayed("responses", wire("responses", [*events, end]))
    assert raw.count(b"event: response.output_item.done") == 1
    assert b"event: response.incomplete" in raw


def said(events):
    """What the events still say about the text and the call of ``RESPONSES``."""
    kinds = {(event["type"], event.get("output_index")) for event in events}
    whole = [event["item"] for event in events if event["type"] == "response.output_item.done"] + events[-1][
        "response"
    ]["output"]
    text = ("response.output_text.delta", 0) in kinds or TEXT in whole
    streamed = {("response.output_item.added", 1), ("response.function_call_arguments.delta", 1)} <= kinds
    return [*(["Hello"] if text else []), *([CALLED] if streamed or CALL in whole else [])]


@pytest.mark.parametrize("output", [[TEXT, CALL], [CALL], [TEXT], []], ids=["both", "call", "text", "none"])
def test_whatever_events_are_missing_the_rest_arrives_once(output):
    for size in range(len(RESPONSES)):
        for kept in itertools.combinations(RESPONSES[:-1], size):
            events = [*kept, with_output(*output)]
            raw = wire("responses", events)
            for got in (codex_items(raw), understood(*converted("responses", raw)) if said(events) else []):
                got = [entry for entry in got if entry != ("Read", "{}")]
                assert sorted(got, key=str) == sorted(said(events), key=str), events


def codex_items(raw):
    items = [
        body["item"]
        for body in map(json.loads, (e.data for e in SSEParser().feed(relayed("responses", raw))))
        if body["type"] == "response.output_item.done"
    ]
    texts = [part["text"] for entry in items if entry["type"] == "message" for part in entry["content"]]
    return texts + [(entry["name"], entry["arguments"]) for entry in items if entry["type"] == "function_call"]
