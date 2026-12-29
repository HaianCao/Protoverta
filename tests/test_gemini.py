"""Clients of the Gemini API, such as Antigravity CLI, in front of every upstream API."""

import base64
import http.client
import io
import json
import time
from urllib.parse import urlsplit

import pytest
from test_cli_notices import ANSWER, gateway, refused
from test_retry_policy import Upstream
from test_retry_policy import gateway as native_gateway

from protoverta import gateway_handler
from protoverta.core import ConversionError, Protocol, convert_request
from protoverta.gemini import KEEPALIVE, NO_ANSWER, GeminiCall, GeminiStream, gemini_answer, gemini_call
from protoverta.gemini import messages_request as convert
from protoverta.server import GatewayConfig
from protoverta.sse import encode_sse

STREAM = "/v1beta/models/gemini-x:streamGenerateContent?alt=sse"
CALL = GeminiCall("gemini-x", True)
READ = {"name": "read_file", "description": "Read", "parametersJsonSchema": {"type": "object", "properties": {}}}
HELLO = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}], "tools": [{"functionDeclarations": [READ]}]}
PNG = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
).decode()


def said(text, role="user"):
    return {"role": role, "parts": [{"text": text}]}


def request(*contents, **fields):
    return convert({"contents": list(contents), **fields}, CALL)


def post(address, path, body, **headers):
    connection = http.client.HTTPConnection(*address, timeout=10)
    try:
        connection.request("POST", path, json.dumps(body), {"x-goog-api-key": "local", **headers})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def chunks(raw):
    lines = [line for line in raw.decode().split("\n") if line]
    # Any other line ends the request of Antigravity CLI.
    assert all(line.startswith("data: ") for line in lines)
    return [json.loads(line[6:]) for line in lines]


def parts(raw):
    return [
        part
        for chunk in chunks(raw)
        for candidate in chunk.get("candidates", [])
        for part in candidate["content"]["parts"]
    ]


def sse(*events):
    return b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)


def chat(delta, reason=None, **fields):
    return {"id": "c", "model": "m", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}], **fields}


# -- Address -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "call"),
    [
        (STREAM, CALL),
        ("/v1/models/a:generateContent", GeminiCall("a", False)),
        ("/v1beta/models/nvidia/nemotron:free:streamGenerateContent", GeminiCall("nvidia/nemotron:free", True)),
        ("/v1beta/models/a%2Fb:generateContent", GeminiCall("a/b", False)),
        ("/v1beta/models/a:embedContent", None),
        ("/v1beta/models/:generateContent", None),
        ("/v1/models", None),
        ("/v1/messages", None),
    ],
)
def test_the_address_names_model_and_method(path, call):
    assert gemini_call(urlsplit(path)) == call


# -- Request -----------------------------------------------------------------


def test_calls_and_results_keep_their_ids_whatever_their_role():
    body = request(
        said("read both"),
        {
            "role": "model",
            "parts": [
                {"text": "thinking", "thought": True},
                {"functionCall": {"id": "one", "name": "read_file", "args": {"Path": "a"}}, "thoughtSignature": "x"},
                {"functionCall": {"name": "read_file", "args": {"Path": "b"}}},
            ],
        },
        # Antigravity CLI sends results as the model.
        {
            "role": "model",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"output": "B"}}},
                {"functionResponse": {"id": "one", "name": "read_file", "response": {"error": "no such file"}}},
            ],
        },
        said("done", "model"),
    )
    user, calls, results, answer = body["messages"]
    assert (user["role"], calls["role"], results["role"], answer["role"]) == ("user", "assistant", "user", "assistant")
    assert [block["type"] for block in calls["content"]] == ["tool_use", "tool_use"]
    ids = {block["input"]["Path"]: block["id"] for block in calls["content"]}
    given = {block["tool_use_id"]: str(block["content"]) for block in results["content"]}
    assert "no such file" in given["one"] and "B" in given[ids["b"]]


def test_a_result_that_names_its_call_is_matched_by_id():
    body = request(
        said("go"),
        {"role": "model", "parts": [{"functionCall": {"id": i, "name": "f", "args": {}}} for i in ("x", "y")]},
        {
            "role": "user",
            "parts": [
                {"functionResponse": {"id": i, "name": "f", "response": {"output": f"result {i}"}}} for i in ("y", "x")
            ],
        },
    )
    results = {block["tool_use_id"]: str(block["content"]) for block in body["messages"][2]["content"]}
    assert "result x" in results["x"] and "result y" in results["y"]


