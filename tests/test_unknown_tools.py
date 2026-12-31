"""A call of a tool that does not exist, on routes that keep the client's API."""

import json

import pytest

from protoverta.adaptation import RequestAdapter
from protoverta.unknown_tools import with_tool_names


def conversation(protocol, called, answer, *, tools=("exec_command", "view_image")):
    if protocol == "responses":
        return {
            "model": "m",
            "tools": [{"type": "function", "name": name, "parameters": {}} for name in tools],
            "input": [
                {"type": "function_call", "call_id": "c1", "name": called, "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": answer},
            ],
        }
    if protocol == "chat":
        call = {"id": "c1", "type": "function", "function": {"name": called, "arguments": "{}"}}
        return {
            "model": "m",
            "tools": [{"type": "function", "function": {"name": name, "parameters": {}}} for name in tools],
            "messages": [
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": answer},
            ],
        }
    return {
        "model": "m",
        "tools": [{"name": name, "input_schema": {"type": "object"}} for name in tools],
        "messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": called, "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": answer}]},
        ],
    }


def sent(protocol, body):
    return RequestAdapter(protocol).start(json.dumps(body).encode()).data.decode()


@pytest.mark.parametrize("protocol", ["chat", "messages", "responses"])
def test_the_model_learns_the_real_names(protocol):
    data = sent(protocol, conversation(protocol, "exec", "unsupported call: exec"))
    assert "unsupported call: exec\\n[There is no tool named exec. Tools: exec_command, view_image]" in data


@pytest.mark.parametrize("protocol", ["chat", "messages", "responses"])
@pytest.mark.parametrize(
    ("called", "answer"),
    [
        ("exec_command", "unsupported call: exec_command"),
        ("exec", "file contents"),
        ("exec", "exec " * 100),
        ("exec", [{"type": "text", "text": "unsupported call: exec"}]),
    ],
)
def test_other_results_are_sent_unchanged(protocol, called, answer):
    body = conversation(protocol, called, answer)
    assert json.loads(sent(protocol, body)) == body


def test_nothing_is_added_twice():
    once = with_tool_names("unsupported call: exec", "exec", ["exec_command"])
    assert with_tool_names(once, "exec", ["exec_command"]) == once


def test_grouped_and_later_loaded_tools_count():
    body = conversation("responses", "ask", "unsupported call: ask")
    body["tools"].append({"type": "namespace", "name": "user", "tools": [{"type": "function", "name": "ask"}]})
    assert json.loads(sent("responses", body)) == body
    body = conversation("responses", "find", "unsupported call: find")
    body["input"].insert(0, {"type": "tool_search_output", "tools": [{"type": "function", "name": "find"}]})
    assert json.loads(sent("responses", body)) == body


@pytest.mark.parametrize("protocol", ["chat", "messages", "responses"])
@pytest.mark.parametrize("odd", [None, 5, [], {}, ["x"], ""])
def test_odd_histories_are_left_alone(protocol, odd):
    for path in ("tools", "messages", "input"):
        body = conversation(protocol, "exec", "unsupported call: exec")
        body[path] = odd
        sent(protocol, body)
    body = json.dumps(conversation(protocol, "exec", "unsupported call: exec"))
    for part in ('"c1"', '"exec"', '"exec_command"'):
        sent(protocol, json.loads(body.replace(part, json.dumps(odd))))
