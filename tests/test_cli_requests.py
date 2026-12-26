"""One odd item in a CLI's history must not block every later request."""

import base64
import json

import pytest

from protoverta.cli_requests import clean_codex_request as clean_codex
from protoverta.cli_requests import conversation_call_ids, prepare_claude_request, scrub_unicode
from protoverta.core import ConversionError, Protocol, convert_request
from protoverta.errors import UnsupportedFeatureError
from protoverta.namespaces import NamespaceMap
from protoverta.profiles import prepare_codex_request

SHELL = {"type": "function", "name": "shell", "description": "d", "parameters": {"type": "object", "properties": {}}}
READ = {"name": "Read", "description": "d", "input_schema": {"type": "object", "properties": {}}}
TARGETS = [Protocol.CHAT, Protocol.MESSAGES]


def codex(items, target=Protocol.CHAT, **extra):
    body = {"model": "m", "input": items, "tools": [SHELL], "stream": True, **extra}
    body = NamespaceMap().prepare(clean_codex(body, target))
    body = prepare_codex_request(body, target, default_max_output_tokens=64)
    return convert_request(body, "responses", target, arrange_history=True)


def claude(messages, target=Protocol.CHAT, **extra):
    body = {"model": "m", "max_tokens": 64, "messages": messages, "tools": [READ], "stream": True, **extra}
    return convert_request(prepare_claude_request(body, target), "messages", target, arrange_history=True)


def user(text="hi"):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def call(call_id="c1", name="shell", arguments="{}", **extra):
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments, **extra}


def output(call_id="c1", value="ok", **extra):
    return {"type": "function_call_output", "call_id": call_id, "output": value, **extra}


def use(call_id="t1", name="Read", **extra):
    return {"type": "tool_use", "id": call_id, "name": name, "input": {}, **extra}


def result(call_id="t1", content="ok", **extra):
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **extra}


def pairs(body):
    """Call and result IDs in a Chat or Messages request."""
    calls, results = [], []
    for message in body["messages"]:
        calls += [item["id"] for item in message.get("tool_calls") or []]
        if message["role"] == "tool":
            results.append(message["tool_call_id"])
        for block in message["content"] if isinstance(message["content"], list) else []:
            calls += [block["id"]] if block["type"] == "tool_use" else []
            results += [block["tool_use_id"]] if block["type"] == "tool_result" else []
    return calls, results


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("arguments", ["", '{"c": "cut', "[1]", '"text"'])
def test_codex_history_with_broken_arguments_stays_usable(target, arguments):
    body = codex([user(), call(arguments=arguments), output(value="failed to parse")], target)
    assert pairs(body) == (["c1"], ["c1"])
    if target == Protocol.CHAT:
        sent = json.loads(body["messages"][1]["tool_calls"][0]["function"]["arguments"])
        assert sent == ({"invalid_arguments": arguments} if arguments else {})


@pytest.mark.parametrize("target", TARGETS)
def test_codex_repeated_call_ids_become_unique_and_keep_their_results(target):
    items = [user()]
    for value in ("one", "two"):
        items += [call("call_0"), output("call_0", value)]
    items += [call("call_0"), call("call_0"), output("call_0", "three"), output("call_0", "four")]
    body = codex(items, target)
    calls, results = pairs(body)
    assert calls == results and len(set(calls)) == 4
    assert calls[0] == "call_0"
    assert codex(items, target) == body  # Stable, so provider prompt caches keep working.


def test_ids_other_providers_write_are_replaced_only_where_the_format_is_checked():
    items = [user(), call("functions.shell:0"), output("functions.shell:0")]
    assert pairs(codex(items))[0] == ["functions.shell:0"]
    calls, results = pairs(codex(items, Protocol.MESSAGES))
    assert calls == results and calls[0].startswith("call_")


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "item",
    [
        {"type": "web_search_call", "id": "w", "status": "completed", "action": {"type": "search", "query": "q"}},
        {"type": "image_generation_call", "id": "i", "status": "completed", "result": "aGk="},
        {"type": "ghost_snapshot", "ghost_commit": {"id": "x"}},
        {"type": "other"},
        {"type": "agent_message", "author": "/root/a", "content": [{"type": "input_text", "text": "done"}]},
        {"type": "message", "role": "assistant", "phase": "commentary", "status": "completed", "content": []},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "a", "annotations": [{"type": "url_citation"}]}],
        },
        {"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "no"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_audio", "audio_url": "x"}]},
        output("gone"),
    ],
)
def test_codex_items_from_another_provider_do_not_block_the_conversation(target, item):
    body = codex([user("first"), item, user("last")], target)
    assert "last" in json.dumps(body["messages"][-1])


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    "made,answer",
    [
        ({"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin"}, "custom_tool_call_output"),
        ({"type": "local_shell_call", "action": {"type": "exec", "command": ["ls"]}}, "function_call_output"),
        ({"type": "tool_search_call", "arguments": {"query": "q"}}, "tool_search_output"),
        (call(name="functions.shell"), "function_call_output"),
        (call(namespace="mcp__gone__"), "function_call_output"),
    ],
)
def test_codex_calls_of_other_kinds_become_function_calls(target, made, answer):
    back = {"type": answer, "call_id": "c1", "output": "ok", "tools": []}
    assert pairs(codex([user(), {**made, "call_id": "c1"}, back], target)) == (["c1"], ["c1"])