def test_an_interrupted_call_gets_a_result():
    body = request(said("go"), {"role": "model", "parts": [{"functionCall": {"name": "f"}}]}, said("stop"))
    last = body["messages"][-1]["content"]
    assert last[0]["type"] == "tool_result" and last[-1]["text"] == "stop"
    for target in (Protocol.CHAT, Protocol.RESPONSES):
        convert_request(body, Protocol.MESSAGES, target, arrange_history=True)


def test_media_becomes_what_providers_can_read():
    inline = [
        {"inlineData": {"mimeType": "image/png", "data": PNG}},
        {"inlineData": {"mimeType": "text/plain", "data": base64.b64encode("chào".encode()).decode()}},
        {"inlineData": {"mimeType": "audio/wav", "data": "AAAA"}},
        {"fileData": {"mimeType": "video/mp4", "fileUri": "https://example.com/v"}},
    ]
    result = {"functionResponse": {"name": "f", "response": {}, "parts": [inline[0]]}}
    body = request(
        {"role": "user", "parts": inline},
        {"role": "model", "parts": [{"functionCall": {"name": "f"}}]},
        {"role": "user", "parts": [result]},
    )
    first = body["messages"][0]["content"]
    assert [block["type"] for block in first] == ["image", "text", "text", "text"]
    assert first[1]["text"] == "chào" and "audio/wav" in first[2]["text"] and "example.com/v" in first[3]["text"]
    assert body["messages"][2]["content"][0]["content"][0]["type"] == "image"


def test_schemas_in_the_openapi_style_become_json_schema():
    parameters = {
        "type": "OBJECT",
        "properties": {
            "type": {"type": "STRING", "nullable": True},
            "n": {"type": "ARRAY", "items": {"type": "NUMBER"}},
        },
        "propertyOrdering": ["type", "n"],
        "required": ["type"],
    }
    tools = [{"functionDeclarations": [{"name": "f", "parameters": parameters}, {"name": "bare"}]}]
    first, second = request(said("hi"), tools=tools)["tools"]
    assert first["input_schema"] == {
        "type": "object",
        "properties": {"type": {"type": ["string", "null"]}, "n": {"type": "array", "items": {"type": "number"}}},
        "required": ["type"],
    }
    assert second["input_schema"] == {"type": "object", "properties": {}}


@pytest.mark.parametrize(
    ("config", "choice"),
    [
        ({"mode": "AUTO"}, {"type": "auto"}),
        ({"mode": "NONE"}, {"type": "none"}),
        ({"mode": "ANY"}, {"type": "any"}),
        ({"mode": "ANY", "allowedFunctionNames": ["read_file"]}, {"type": "tool", "name": "read_file"}),
    ],
)
def test_tool_modes(config, choice):
    body = convert({**HELLO, "toolConfig": {"functionCallingConfig": config}}, CALL)
    assert body["tool_choice"] == choice


def test_settings_are_carried_over():
    config = {
        "maxOutputTokens": 500,
        "temperature": 1.7,
        "topP": 0.9,
        "topK": 40,
        "stopSequences": ["END"],
        "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "XHIGH"},
    }
    body = request(said("hi"), generationConfig=config, systemInstruction={"parts": [{"text": "Be brief."}]})
    assert body == {
        "model": "gemini-x",
        "system": [{"type": "text", "text": "Be brief."}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        "max_tokens": 500,
        "stream": True,
        "temperature": 1,
        "top_p": 0.9,
        "stop_sequences": ["END"],
        "output_config": {"effort": "high"},
    }
    assert convert({"contents": said("hi")}, CALL, model="mine", max_tokens=77) == {
        "model": "mine",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        "max_tokens": 77,
        "stream": True,
    }


def test_json_output_is_asked_for():
    schema = {"type": "OBJECT", "properties": {"a": {"type": "STRING"}}}
    asked = {"responseMimeType": "application/json"}
    assert request(said("hi"), generationConfig=asked)["system"][0]["text"] == "Answer with JSON only."
    assert "JSON" in json.dumps(request(said("hi"), generationConfig={**asked, "responseSchema": schema}))


@pytest.mark.parametrize(
    "body",
    [
        {"contents": [said("hi")], "tools": [{"googleSearch": {}}]},
        {"contents": [said("hi")], "cachedContent": "cachedContents/1"},
        {"contents": []},
        {"contents": "hi"},
    ],
)
def test_what_only_google_can_do_is_refused(body):
    with pytest.raises(ConversionError):
        convert(body, CALL)


# -- Answer ------------------------------------------------------------------


def test_a_native_stream_is_rewritten():
    events = [
        {
            "type": "message_start",
            "message": {"model": "m", "usage": {"input_tokens": 7, "cache_read_input_tokens": 3}},
        },
        {"type": "ping"},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hm"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "s"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "chào"}},
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "t", "name": "f", "input": {}},
        },
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"a":'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "1}"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    raw = b"".join(encode_sse(event["type"], json.dumps(event)) for event in events)
    whole = GeminiStream().feed(raw)
    bytewise = GeminiStream()
    assert b"".join(bytewise.feed(raw[i : i + 1]) for i in range(len(raw))) == whole
    assert parts(whole) == [
        {"text": "hm", "thought": True},
        {"text": "chào"},
        {"functionCall": {"id": "t", "name": "f", "args": {"a": 1}}},
    ]
    last = chunks(whole)[-1]
    assert last["candidates"][0]["finishReason"] == "STOP" and last["modelVersion"] == "m"
    assert last["usageMetadata"] == {
        "promptTokenCount": 10,
        "candidatesTokenCount": 5,
        "totalTokenCount": 15,
        "cachedContentTokenCount": 3,
    }


