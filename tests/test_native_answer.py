"""Fields the coding CLIs require in an answer that stays in their own API."""

import json

import pytest

from protoverta.native_answer import AnswerCompleter
from protoverta.sse import SSEEvent, SSEParser, encode_sse
from protoverta.stream_pipe import StreamValidator
from protoverta.streaming import StreamError

ITEM = {
    "type": "message",
    "id": "i",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": "Xin chào", "annotations": []}],
}
USAGE = {
    "input_tokens": 9,
    "output_tokens": 4,
    "total_tokens": 13,
    "input_tokens_details": {"cached_tokens": 2},
    "output_tokens_details": {"reasoning_tokens": 1},
}


MESSAGE = {
    "id": "m",
    "type": "message",
    "role": "assistant",
    "model": "small",
    "content": [],
    "usage": {"input_tokens": 9, "output_tokens": 0},
}


def responses(final=None, *, created=True, done=True):
    base = {"id": "r1", "object": "response", "status": "completed", "output": [ITEM], "usage": USAGE}
    events = [
        {"type": "response.created", "response": {**base, "status": "in_progress", "output": []}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**ITEM, "content": []}},
        {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "Xin chào"},
        {"type": "response.output_item.done", "output_index": 0, "item": ITEM},
        {"type": "response.completed", "response": base if final is None else final(json.loads(json.dumps(base)))},
    ]
    if not done:
        del events[3]
    return events if created else events[1:]


def messages():
    return [
        {"type": "message_start", "message": MESSAGE},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]


def wire(events, *, named=True):
    return b"".join(encode_sse(event["type"] if named else "message", json.dumps(event)) for event in events)


def relayed(protocol, raw, *, tolerant=True):
    pipe = StreamValidator(protocol, tolerant=tolerant)
    parser = SSEParser()
    return [(event.event, json.loads(event.data)) for event in parser.feed(pipe.feed(raw) + pipe.finish())]


@pytest.mark.parametrize(("protocol", "events"), [("responses", responses()), ("messages", messages())])
def test_a_complete_answer_is_not_touched(protocol, events):
    raw = wire(events)
    pipe = StreamValidator(protocol, tolerant=True)
    assert pipe.feed(raw) + pipe.finish() == raw


def without(*path):
    def change(response):
        holder = response
        for name in path[:-1]:
            holder = holder[name]
        del holder[path[-1]]
        return response

    return change


def replaced(name, value):
    return lambda response: {**response, "usage": {**USAGE, name: value}}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (without("id"), {"id": "r1"}),
        (without("status"), {"status": "completed"}),
        (without("usage", "total_tokens"), {"usage": USAGE}),
        (replaced("input_tokens", 9.0), {"usage": USAGE}),
        (replaced("input_tokens_details", {"cached_tokens": 2.0}), {"usage": USAGE}),
        (replaced("input_tokens_details", {}), {"usage": {**USAGE, "input_tokens_details": {"cached_tokens": 0}}}),
        (
            replaced("output_tokens_details", {"reasoning_tokens": None}),
            {"usage": {**USAGE, "output_tokens_details": {"reasoning_tokens": 0}}},
        ),
        (
            replaced("input_tokens_details", None),
            {"usage": {k: USAGE[k] for k in USAGE if k != "input_tokens_details"}},
        ),
        (replaced("output_tokens", None), {"usage": None}),
        (replaced("output_tokens", float("inf")), {"usage": None}),
        (replaced("output_tokens", float("nan")), {"usage": None}),
        (replaced("total_tokens", 10**400), {"usage": USAGE}),
        (lambda response: {**response, "usage": "unknown"}, {"usage": None}),
    ],
)
def test_the_final_response_gets_what_codex_requires(change, expected):
    name, body = relayed("responses", wire(responses(change)))[-1]
    assert name == "response.completed"
    assert {key: body["response"][key] for key in expected} == expected
    assert body["response"]["output"] == [ITEM]
    assert ".0" not in json.dumps(body)