def test_codex_parallel_results_share_one_messages_turn():
    items = [user(), call("a"), call("b"), output("b"), output("a"), user("next")]
    roles = [message["role"] for message in codex(items, Protocol.MESSAGES)["messages"]]
    assert roles == ["user", "assistant", "user"]


@pytest.mark.parametrize("target", TARGETS)
def test_codex_call_without_a_result_gets_a_note(target):
    assert pairs(codex([user(), call(), user("next")], target)) == (["c1"], ["c1"])


@pytest.mark.parametrize("target", TARGETS)
def test_an_interrupted_call_does_not_take_a_later_result(target):
    items = [user(), call("call_0"), user("stop, try again"), call("call_0"), output("call_0", "42")]
    text = json.dumps(codex(items, target))
    assert text.index("No result was recorded") < text.index("try again") < text.index('"42"')
    history = [{"role": "user", "content": "go"}, {"role": "assistant", "content": [use("call_0")]}]
    history += [{"role": "user", "content": "stop, try again"}, {"role": "assistant", "content": [use("call_0")]}]
    history += [{"role": "user", "content": [result("call_0", "42")]}]
    if target == Protocol.CHAT:
        text = json.dumps(claude(history))
        assert text.index("No result was recorded") < text.index("try again") < text.index('"42"')


def test_codex_hints_and_hosted_tools_are_left_out():
    tools = [
        {**SHELL, "output_schema": {}, "strict": None},
        SHELL,
        {"type": "web_search", "external_web_access": True},
        {"type": "custom", "name": "apply_patch", "format": {"type": "grammar"}},
        {"type": "namespace", "name": "mcp__x__", "tools": [{**SHELL, "defer_loading": True, "strict": True}]},
    ]
    extra = {
        "service_tier": "priority",
        "truncation": "disabled",
        "previous_response_id": None,
        "a_field_from_a_later_version": 1,
        "reasoning": {"effort": "ultra", "summary": "auto", "context": "all"},
        "text": {"verbosity": "low"},
        "tool_choice": {"type": "custom", "name": "apply_patch"},
    }
    body = codex([user()], tools=tools, **extra)
    assert set(body) == {"model", "messages", "tools", "tool_choice", "stream", "reasoning_effort"}
    assert body["reasoning_effort"] == "high" and body["tool_choice"] == "auto"
    assert [tool["function"]["name"] for tool in body["tools"]] == ["shell", "mcp__x____shell"]
    assert "reasoning_effort" not in codex([user()], reasoning={"effort": "none"})


@pytest.mark.parametrize("kind", ["compaction", "compaction_summary"])
def test_state_only_its_own_provider_can_read_is_still_refused(kind):
    with pytest.raises(UnsupportedFeatureError):
        clean_codex({"input": [{"type": kind, "encrypted_content": "x"}]}, Protocol.CHAT)
    with pytest.raises(ConversionError, match="another provider"):
        clean_codex({"input": [], "previous_response_id": "resp_1"}, Protocol.CHAT)


CLAUDE_TARGETS = [Protocol.CHAT, Protocol.RESPONSES]


@pytest.mark.parametrize("target", CLAUDE_TARGETS)
@pytest.mark.parametrize(
    "block",
    [
        {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {}},
        {"type": "web_search_tool_result", "tool_use_id": "s", "content": []},
        {"type": "fallback", "from": {}, "to": {}},
        {"type": "text", "text": "a", "citations": [{"type": "char_location"}]},
        {"type": "compaction", "content": "summary"},
        {"type": "redacted_thinking", "data": "x"},
    ],
)
def test_claude_blocks_from_another_provider_do_not_block_the_conversation(target, block):
    answer = {"role": "assistant", "content": [block, {"type": "text", "text": "answer"}]}
    body = claude([{"role": "user", "content": "a"}, answer, {"role": "user", "content": "b"}], target)
    assert "answer" in json.dumps(body)