def test_a_complete_answer_is_rewritten():
    blocks = [{"type": "text", "text": "a"}, {"type": "tool_use", "id": "t", "name": "f", "input": {"x": 1}}]
    result = gemini_answer({"model": "m", "content": blocks, "stop_reason": "max_tokens", "usage": {}})
    candidate = result["candidates"][0]
    assert candidate["finishReason"] == "MAX_TOKENS"
    assert candidate["content"]["parts"] == [
        {"text": "a"},
        {"functionCall": {"id": "t", "name": "f", "args": {"x": 1}}},
    ]
    empty = gemini_answer({"model": "m", "content": [], "stop_reason": "end_turn"})
    assert empty["candidates"][0]["content"]["parts"] == [{"text": NO_ANSWER}]


def test_fields_in_snake_case_mean_the_same():
    snake = {
        "system_instruction": {"parts": [{"text": "Be brief."}]},
        "contents": [{"parts": [{"inline_data": {"mime_type": "image/png", "data": PNG}}]}],
        "tools": [{"function_declarations": [{"name": "f", "parameters_json_schema": {"type": "object"}}]}],
        "tool_config": {"function_calling_config": {"mode": "ANY"}},
        "generation_config": {"max_output_tokens": 7, "thinking_config": {"thinking_level": "LOW"}},
    }
    body = convert(snake, CALL)
    assert body["system"] == [{"type": "text", "text": "Be brief."}] and body["max_tokens"] == 7
    assert body["messages"][0]["content"][0]["type"] == "image"
    assert body["tools"][0]["input_schema"] == {"type": "object"} and body["tool_choice"] == {"type": "any"}
    assert body["output_config"] == {"effort": "low"}


def test_arguments_and_results_keep_their_own_field_names():
    call = {"functionCall": {"name": "f", "args": {"file_path": "a_b"}}}
    answer = {"functionResponse": {"name": "f", "response": {"exit_code": 0}}}
    body = request(said("go"), {"role": "model", "parts": [call]}, {"role": "user", "parts": [answer]})
    assert body["messages"][1]["content"][0]["input"] == {"file_path": "a_b"}
    assert "exit_code" in body["messages"][2]["content"][0]["content"][0]["text"]


def test_an_unnamed_call_never_takes_the_id_of_another():
    calls = [{"functionCall": {"name": "f"}}, {"functionCall": {"id": "call_1", "name": "f"}}]
    results = [
        {"functionResponse": {"id": "call_1", "name": "f", "response": {"output": "named"}}},
        {"functionResponse": {"name": "f", "response": {"output": "unnamed"}}},
    ]
    body = request(said("go"), {"role": "model", "parts": calls}, {"role": "user", "parts": results})
    unnamed, named = (block["id"] for block in body["messages"][1]["content"])
    told = {block["tool_use_id"]: block["content"][0]["text"] for block in body["messages"][2]["content"]}
    assert told == {unnamed: "unnamed", named: "named"}


def test_blank_results_leave_no_empty_block():
    call = {"functionCall": {"id": "a", "name": "f"}}
    code = {"codeExecutionResult": {"outcome": "OUTCOME_OK"}}
    answer = {"functionResponse": {"id": "a", "name": "f", "response": {"output": ""}}}
    body = request(said("go"), {"role": "model", "parts": [code, call]}, {"role": "user", "parts": [answer]})
    assert [block["type"] for block in body["messages"][1]["content"]] == ["tool_use"]
    assert body["messages"][2]["content"][0]["content"] == ""