def test_a_response_without_any_id_gets_one():
    events = responses(without("id"), created=False)
    assert relayed("responses", wire(events))[-1][1]["response"]["id"].startswith("resp_")


def test_items_only_in_the_final_response_get_their_own_event():
    names = [name for name, _ in relayed("responses", wire(responses(done=False)))]
    assert names[-2:] == ["response.output_item.done", "response.completed"]


def test_a_finished_call_is_never_sent_twice():
    """Some servers number their items differently in the events and in the final response."""
    call = {"type": "function_call", "call_id": "c", "name": "shell", "arguments": "{}"}
    completer = AnswerCompleter("responses")
    done = {"type": "response.output_item.done", "output_index": 5, "item": call}
    final = {"type": "response.completed", "response": {"id": "r", "status": "completed", "output": [call]}}
    sent = [e for body in (done, final) for e in completer.feed(SSEEvent(body["type"], json.dumps(body)))]
    assert [event.event for event in sent] == ["response.output_item.done", "response.completed"]


@pytest.mark.parametrize("number", [0, None, -1])
def test_sequence_numbers_do_not_matter_to_a_cli(number):
    raw = wire([{**event, "sequence_number": number} for event in responses()])
    assert relayed("responses", raw)[-1][0] == "response.completed"
    with pytest.raises(StreamError):
        relayed("responses", raw, tolerant=False)


@pytest.mark.parametrize(("protocol", "events"), [("responses", responses()), ("messages", messages())])
def test_events_get_a_name_and_a_type(protocol, events):
    kinds = [event["type"] for event in events]
    assert [name for name, _ in relayed(protocol, wire(events, named=False))] == kinds
    typeless = b"".join(
        encode_sse(event["type"], json.dumps({key: event[key] for key in event if key != "type"})) for event in events
    )
    assert [body["type"] for _, body in relayed(protocol, typeless)] == kinds


def test_a_content_block_without_its_end_gets_one():
    events = [event for event in messages() if event["type"] != "content_block_stop"]
    assert [body for _, body in relayed("messages", wire(events))] == messages()


BLOCK = {"type": "tool_use", "id": "t", "name": "Read", "input": {}}
CONTENT = {"type": "input_json_delta", "partial_json": "{}"}
ENDS = [("message_delta", None), ("message_stop", None)]
STOPPED = {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}}


def sent_by(events):
    completer = AnswerCompleter("messages")
    start = {"type": "message_start", "message": MESSAGE}
    sent = [ready for event in [start, *events] for ready in completer.feed(SSEEvent(event["type"], json.dumps(event)))]
    assert sent.pop(0).event == "message_start"
    return [(event.event.removeprefix("content_block_"), json.loads(event.data).get("index")) for event in sent]


def test_overlapping_content_blocks_are_ended_once():
    start = [{"type": "content_block_start", "index": index, "content_block": BLOCK} for index in (0, 1)]
    late = {"type": "content_block_delta", "index": 0, "delta": CONTENT}
    stop = [{"type": "content_block_stop", "index": index} for index in (0, 1)]
    end = [STOPPED, {"type": "message_stop"}]
    order = [("start", 0), ("start", 1), ("delta", 0), ("stop", 0), ("stop", 1), *ENDS]
    assert sent_by([*start, late, *stop, *end]) == order
    assert sent_by([*start, late, *end]) == order


def test_a_block_that_starts_again_ends_the_one_before():
    start = {"type": "content_block_start", "index": 0, "content_block": BLOCK}
    other = {**start, "content_block": {**BLOCK, "id": "u"}}
    assert sent_by([start, other, {"type": "message_stop"}]) == [
        ("start", 0),
        ("stop", 0),
        ("start", 1),
        ("stop", 1),
        *ENDS,
    ]
    assert sent_by([start, start, {"type": "message_stop"}]) == [("start", 0), ("stop", 0), *ENDS]


def test_the_blank_line_after_the_last_event_may_be_missing():
    raw = wire(messages())
    assert relayed("messages", raw[:-1])[-1][0] == "message_stop"
    assert relayed("messages", raw + wire([{"type": "ping"}]))[-1][0] == "message_stop"