@pytest.mark.parametrize("target", CLAUDE_TARGETS)
@pytest.mark.parametrize(
    "content,expected",
    [
        ([{"type": "tool_reference", "tool_name": "Edit"}], "Edit is available"),
        ([{"type": "search_result", "source": "u", "title": "T", "content": [{"type": "text", "text": "x"}]}], "T - u"),
        (
            [{"type": "document", "title": "D", "source": {"type": "text", "media_type": "text/plain", "data": "abc"}}],
            "abc",
        ),
        ([{"type": "document", "source": {"type": "file", "file_id": "f"}}], "not available"),
        ([], ""),
    ],
)
def test_claude_tool_results_become_text(target, content, expected):
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": [use()]}]
    assert expected in json.dumps(claude([*history, {"role": "user", "content": [result(content=content)]}], target))


@pytest.mark.parametrize("answers", [[], [result("a")], [result("b"), result("a")], [result("a"), result("a")]])
def test_claude_calls_and_results_always_pair(answers):
    last = {"role": "user", "content": [*answers, {"type": "text", "text": "next"}]}
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": [use("a"), use("b")]}, last]
    calls, results = pairs(claude(history))
    assert calls == ["a", "b"] and sorted(results) == calls


def test_claude_repeated_ids_become_unique():
    turn = [{"role": "assistant", "content": [use("x")]}, {"role": "user", "content": [result("x")]}]
    calls, results = pairs(claude([{"role": "user", "content": "q"}, *turn, *turn]))
    assert calls == results == ["x", "x_2"]


def test_claude_hints_are_left_out_and_a_loose_schema_becomes_an_instruction():
    schema = {"type": "object", "properties": {"a": {"type": "integer", "minimum": 1}}}
    extra = {
        "thinking": {"type": "adaptive"},
        "context_management": {"edits": []},
        "service_tier": "auto",
        "top_k": 5,
        "stop_sequences": list("abcde"),
        "output_config": {"effort": "max", "format": {"type": "json_schema", "schema": schema}},
        "tools": [{**READ, "type": "custom", "defer_loading": True, "eager_input_streaming": True, "strict": True}],
    }
    body = claude([{"role": "user", "content": "q"}], **extra)
    assert body["reasoning_effort"] == "high" and body["stop"] == list("abcd")
    assert "response_format" not in body and '"minimum": 1' in body["messages"][0]["content"]
    assert set(body["tools"][0]["function"]) == {"name", "description", "parameters"}
    assert "stop" not in claude([{"role": "user", "content": "q"}], Protocol.RESPONSES, stop_sequences=["x"])


def test_anthropic_server_tools_are_refused_by_name():
    with pytest.raises(ConversionError, match="web_search runs on Anthropic"):
        claude([{"role": "user", "content": "q"}], tools=[{"type": "web_search_20250305", "name": "web_search"}])


def test_half_an_emoji_does_not_fail_the_request():
    assert json.loads(scrub_unicode(b'{"a": "cut \\ud83d here"}')) == {"a": "cut ? here"}


def test_conversation_call_ids_reads_every_protocol():
    chat = {"messages": [{"role": "assistant", "tool_calls": [{"id": "1"}]}]}
    messages = {"messages": [{"role": "assistant", "content": [use("2")]}]}
    assert conversation_call_ids(chat, messages, {"input": [call("3")]}) == {"1", "2", "3"}


PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 50).decode()
PDF = base64.b64encode(b"%PDF-1.4 " + b"0" * 50).decode()


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    ("kind", "media", "data", "kept"),
    [
        ("image", "image/png", PNG[:20] + "\n" + PNG[20:], PNG),
        ("image", "image/jpg", PNG.rstrip("="), PNG),
        ("image", "image/svg+xml", PNG, None),
        ("image", "image/png", "not base64", None),
        ("image", "image/png", "", None),
        ("document", "application/pdf", PDF.rstrip("="), PDF),
        ("document", "application/pdf", PNG, None),
    ],
)
def test_a_damaged_picture_or_pdf_becomes_a_note(target, kind, media, data, kept):
    source = {"type": "base64", "media_type": media, "data": data}
    # Claude Code never converts to its own protocol.
    route = Protocol.RESPONSES if target == Protocol.MESSAGES else target
    from_claude = claude([{"role": "user", "content": [{"type": kind, "source": source}]}], route)
    name, block = ("image_url", "input_image") if kind == "image" else ("file_data", "input_file")
    content = [{"type": block, name: f"data:{media};base64,{data}"}]
    from_codex = codex([{"type": "message", "role": "user", "content": content}], target)
    for body in map(json.dumps, (from_claude, from_codex)):
        assert (kept in body and "not available" not in body) if kept else "is not available" in body


def test_an_unknown_detail_or_leading_bytes_do_not_cost_the_content():
    pdf = base64.b64encode(b"\xef\xbb\xbf\n%PDF-1.7 " + b"0" * 50).decode()
    picture = {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}", "detail": "medium"}
    file = {"type": "input_file", "file_data": f"data:application/pdf;base64,{pdf}"}
    sent = json.dumps(codex([{"type": "message", "role": "user", "content": [picture, file]}]))
    assert PNG in sent and pdf in sent
    assert "medium" not in sent