def test_a_late_result_follows_its_call():
    call = {"functionCall": {"id": "a", "name": "f"}}
    answer = {"functionResponse": {"id": "a", "name": "f", "response": {"output": "done"}}}
    late = {"role": "user", "parts": [answer]}
    body = request(said("go"), {"role": "model", "parts": [call]}, said("wait"), said("working", "model"), late)
    assert [message["role"] for message in body["messages"]] == ["user", "assistant", "user", "assistant"]
    assert [block["type"] for block in body["messages"][2]["content"]] == ["tool_result", "text"]


def test_an_unknown_empty_result_leaves_no_blank_text():
    answer = {"functionResponse": {"id": "gone", "name": "f", "response": None}}
    body = request(said("go"), {"role": "user", "parts": [answer]})
    assert all(block["text"].strip() for block in body["messages"][0]["content"])


def test_a_picture_of_the_model_becomes_a_note():
    picture = {"inlineData": {"mimeType": "image/png", "data": PNG}}
    body = request(said("draw"), {"role": "model", "parts": [picture]}, said("nice"))
    assert body["messages"][1]["content"][0]["type"] == "text"


def test_nullable_choices_accept_null():
    schema = {
        "type": "OBJECT",
        "properties": {
            "a": {"type": "STRING", "enum": ["x"], "nullable": True},
            "b": {"anyOf": [{"type": "STRING"}], "nullable": True},
        },
    }
    body = request(said("hi"), tools=[{"functionDeclarations": [{"name": "f", "parameters": schema}]}])
    properties = body["tools"][0]["input_schema"]["properties"]
    assert properties["a"] == {"type": ["string", "null"], "enum": ["x", None]}
    assert properties["b"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}


# -- Gateway -----------------------------------------------------------------


def test_an_answer_streams_as_plain_data_lines():
    upstream = Upstream(ANSWER)
    with gateway(upstream, "claude") as address:
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and parts(raw) == [{"text": "hello"}]
    assert chunks(raw)[-1]["candidates"][0]["finishReason"] == "STOP"


