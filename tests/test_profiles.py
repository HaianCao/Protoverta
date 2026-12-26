import copy
import json

import pytest

from protoverta.core import ConversionError, Protocol, convert_request
from protoverta.profiles import prepare_codex_request


def codex_request():
    return {
        "model": "example-model",
        "store": False,
        "stream": True,
        "input": [{"role": "developer", "content": "Project instructions"}, {"role": "user", "content": "Hello"}],
        "client_metadata": {"client": "codex"},
        "prompt_cache_key": "opaque-key",
        "include": ["reasoning.encrypted_content"],
        "reasoning": {"summary": "none", "effort": "medium"},
        "parallel_tool_calls": True,
    }


def test_codex_profile_converts_only_explicit_hints_and_preserves_source():
    body = codex_request()
    original = copy.deepcopy(body)
    with pytest.raises(ConversionError, match="unsupported fields"):
        convert_request(body, "responses", "chat")
    prepared = prepare_codex_request(body, Protocol.CHAT)
    converted = convert_request(prepared, "responses", "chat")
    assert converted["reasoning_effort"] == "medium"
    assert converted["parallel_tool_calls"] is True
    assert converted["messages"][0]["role"] == "developer"
    assert body == original


def test_messages_profile_applies_budget_and_initial_instruction_policy():
    prepared = prepare_codex_request(codex_request(), Protocol.MESSAGES, default_max_output_tokens=8192)
    converted = convert_request(prepared, "responses", "messages")
    assert converted["max_tokens"] == 8192
    assert converted["output_config"] == {"effort": "medium"}
    assert converted["system"] == [{"type": "text", "text": "Project instructions"}]
    body = codex_request()
    body["max_output_tokens"] = 256
    assert prepare_codex_request(body, Protocol.MESSAGES, default_max_output_tokens=8192)["max_output_tokens"] == 256


@pytest.mark.parametrize(
    "field,value",
    [
        ("include", ["web_search_call.action.sources"]),
        ("reasoning", {"summary": "auto"}),
        ("text", {"format": {"type": "unknown"}}),
    ],
)
def test_codex_profile_rejects_unmapped_behavior(field, value):
    body = codex_request()
    body[field] = value
    with pytest.raises(ConversionError):
        prepare_codex_request(body, Protocol.CHAT)


def _messages_history(entries, **options):
    body = {"model": "m", "input": entries}
    prepared = prepare_codex_request(body, Protocol.MESSAGES, default_max_output_tokens=64, **options)
    return convert_request(prepared, "responses", "messages", messages_mid_system=bool(options))


def test_codex_later_instructions_stay_in_place_as_labelled_user_text():
    # What Codex sends after compacting or switching models.
    result = _messages_history(
        [
            {"role": "developer", "content": "First"},
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello"},
            {"role": "developer", "content": [{"type": "input_text", "text": "Later"}]},
            {"role": "user", "content": "Next"},
        ]
    )
    assert "First" in json.dumps(result["system"]) and "Later" not in json.dumps(result["system"])
    history = json.dumps(result["messages"])
    assert history.index("Hello") < history.index("<system-reminder>") < history.index("Later") < history.index("Next")
    assert {message["role"] for message in result["messages"]} == {"user", "assistant"}


