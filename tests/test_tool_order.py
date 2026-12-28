"""Models that go by position must see tool results in the order of the calls."""

import copy
import json

import pytest

from protoverta.adaptation import RequestAdapter
from protoverta.cli_requests import clean_codex_request, prepare_claude_request
from protoverta.core import Protocol, convert_request
from protoverta.tool_order import order_tool_results


def chat(calls, *results):
    return {
        "messages": [
            {"role": "assistant", "tool_calls": [{"id": c, "type": "function", "function": {}} for c in calls]},
            *({"role": "tool", "tool_call_id": c, "content": c} for c in results),
            {"role": "user", "content": "go on"},
        ]
    }


def messages(calls, *results, split=False):
    blocks = [{"type": "tool_result", "tool_use_id": c, "content": c} for c in results]
    text = {"type": "text", "text": "reminder"}
    users = [[block] for block in blocks] if split else [[blocks[0], text, *blocks[1:]]]
    return {
        "messages": [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": c, "name": "Read", "input": {}} for c in calls],
            },
            *({"role": "user", "content": content} for content in users),
        ]
    }


def responses(calls, *results):
    return {
        "input": [
            *({"type": "function_call", "call_id": c, "name": "Read", "arguments": "{}"} for c in calls),
            *({"type": "function_call_output", "call_id": c, "output": c} for c in results),
        ]
    }


MAKERS = [("chat", chat), ("messages", messages), ("responses", responses)]


def order(body):
    found = []
    for item in body.get("messages") or body["input"]:
        found += [item["tool_call_id"]] if item.get("role") == "tool" else []
        found += [item["call_id"]] if item.get("type") == "function_call_output" else []
        for block in item["content"] if isinstance(item.get("content"), list) else []:
            found += [block["tool_use_id"]] if block["type"] == "tool_result" else []
    return found


@pytest.mark.parametrize("protocol,make", MAKERS)
def test_results_follow_the_order_of_the_calls(protocol, make):
    body = make("abc", "b", "c", "a")
    assert order_tool_results(body, protocol)
    assert body == make("abc", "a", "b", "c")
    assert not order_tool_results(body, protocol)


@pytest.mark.parametrize("protocol,make", MAKERS)
def test_each_answer_is_sorted_on_its_own_even_with_repeated_ids(protocol, make):
    key = "input" if protocol == "responses" else "messages"
    first, second = make("ab", "b", "a"), make("ba", "a", "b")
    body = {key: first[key] + second[key]}
    order_tool_results(body, protocol)
    assert order(body) == ["a", "b", "b", "a"]


def test_results_in_separate_messages_and_text_between_them():
    body = messages("abc", "c", "a", "b", split=True)
    order_tool_results(body, "messages")
    assert body == messages("abc", "a", "b", "c", split=True)
    body = messages("ab", "b", "a")
    order_tool_results(body, "messages")
    assert [block["type"] for block in body["messages"][1]["content"]] == ["tool_result", "text", "tool_result"]


@pytest.mark.parametrize("protocol,make", MAKERS)
def test_unknown_or_malformed_ids_are_left_alone(protocol, make):
    for results in (("b", "x", "a"), ("b", None, "a"), ("b", ["l"], "a")):
        body = make("ab", *results)
        before = copy.deepcopy(body)
        assert not order_tool_results(body, protocol) and body == before
    for body in ({}, {"messages": None, "input": 3}, {"messages": ["x", {}], "input": [None, {}]}):
        assert not order_tool_results(body, protocol)


@pytest.mark.parametrize("protocol,make", MAKERS)
def test_the_adapter_sorts_every_request_and_keeps_other_bytes(protocol, make):
    """Direct mode and same-protocol gateways use only the adapter."""
    adapter = RequestAdapter(Protocol(protocol), None)
    raw = json.dumps({"model": "m", **make("ab", "b", "a")}).encode()
    assert order(json.loads(adapter.start(raw).data)) == ["a", "b"]
    raw = json.dumps({"model": "m", **make("ab", "a", "b")}, indent=1).encode()
    assert adapter.start(raw).data == raw
    assert adapter.start(b'"tool_use_id" "tool_call_id" _output" not json' * 2).data.startswith(b'"tool_use_id"')


def test_a_refused_request_stays_sorted():
    adapted = RequestAdapter(Protocol.MESSAGES, None).start(
        json.dumps({"model": "m", "temperature": 1, "seed": 1, **messages("ab", "b", "a")}).encode()
    )
    assert adapted.refused(400, {"error": {"message": "seed is not supported"}})
    assert order(json.loads(adapted.data)) == ["a", "b"]


@pytest.mark.parametrize("target", [Protocol.CHAT, Protocol.RESPONSES])
def test_claude_code_through_a_translated_route(target):
    body = {"model": "m", "max_tokens": 9, **messages("abc", "b", "c", "a")}
    body["tools"] = [{"name": "Read", "input_schema": {"type": "object"}}]
    sent = convert_request(prepare_claude_request(body, target), "messages", target, arrange_history=True)
    assert order(sent) == ["a", "b", "c"]


def test_codex_through_a_translated_route():
    body = {"model": "m", **responses("ab", "b", "a")}
    assert order(clean_codex_request(body, Protocol.CHAT)) == ["a", "b"]