def test_an_answer_without_stream():
    reply = {
        "id": "c",
        "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    with gateway(Upstream(json.dumps(reply).encode()), "claude") as address:
        status, raw = post(address, "/v1beta/models/x:generateContent", HELLO)
    answer = json.loads(raw)
    assert status == 200 and answer["candidates"][0]["content"]["parts"] == [{"text": "hello"}]
    assert answer["usageMetadata"]["totalTokenCount"] == 6


@pytest.mark.parametrize(
    "headers", [{"x-goog-api-key": "wrong"}, {"x-goog-api-key": "", "Authorization": "Bearer local"}]
)
def test_the_key_is_checked(headers):
    upstream = Upstream(ANSWER)
    with gateway(upstream, "claude", notices=False) as address:
        status, raw = post(address, STREAM, HELLO, **headers)
    assert status == 401 and upstream.calls == 0
    assert json.loads(raw)["error"]["status"] == "UNAUTHENTICATED"


def test_every_request_uses_the_model_of_the_session(monkeypatch):
    # Antigravity CLI names Google's small models for titles, searches and subagents.
    seen = []

    def upstream(sent, *, timeout):
        seen.append(json.loads(sent.data)["model"])
        return Upstream(ANSWER)(sent, timeout=timeout)

    original = gateway_handler.GatewaySession.__init__

    def with_model(self, config, **options):
        object.__setattr__(config, "gemini_model", "mine")
        original(self, config, **options)

    monkeypatch.setattr(gateway_handler.GatewaySession, "__init__", with_model)
    with gateway(upstream, "claude") as address:
        assert post(address, STREAM, HELLO)[0] == 200
    assert seen == ["mine"]
    for model in ("", 3):
        with pytest.raises(ValueError, match="gemini_model"):
            GatewayConfig(Protocol.CHAT, "https://example.invalid/v1", "key", "local", gemini_model=model)


def test_a_wait_stays_inside_the_gateway():
    upstream = Upstream(refused(503, "no capacity"), ANSWER)
    with gateway(upstream, "claude", delay_seconds=0) as address:
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and upstream.calls == 2 and parts(raw) == [{"text": "hello"}]


@pytest.mark.parametrize(
    ("status", "shown", "words"),
    [
        (401, 422, "Check the key in setup."),
        (402, 422, "Top up, wait for the reset"),
        (404, 404, "Choose another model in setup."),
        (429, 422, "Wait a little"),
        (503, 422, "Try again later"),
    ],
)
def test_a_final_failure_is_shown_once_with_advice(status, shown, words):
    # Antigravity CLI repeats a 429 or 503 without telling why.
    with gateway(Upstream(refused(status, "no")), "claude", max_retries=0) as address:
        code, raw = post(address, STREAM, HELLO)
    error = json.loads(raw)["error"]
    assert code == error["code"] == shown and words in error["message"]


def test_a_conversation_that_is_too_long_gets_advice():
    words = "This model's maximum context length is 1000 tokens. However, you requested 90000 tokens."
    with gateway(Upstream(refused(400, words)), "claude", max_retries=0) as address:
        code, raw = post(address, STREAM, HELLO)
    message = json.loads(raw)["error"]["message"]
    assert code == 400 and "/compact" in message and "capability_rejected" not in message


@pytest.mark.parametrize("text", ["\n", "  "])
def test_blank_text_is_no_answer(text):
    with gateway(Upstream(sse(chat({"content": text}), chat({}, "stop"))), "claude", max_retries=0) as address:
        assert post(address, STREAM, HELLO)[0] == 503
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and parts(raw)[-1] == {"text": NO_ANSWER}
    blank = {"model": "m", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
    assert gemini_answer(blank)["candidates"][0]["content"]["parts"] == [{"text": NO_ANSWER}]


@pytest.mark.parametrize(("level", "effort"), [("LOW", "low"), ("MAX", "high"), ("NONE", None), ("MINIMAL", "low")])
def test_only_known_efforts_are_sent(level, effort):
    body = request(said("hi"), generationConfig={"thinkingConfig": {"thinkingLevel": level}})
    assert body.get("output_config", {}).get("effort") == effort


def test_an_empty_answer_is_asked_for_once_more_and_then_named():
    # Antigravity CLI would request it again without pause and without end.
    upstream = Upstream(sse(chat({"content": ""}), chat({}, "stop")) + b"data: [DONE]\n\n")
    with gateway(upstream, "claude", max_retries=0) as address:
        assert post(address, STREAM, HELLO)[0] == 503
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and parts(raw) == [{"text": NO_ANSWER}]


def test_a_broken_answer_ends_with_an_error():
    # Without one, Antigravity CLI would keep the half answer as complete.
    with gateway(Upstream(sse(chat({"content": "half"}))), "claude", max_retries=0) as address:
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and chunks(raw)[-1]["error"]["code"] == 503


def test_a_slow_answer_is_kept_alive_with_empty_chunks(monkeypatch):
    first = sse(chat({"content": "hello"}))

    class Slow(io.BytesIO):
        def read1(self, size=-1):
            if not self.tell():
                return self.read(len(first))
            time.sleep(0.4)
            return self.read(size)

    monkeypatch.setattr(gateway_handler, "STREAM_HEARTBEAT_INTERVAL", 0.05)
    body = first + sse(chat({}, "stop")) + b"data: [DONE]\n\n"
    with gateway(lambda sent, *, timeout: Slow(body), "claude") as address:
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and KEEPALIVE in raw and parts(raw) == [{"text": "hello"}]


HALF = (
    {
        "type": "message_start",
        "message": {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": []},
    },
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "half"}},
)
END = (
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
)


@pytest.mark.parametrize(("kind", "code"), [("overloaded_error", 503), ("invalid_request_error", 400)])
def test_an_error_in_a_native_stream_reaches_the_client(kind, code):
    failure = {"type": "error", "error": {"type": kind, "message": "busy"}}
    with native_gateway(Upstream(sse(*HALF, failure)), Protocol.MESSAGES, max_retries=0) as address:
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and chunks(raw)[-1]["error"]["code"] == code
    assert chunks(raw)[-1]["error"]["message"] == "busy"


def test_a_done_marker_after_a_native_stream_changes_nothing():
    with native_gateway(Upstream(sse(*HALF, *END) + b"data: [DONE]\n\n"), Protocol.MESSAGES) as address:
        status, raw = post(address, STREAM, HELLO)
    assert status == 200 and chunks(raw)[-1]["candidates"][0]["finishReason"] == "STOP"


def test_deeply_nested_arguments_reach_the_tool_as_text():
    call = {"type": "tool_use", "id": "a", "name": "f", "input": {}}
    delta = {"type": "input_json_delta", "partial_json": "[" * 200_000}
    raw = GeminiStream().feed(
        sse(
            {"type": "content_block_start", "index": 0, "content_block": call},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
        )
    )
    assert "invalid_arguments" in parts(raw)[0]["functionCall"]["args"]
