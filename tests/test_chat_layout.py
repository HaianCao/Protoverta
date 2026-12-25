"""Histories a CLI really stores, in the order each API accepts."""

import json

import pytest

from protoverta.core import Protocol
from protoverta.gateway_config import GatewayConfig
from protoverta.gateway_request import prepare_request

USER = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "question"}]}
REMARK = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "remark"}]}
TEXT = {"type": "text", "text": "remark"}


def call(name):
    return {"type": "function_call", "call_id": name, "name": "shell", "arguments": "{}"}


def output(name):
    return {"type": "function_call_output", "call_id": name, "output": f"result {name}"}


def use(name):
    return {"type": "tool_use", "id": name, "name": "Read", "input": {}}


def result(name):
    return {"type": "tool_result", "tool_use_id": name, "content": f"result {name}"}


def user(*blocks):
    return {"role": "user", "content": list(blocks)}


def assistant(*blocks):
    return {"role": "assistant", "content": list(blocks)}


CODEX = {
    "one of three calls was interrupted": [USER, call("a"), call("b"), call("c"), output("a"), output("c")],
    "remark between results": [USER, call("a"), call("b"), output("a"), REMARK, output("b")],
    "remark between calls": [USER, call("a"), REMARK, call("b"), output("a"), output("b")],
    "user speaks before the result": [USER, call("a"), USER, output("a")],
    "no user at the start": [call("a"), output("a")],
    "blank remark": [USER, {**REMARK, "content": [{"type": "output_text", "text": " "}]}, call("a"), output("a")],
}
CLAUDE = {
    "parallel calls stored one by one": [
        user(TEXT),
        assistant(use("a")),
        assistant(use("b")),
        user(result("b"), result("a")),
    ],
    "remark before the result": [user(TEXT), assistant(use("a")), assistant(TEXT), user(result("a"))],
    "one call was interrupted": [user(TEXT), assistant(use("a"), use("b")), assistant(TEXT), user(result("b"))],
    "system note before the result": [
        user(TEXT),
        assistant(use("a")),
        {"role": "system", "content": "note"},
        user(result("a")),
    ],
    "empty messages": [user(TEXT), assistant(), user({"type": "text", "text": ""}), user(TEXT)],
}


def convert(profile, source, target, field, history):
    config = GatewayConfig(
        Protocol(target),
        "https://provider.test/v1",
        "key",
        "local",
        client_profile=profile,
        default_max_output_tokens=4096,
        messages_usage_policy="deferred" if profile == "claude" else "strict",
    )
    body = {"model": "m", "max_tokens": 100, field: history}
    return prepare_request(config, body, Protocol(source)).outbound


def check_chat(messages):
    waiting = []
    for message in messages:
        if message["role"] == "tool":
            waiting.remove(message["tool_call_id"])
            continue
        assert not waiting
        waiting = [item["id"] for item in message.get("tool_calls") or []]
        assert waiting or message["content"]
    assert not waiting
    assert messages[-1]["role"] != "assistant"


def check_messages(messages):
    waiting = set()
    assert messages[0]["role"] == messages[-1]["role"] == "user"
    for message in messages:
        blocks = message["content"]
        assert blocks
        assert all(block["text"].strip() for block in blocks if block["type"] == "text")
        assert {block["tool_use_id"] for block in blocks if block["type"] == "tool_result"} == waiting
        waiting = {block["id"] for block in blocks if block["type"] == "tool_use"}
    assert not waiting


@pytest.mark.parametrize("case", CODEX)
def test_codex_histories_fit_every_provider(case):
    check_chat(convert("codex", "responses", "chat", "input", CODEX[case])["messages"])
    check_messages(convert("codex", "responses", "messages", "input", CODEX[case])["messages"])


@pytest.mark.parametrize("case", CLAUDE)
def test_claude_histories_fit_chat_providers(case):
    check_chat(convert("claude", "messages", "chat", "messages", CLAUDE[case])["messages"])


def test_results_keep_their_content_when_they_move():
    messages = convert("codex", "responses", "chat", "input", CODEX["one of three calls was interrupted"])["messages"]
    results = {message["tool_call_id"]: message["content"] for message in messages if message["role"] == "tool"}
    assert (results["a"], results["c"]) == ("result a", "result c")
    assert "No result" in results["b"]


@pytest.mark.parametrize("odd", [[], {}, None, 1])
def test_odd_names_and_types_are_refused_or_ignored(odd):
    config = GatewayConfig(Protocol.CHAT, "https://provider.test/v1", "key", "local", client_profile="codex")
    body = {
        "model": "m",
        "tools": [{"type": odd, "name": "x"}, {"type": "function", "name": odd}],
        "input": [{"type": odd}, USER],
    }
    with pytest.raises(ValueError, match="."):
        prepare_request(config, body, Protocol.RESPONSES)


@pytest.mark.parametrize(
    ("name", "answer", "helped"),
    [
        ("exec", "unsupported call: exec", True),
        ("exec_command", "unsupported call: exec_command", False),
        ("removed_tool", "42", False),
        ("exec", "exec " + "x" * 400, False),
    ],
)
@pytest.mark.parametrize("target", ["chat", "messages"])
def test_a_call_to_a_missing_tool_is_answered_with_the_real_names(name, answer, helped, target):
    config = GatewayConfig(Protocol(target), "https://provider.test/v1", "key", "local", client_profile="codex")
    body = {
        "model": "m",
        "max_output_tokens": 100,
        "tools": [
            {"type": "function", "name": known, "parameters": {"type": "object"}}
            for known in ("view_image", "exec_command")
        ],
        "input": [
            USER,
            {"type": "function_call", "call_id": "a", "name": name, "arguments": "{}"},
            {"type": "function_call_output", "call_id": "a", "output": answer},
        ],
    }
    sent = json.dumps(prepare_request(config, body, Protocol.RESPONSES).outbound)
    assert answer in sent
    assert ("[There is no tool named exec. Tools: exec_command, view_image]" in sent) is helped