def test_an_answer_that_was_cut_off_is_still_a_failure():
    for events in (messages()[:-2], responses()[:-1]):
        with pytest.raises(StreamError):
            relayed("messages" if events[0]["type"] == "message_start" else "responses", wire(events))


@pytest.mark.parametrize(
    "data", ["[DONE]", "not json", "[1]", '{"type": 5}', '{"type": ""}', '{"type": "a\\nb"}', "{}"]
)
def test_unreadable_events_are_passed_on(data):
    event = SSEEvent("message", data)
    for protocol in ("messages", "responses"):
        assert AnswerCompleter(protocol).feed(event) == [event]


def places(value, path=()):
    if path:
        yield path
    parts = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, part in parts:
        yield from places(part, (*path, key))


ODD_VALUES = [None, True, -1, 1.5, "", "\ud800", [], {}, [None], float("inf"), float("nan"), 10**400]


@pytest.mark.parametrize("events", [responses(), responses(done=False), messages()])
@pytest.mark.parametrize("odd", ODD_VALUES, ids=repr)
def test_no_value_in_any_field_breaks_the_completion(events, odd):
    protocol = "messages" if events[0]["type"] == "message_start" else "responses"
    for path in places(events):
        damaged = json.loads(json.dumps(events))
        holder = damaged
        for key in path[:-1]:
            holder = holder[key]
        holder[path[-1]] = odd
        completer = AnswerCompleter(protocol)
        for original, body in zip(events, damaged, strict=True):
            for event in completer.feed(SSEEvent(original["type"], json.dumps(body))):
                encode_sse(event.event, event.data)


def last(protocol, *bodies):
    """The last event a client gets for ``bodies``, sent without event names."""
    completer = AnswerCompleter(protocol)
    return [ready for body in bodies for ready in completer.feed(SSEEvent("message", json.dumps(body)))][-1]


@pytest.mark.parametrize("missing", ["input_tokens", "output_tokens"])
def test_usage_without_a_basic_count_is_left_out(missing):
    def final(response):
        del response["usage"][missing]
        return response

    assert json.loads(last("responses", *responses(final)).data)["response"]["usage"] is None


@pytest.mark.parametrize("count", [0, 5, 5.0, 2**63 - 1])
def test_every_possible_count_is_kept(count):
    def final(response):
        response["usage"] = {"input_tokens": count, "output_tokens": 0}
        return response

    usage = json.loads(last("responses", *responses(final)).data)["response"]["usage"]
    assert usage == {"input_tokens": int(count), "output_tokens": 0, "total_tokens": int(count)}


@pytest.mark.parametrize("written", ["", None, 7])
def test_an_unusable_response_id_is_replaced(written):
    known = last("responses", *responses(lambda response: {**response, "id": written}))
    assert json.loads(known.data)["response"]["id"] == "r1"
    unknown = last("responses", *responses(lambda response: {**response, "id": written}, created=False))
    assert json.loads(unknown.data)["response"]["id"].startswith("resp_")


def test_the_first_response_id_counts():
    later = {"type": "response.in_progress", "response": {"id": "r2"}}
    events = responses(lambda response: {**response, "id": ""})
    assert json.loads(last("responses", events[0], later, *events[1:]).data)["response"]["id"] == "r1"


def test_items_are_announced_only_by_the_final_response():
    early = {"type": "response.in_progress", "response": {"id": "r1", "output": [ITEM]}}
    assert len(AnswerCompleter("responses").feed(SSEEvent("response.in_progress", json.dumps(early)))) == 1


def test_an_unnamed_event_gets_the_name_of_its_type():
    body = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "a"}}
    assert last("messages", body) == SSEEvent("content_block_delta", json.dumps(body))


@pytest.mark.parametrize("response", [None, {"status": "completed"}])
def test_a_failure_event_that_does_not_report_a_failure_is_refused(response):
    events = [responses()[0], {"type": "response.failed", "response": response}]
    with pytest.raises(StreamError):
        relayed("responses", wire(events))
