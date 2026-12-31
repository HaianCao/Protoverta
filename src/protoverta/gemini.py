"""Serve clients of the Gemini API, such as Antigravity CLI.

A Gemini request is rewritten as a Messages request before anything else looks
at it, and the Messages answer is rewritten on its way out. Everything between
(conversion, retries, adaptation) therefore treats the client as a Messages
client. Only clients speak Gemini here; providers are never called with it.

Antigravity CLI is strict about the answer: any line that is not ``data:`` ends
its request, a stream that stops without an error counts as complete, and an
answer without content is requested again at once and without end.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import SplitResult, unquote

from .cli_requests import prepare_claude_request
from .core import ConversionError, Protocol
from .json_shapes import as_json, dicts, text_or_empty
from .sse import SSEParser

#: An empty chunk; Gemini clients refuse the comments that keep other streams alive.
KEEPALIVE = b"data: {}\n\n"
NO_ANSWER = "[The model gave no answer.]"
DEFAULT_MAX_TOKENS = 8192

_METHODS = {"generateContent": False, "streamGenerateContent": True}
_STATUS_NAMES = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    408: "DEADLINE_EXCEEDED",
    413: "INVALID_ARGUMENT",
    422: "INVALID_ARGUMENT",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}
_FINISH_REASONS = {
    "max_tokens": "MAX_TOKENS",
    "model_context_window_exceeded": "MAX_TOKENS",
    "refusal": "SAFETY",
}

#: Errors of Messages providers that the same request would meet again; Antigravity CLI repeats a 503.
_LASTING_ERRORS = frozenset(
    {
        "authentication_error",
        "billing_error",
        "invalid_request_error",
        "not_found_error",
        "permission_error",
        "request_too_large",
    }
)


@dataclass(frozen=True, slots=True)
class GeminiCall:
    """What the address of a Gemini request says."""

    model: str
    streaming: bool


def gemini_call(target: SplitResult) -> GeminiCall | None:
    """The call addressed by ``/v1beta/models/MODEL:METHOD``; None for any other address."""
    for version in ("/v1beta/models/", "/v1/models/"):
        if target.path.startswith(version):
            model, separator, method = target.path.removeprefix(version).rpartition(":")
            if separator and model and method in _METHODS:
                return GeminiCall(unquote(model), _METHODS[method])
    return None


# -- Request -----------------------------------------------------------------


def _fields(value: Any) -> dict[str, Any]:
    """An object of the API with its fields in camel case; Google also accepts ``snake_case``."""
    if not isinstance(value, dict):
        return {}
    return {re.sub(r"_([a-z])", lambda match: match[1].upper(), name): item for name, item in value.items()}


def _objects(value: Any) -> list[dict[str, Any]]:
    return [_fields(item) for item in dicts(value)]


def _media(mime: Any, data: Any) -> dict[str, Any]:
    """Inline data as a picture, a PDF or text."""
    kind = text_or_empty(mime).partition(";")[0].strip().lower()
    # Gemini clients may use the URL-safe alphabet.
    encoded = text_or_empty(data).replace("-", "+").replace("_", "/")
    if kind.startswith("image/"):
        return {"type": "image", "source": {"type": "base64", "media_type": kind, "data": encoded}}
    if kind == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": kind, "data": encoded}}
    if kind.startswith("text/") or kind == "application/json":
        try:
            text = base64.b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            text = ""
        if text.strip():
            return _text(text)
    return _text(f"[A file of type {kind or 'unknown'} is not available on this connection]")


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _said(text: Any) -> list[dict[str, Any]]:
    """Text as a block; none for blank text, which Messages providers refuse."""
    return [_text(text)] if isinstance(text, str) and text.strip() else []


def _content(part: dict[str, Any]) -> list[dict[str, Any]]:
    """The blocks of a part that is neither a call nor a result."""
    if part.get("thought") is True:
        return []
    if isinstance(part.get("text"), str):
        return _said(part["text"])
    if inline := _fields(part.get("inlineData")):
        return [_media(inline.get("mimeType"), inline.get("data"))]
    if file := _fields(part.get("fileData")):
        address = text_or_empty(file.get("fileUri"))
        if address.startswith("https://") and text_or_empty(file.get("mimeType")).startswith("image/"):
            return [{"type": "image", "source": {"type": "url", "url": address}}]
        return [_text(f"[The file {address} is not available on this connection]")]
    for name in ("executableCode", "codeExecutionResult"):
        if isinstance(value := part.get(name), dict):
            return _said(value.get("code") or value.get("output"))
    return []


def _result(answer: dict[str, Any], call_id: str) -> dict[str, Any]:
    response = answer.get("response")
    content: list[dict[str, Any]]
    failed = isinstance(response, dict) and set(response) == {"error"}
    if isinstance(response, dict) and len(response) == 1 and next(iter(response)) in ("output", "result", "error"):
        value = next(iter(response.values()))
        content = _said(value if isinstance(value, str) else as_json(value))
    else:
        content = [_text(as_json(response))] if response else []
    for part in _objects(answer.get("parts")):
        content += _content(part)
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **({"is_error": True} if failed else {})}


def _messages(contents: Any) -> list[dict[str, Any]]:
    """The conversation, with neighbouring turns of one side joined.

    What a part is decides its side: clients send tool results with any role.
    """
    messages: list[dict[str, Any]] = []
    #: Calls without a result yet: name, ID, whether the client gave the ID, where the result belongs.
    open_calls: list[tuple[str, str, bool, int]] = []
    count = 0
    if isinstance(contents, dict):
        contents = [contents]
    for content in dicts(contents):
        spoken = "assistant" if content.get("role") == "model" else "user"
        for part in _objects(content.get("parts")):
            if isinstance(call := part.get("functionCall"), dict):
                count += 1
                name = text_or_empty(call.get("name"))
                given = text_or_empty(call.get("id"))
                call_id = given or f"unnamed_call_{count}"
                role = "assistant"
                place = len(messages) + (not messages or messages[-1]["role"] != role)
                open_calls.append((name, call_id, bool(given), place))
                blocks = [{"type": "tool_use", "id": call_id, "name": name, "input": call.get("args") or {}}]
            elif isinstance(answer := part.get("functionResponse"), dict):
                given, name = text_or_empty(answer.get("id")), text_or_empty(answer.get("name"))
                fitting = [item for item in open_calls if (item[1] == given if given else item[0] == name)]
                # A result without an ID belongs to a call without one, if there is any.
                match = min(fitting, key=lambda item: item[2], default=None)
                role, blocks = "user", [_result(answer, match[1] if match is not None else given)]
                if match is not None:
                    open_calls.remove(match)
                    if match[3] < len(messages):  # Also when the model has spoken since.
                        messages[match[3]]["content"] += blocks
                        continue
            else:
                role, blocks = spoken, _content(part)
                if role == "assistant" and blocks and blocks[0]["type"] != "text":
                    # Providers accept pictures and files only from the user.
                    blocks = [_text("[A file that the model made is not available on this connection]")]
            if not blocks:
                continue
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += blocks
            else:
                messages.append({"role": role, "content": blocks})
    return messages


def _schema(value: Any) -> Any:
    """A schema in the OpenAPI style of Gemini as JSON Schema; JSON Schema stays as it is."""
    if isinstance(value, list):
        return [_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key in ("properties", "$defs", "definitions") and isinstance(item, dict):
            result[key] = {name: _schema(schema) for name, schema in item.items()}
        elif key == "type" and isinstance(item, str):
            result[key] = item.lower()
        elif key in ("enum", "const", "default", "example", "examples", "required"):
            result[key] = item
        elif key not in ("$schema", "nullable", "propertyOrdering"):
            result[key] = _schema(item)
    if value.get("nullable") is True:
        if isinstance(result.get("type"), str):
            result["type"] = [result["type"], "null"]
        if isinstance(result.get("enum"), list) and None not in result["enum"]:
            result["enum"] = [*result["enum"], None]
        if isinstance(result.get("anyOf"), list):
            result["anyOf"].append({"type": "null"})
    return result


def _tools(value: Any) -> list[dict[str, Any]]:
    tools = []
    for group in _objects(value):
        for name in group:
            if name != "functionDeclarations":
                # Without this refusal the model would make up the results.
                raise ConversionError(f"{name} runs on Google's servers and is not available on this connection")
        for function in _objects(group.get("functionDeclarations")):
            schema = _schema(function.get("parametersJsonSchema") or function.get("parameters"))
            if not isinstance(schema, dict) or not schema:
                schema = {"type": "object", "properties": {}}
            tools.append(
                {
                    "name": function.get("name"),
                    "description": text_or_empty(function.get("description")),
                    "input_schema": schema,
                }
            )
    return tools


def _tool_choice(value: Any) -> dict[str, Any] | None:
    config = _fields(_fields(value).get("functionCallingConfig"))
    if not config:
        return None
    mode, names = config.get("mode"), config.get("allowedFunctionNames")
    if mode == "NONE":
        return {"type": "none"}
    if mode == "ANY":
        if isinstance(names, list) and len(names) == 1:
            return {"type": "tool", "name": names[0]}
        return {"type": "any"}
    return {"type": "auto"}


def _output_config(config: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    level = _fields(config.get("thinkingConfig")).get("thinkingLevel")
    if isinstance(level, str) and level != "THINKING_LEVEL_UNSPECIFIED":
        result["effort"] = level.lower()
    schema = config.get("responseJsonSchema") or config.get("responseSchema")
    if isinstance(schema, dict):
        result["format"] = {"type": "json_schema", "schema": _schema(schema)}
    return result


def messages_request(
    body: dict[str, Any], call: GeminiCall, *, model: str | None = None, max_tokens: int | None = None
) -> dict[str, Any]:
    """The Messages request with the meaning of the Gemini request ``body``.

    ``model`` replaces the one in the address. ``max_tokens`` applies when the
    client sets no limit. Settings without a counterpart, such as ``topK`` or
    the safety settings, are left out.
    """
    body = _fields(body)
    if body.get("cachedContent"):
        raise ConversionError("cached content is kept by Google and is not available on this connection")
    config = _fields(body.get("generationConfig"))
    instruction = _fields(body.get("systemInstruction"))
    system = [
        block for part in _objects(instruction.get("parts")) for block in _content(part) if block["type"] == "text"
    ]
    if config.get("responseMimeType") == "application/json" and not _output_config(config).get("format"):
        system.append(_text("Answer with JSON only."))
    result: dict[str, Any] = {
        "model": model or call.model,
        "messages": _messages(body.get("contents")),
        "max_tokens": config.get("maxOutputTokens") or max_tokens or DEFAULT_MAX_TOKENS,
        "stream": call.streaming,
    }
    if not result["messages"]:
        raise ConversionError("contents must hold at least one message")
    if system:
        result["system"] = system
    if tools := _tools(body.get("tools")):
        result["tools"] = tools
        if (choice := _tool_choice(body.get("toolConfig"))) is not None:
            result["tool_choice"] = choice
    temperature = config.get("temperature")
    if isinstance(temperature, int | float) and not isinstance(temperature, bool):
        result["temperature"] = min(temperature, 1)  # Gemini allows 2, Messages 1.
    if config.get("topP") is not None:
        result["top_p"] = config["topP"]
    if config.get("stopSequences"):
        result["stop_sequences"] = config["stopSequences"]
    if output := _output_config(config):
        result["output_config"] = output
    # Every call gets one result, directly after it, also when the user interrupted a tool.
    prepared = prepare_claude_request(result, Protocol.MESSAGES)
    for message in prepared["messages"]:  # The Messages API wants results in front of any text.
        message["content"].sort(key=lambda block: block["type"] != "tool_result")
    return prepared


# -- Answer ------------------------------------------------------------------


def _usage(usage: dict[str, Any]) -> dict[str, int]:
    def count(name: str) -> int:
        value = usage.get(name)
        return value if isinstance(value, int) else 0

    cached = count("cache_read_input_tokens")
    prompt = count("input_tokens") + cached + count("cache_creation_input_tokens")
    output = count("output_tokens")
    result = {"promptTokenCount": prompt, "candidatesTokenCount": output, "totalTokenCount": prompt + output}
    if cached:
        result["cachedContentTokenCount"] = cached
    return result


def _call_part(call_id: Any, name: Any, arguments: Any) -> dict[str, Any]:
    return {"functionCall": {"id": call_id, "name": name, "args": arguments if isinstance(arguments, dict) else {}}}


def _answer(model: str, parts: list[dict[str, Any]], reason: str | None = None, usage: Any = None) -> dict[str, Any]:
    candidate: dict[str, Any] = {"content": {"role": "model", "parts": parts}, "index": 0}
    if reason is not None:
        candidate["finishReason"] = reason
    result: dict[str, Any] = {"candidates": [candidate], "modelVersion": model}
    if isinstance(usage, dict):
        result["usageMetadata"] = _usage(usage)
    return result


def _finish_reason(stop_reason: Any) -> str:
    return _FINISH_REASONS.get(stop_reason, "STOP") if isinstance(stop_reason, str) else "STOP"


def gemini_answer(result: dict[str, Any]) -> dict[str, Any]:
    """A complete Messages answer as a Gemini one."""
    parts = []
    for block in dicts(result.get("content")):
        kind = block.get("type")
        if kind == "text" and text_or_empty(block.get("text")).strip():
            parts.append({"text": block["text"]})
        elif kind == "tool_use":
            parts.append(_call_part(block.get("id"), block.get("name"), block.get("input")))
    reason = _finish_reason(result.get("stop_reason"))
    if not parts and reason == "STOP":
        parts = [{"text": NO_ANSWER}]
    return _answer(text_or_empty(result.get("model")), parts, reason, result.get("usage") or {})


def gemini_error(status: int, message: str) -> dict[str, Any]:
    name = _STATUS_NAMES.get(status) or ("INVALID_ARGUMENT" if status < 500 else "INTERNAL")
    return {"error": {"code": status, "message": message, "status": name}}


def error_message(raw: bytes) -> str:
    """The message of a Messages error body."""
    try:
        detail = json.loads(raw)["error"]
        return text_or_empty(detail["message"])
    except (ValueError, KeyError, TypeError, RecursionError):
        return ""


def encode_chunk(value: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n\n"


class GeminiStream:
    """Rewrite the events of a valid Messages stream as Gemini chunks."""

    def __init__(self) -> None:
        self.parser = SSEParser()
        self.model = ""
        self.usage: dict[str, Any] = {}
        self.reason = "STOP"
        #: The open tool call: ID, name, input so far.
        self.calls: dict[Any, tuple[Any, Any, list[str]]] = {}
        self.answered = False

    def feed(self, raw: bytes) -> bytes:
        return b"".join(
            encode_chunk(chunk)
            for event in self.parser.feed(raw)
            if event.data != "[DONE]"
            for chunk in self._chunks(json.loads(event.data))
        )

    def _chunks(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        kind = event["type"]
        if kind == "message_start":
            message = event["message"]
            self.model = text_or_empty(message.get("model"))
            self._count(message.get("usage"))
        elif kind == "content_block_start":
            block = event["content_block"]
            if block.get("type") == "tool_use":
                start = [as_json(block["input"])] if block.get("input") else []
                self.calls[event["index"]] = (block.get("id"), block.get("name"), start)
            elif block.get("type") == "text":
                return self._say(block.get("text"))
        elif kind == "content_block_delta":
            delta = event["delta"]
            if delta.get("type") == "text_delta":
                return self._say(delta.get("text"))
            if delta.get("type") == "thinking_delta" and delta.get("thinking"):
                return [_answer(self.model, [{"text": delta["thinking"], "thought": True}])]
            if delta.get("type") == "input_json_delta" and event["index"] in self.calls:
                self.calls[event["index"]][2].append(text_or_empty(delta.get("partial_json")))
        elif kind == "content_block_stop" and event["index"] in self.calls:
            call_id, name, pieces = self.calls.pop(event["index"])
            self.answered = True
            return [_answer(self.model, [_call_part(call_id, name, _arguments("".join(pieces)))])]
        elif kind == "message_delta":
            self.reason = _finish_reason(event["delta"].get("stop_reason"))
            self._count(event.get("usage"))
        elif kind == "error":
            # A native provider's own report. Without it the client would keep the half answer.
            detail = event.get("error") or {}
            status = 400 if detail.get("type") in _LASTING_ERRORS else 503
            return [gemini_error(status, text_or_empty(detail.get("message")) or "the provider reported an error")]
        elif kind == "message_stop":
            missing = [] if self.answered or self.reason != "STOP" else [{"text": NO_ANSWER}]
            return [_answer(self.model, missing, self.reason, self.usage)]
        return []

    def _say(self, text: Any) -> list[dict[str, Any]]:
        if not isinstance(text, str) or not text:
            return []
        self.answered = self.answered or bool(text.strip())
        return [_answer(self.model, [{"text": text}])]

    def _count(self, usage: Any) -> None:
        if isinstance(usage, dict):
            self.usage.update({name: value for name, value in usage.items() if value is not None})


def _arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (ValueError, RecursionError):
        value = None
    # The tool then reports the mistake to the model.
    return value if isinstance(value, dict) else {"invalid_arguments": raw}