def test_codex_later_instructions_never_separate_a_tool_call_from_its_result():
    result = _messages_history(
        [
            {"role": "user", "content": "Hi"},
            {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
            {"type": "function_call", "call_id": "b", "name": "f", "arguments": "{}"},
            {"role": "developer", "content": "Later"},
            {"type": "function_call_output", "call_id": "a", "output": "1"},
            {"type": "function_call_output", "call_id": "b", "output": "2"},
        ]
    )
    kinds = [
        block["type"]
        for message in result["messages"][1:]
        for block in (message["content"] if isinstance(message["content"], list) else [{"type": "text"}])
    ]
    assert kinds[:4] == ["tool_use", "tool_use", "tool_result", "tool_result"]
    assert "Later" in json.dumps(result["messages"][-1])


def test_codex_system_role_is_used_only_where_the_listed_model_accepts_it():
    later = {"role": "developer", "content": "Later"}
    allowed = _messages_history([{"role": "user", "content": "Hi"}, later], messages_mid_system=True)
    assert [message["role"] for message in allowed["messages"]] == ["user", "system"]
    moved = _messages_history(
        [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Yo"}, later], messages_mid_system=True
    )
    assert [message["role"] for message in moved["messages"]] == ["user", "assistant", "user"]


def test_multiple_response_tool_calls_stay_in_one_assistant_turn():
    body = {
        "model": "m",
        "input": [
            {"type": "function_call", "call_id": f"call_{index}", "name": "lookup", "arguments": "{}"}
            for index in range(2)
        ]
        + [
            {
                "type": "function_call_output",
                "id": f"output_{index}",
                "call_id": f"call_{index}",
                "output": [{"type": "input_text", "text": f"result_{index}"}],
            }
            for index in range(2)
        ],
    }
    converted = convert_request(body, "responses", "chat")
    assert [item["role"] for item in converted["messages"]] == ["assistant", "tool", "tool"]
    assert len(converted["messages"][0]["tool_calls"]) == 2
    assert converted["messages"][2]["content"] == "result_1"


def test_effort_and_sequential_tool_choice_round_trip():
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "Hi"}],
        "max_tokens": 16,
        "reasoning_effort": "low",
        "parallel_tool_calls": False,
        "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
    }
    messages = convert_request(body, "chat", "messages")
    assert messages["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    result = convert_request(messages, "messages", "chat")
    assert result["reasoning_effort"] == "low"
    assert result["parallel_tool_calls"] is False
    body["tool_choice"] = "none"
    assert convert_request(body, "chat", "messages")["tool_choice"] == {"type": "none"}


def test_codex_pictures_reach_messages_without_the_detail_hint():
    picture = {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo=", "detail": "high"}
    result = _messages_history(
        [
            {"role": "user", "content": [{"type": "input_text", "text": "See"}, dict(picture)]},
            {"type": "function_call", "call_id": "a", "name": "view_image", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "a", "output": [dict(picture)]},
        ]
    )
    assert json.dumps(result["messages"]).count("iVBORw0KGgo=") == 2


GOAL = {"type": "function_call_output", "name": "goal_objective", "namespace": "agent", "output": "Rename add"}


@pytest.mark.parametrize("target", ["chat", "messages"])
def test_codex_goal_note_is_kept_as_labelled_text(target):
    body = {"model": "m", "input": [{"role": "user", "content": "Hi"}, dict(GOAL)]}
    prepared = prepare_codex_request(body, Protocol(target), default_max_output_tokens=64)
    messages = convert_request(prepared, "responses", target)["messages"]
    assert {message["role"] for message in messages} == {"user"}
    assert "agent.goal_objective" in json.dumps(messages) and "Rename add" in json.dumps(messages)


@pytest.mark.parametrize("target", ["chat", "messages"])
def test_codex_notes_during_a_tool_call_follow_its_result(target):
    entries = [
        {"role": "user", "content": "Hi"},
        {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
        dict(GOAL),
        {"type": "function_call_output", "call_id": "a", "output": "RESULT"},
    ]
    prepared = prepare_codex_request({"model": "m", "input": entries}, Protocol(target), default_max_output_tokens=64)
    history = json.dumps(convert_request(prepared, "responses", target)["messages"])
    assert history.index("RESULT") < history.index("Rename add")


def test_an_unanswered_call_does_not_hold_back_later_messages():
    entries = [
        {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
    ]
    prepared = prepare_codex_request({"model": "m", "input": entries}, Protocol.CHAT)
    assert prepared["input"] == entries
