"""Learn which optional parts of a request a provider refuses, and leave them out.

Every provider supports a different part of the API it copies, and none of them
says which. A CLI repeats its whole conversation in every request, so one part
the provider does not know blocks the session for good. A table of providers
and models would always be behind. This module needs none:

1. When a provider refuses a request as invalid, the same request is sent once
   more with only its essential parts: the text, tools, calls and results.
2. If that is refused too, pictures and grouped tools are left out as a last
   resort. After that the problem lies elsewhere and the error is reported.
3. If it works, later requests put the optional parts back one at a time. A part
   that is refused again stays out for this model; the others are used normally.

Apart from that, tool results are put in the order of their calls
(:mod:`protoverta.tool_order`).

What was left out is written to the retry log. Nothing is remembered on disk,
so a provider that improves is used fully by the next session.
"""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable
from typing import Any
from urllib.request import Request

from .cli_requests import claude_blocks, note_block
from .core import Protocol
from .error_classes import classify, error_detail
from .json_shapes import as_json, dicts, text_or_empty
from .tool_order import order_tool_results

Body = dict[str, Any]

_NOT_ABOUT_THE_REQUEST = frozenset({"auth", "billing", "content_policy", "backend_mismatch", "rate_limit"})
_NOT_SUPPORTED = re.compile(r"support|not allowed|not permitted|unknown|unrecogni[sz]ed|invalid")
_RESULT_FIELD = {Protocol.CHAT: b'"tool_call_id"', Protocol.MESSAGES: b'"tool_use_id"', Protocol.RESPONSES: b'_output"'}
_JSON_ONLY = "Answer with JSON only, following this JSON schema:\n"
_NO_PICTURE = "[A picture or file was left out: this model or provider does not accept it]"


def _drop(body: Body, *names: str) -> None:
    for name in names:
        body.pop(name, None)


def _keep(body: Body, names: frozenset[str]) -> None:
    for name in set(body) - names:
        del body[name]


def _messages(body: Body) -> list[Body]:
    return dicts(body.get("messages"))


def _kind(part: Body, default: str = "") -> str:
    return text_or_empty(part.get("type", default))


def _tools(body: Body) -> list[Body]:
    return dicts(body.get("tools"))


def _blocks(message: Body) -> list[Body]:
    """Content blocks of a message, with those inside its tool results."""
    found = []
    for block in dicts(message.get("content")):
        found += [block, *dicts(block.get("content"))]
    return found


# -- Every protocol ----------------------------------------------------------

_SCHEMA_KEYS = ("type", "description", "enum", "required")


def _simple_schema(schema: Any) -> Body:
    """The part of JSON Schema every tool-calling API understands."""
    if not isinstance(schema, dict):
        return {}
    result = {key: schema[key] for key in _SCHEMA_KEYS if key in schema}
    kinds = result.get("type")
    if isinstance(kinds, list):
        result["type"] = next((kind for kind in kinds if kind != "null"), "string")
    if "const" in schema:
        result["enum"] = [schema["const"]]
    if isinstance(schema.get("properties"), dict):
        result["properties"] = {name: _simple_schema(value) for name, value in schema["properties"].items()}
    if "items" in schema:
        result["items"] = _simple_schema(schema["items"])
    choices = next((schema[key] for key in ("anyOf", "oneOf") if isinstance(schema.get(key), list)), None)
    if choices is not None and "type" not in result:
        options = [_simple_schema(choice) for choice in dicts(choices) if choice.get("type") != "null"]
        if len(options) == 1:
            result = {**options[0], **result}
        elif options:
            result["anyOf"] = options
    return result


def _simple_tool_schemas(body: Body) -> None:
    for tool in _tools(body):
        for holder in (tool, tool.get("function"), *dicts(tool.get("tools"))):
            for key in ("parameters", "input_schema"):
                if isinstance(holder, dict) and isinstance(holder.get(key), dict):
                    holder[key] = {"type": "object", "properties": {}, **_simple_schema(holder[key])}


def _tool_options(body: Body) -> None:
    _drop(body, "parallel_tool_calls")
    choice = body.get("tool_choice")
    if choice == "auto" or isinstance(choice, dict) and choice.get("type") == "auto":
        _drop(body, "tool_choice")
    elif isinstance(choice, dict):
        _drop(choice, "disable_parallel_tool_use")
    for tool in _tools(body):
        for holder in (tool, tool.get("function"), *dicts(tool.get("tools"))):
            if isinstance(holder, dict):
                _drop(holder, "strict")


def _sampling(body: Body) -> None:
    _drop(body, "temperature", "top_p", "top_k", "frequency_penalty", "presence_penalty", "stop", "stop_sequences")


# -- Chat Completions --------------------------------------------------------

_CHAT = frozenset(
    [
        "model",
        "messages",
        "tools",
        "tool_choice",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "stream",
        "stop",
        "response_format",
        "reasoning_effort",
        "reasoning",
        "parallel_tool_calls",
        "stream_options",
        "frequency_penalty",
        "presence_penalty",
    ]
)


def _chat_reasoning(body: Body) -> None:
    _drop(body, "reasoning_effort", "reasoning", "thinking")
    for message in _messages(body):
        _drop(message, "reasoning_content", "reasoning", "reasoning_details")


def _chat_format(body: Body) -> None:
    wanted = body.pop("response_format", None)
    schema = wanted.get("json_schema") if isinstance(wanted, dict) else None
    if isinstance(schema, dict) and isinstance(body.get("messages"), list):
        body["messages"].insert(0, {"role": "system", "content": _JSON_ONLY + as_json(schema.get("schema"))})


def _chat_token_limit(body: Body) -> None:
    if "max_completion_tokens" in body:
        body["max_tokens"] = body.pop("max_completion_tokens")


def _chat_plain_messages(body: Body) -> None:
    """Text as strings, and only the four roles every server knows."""
    for message in _messages(body):
        content = message.get("content")
        if message.get("role") == "developer":
            message["role"] = "system"
        if content is None:
            message["content"] = ""
        elif isinstance(content, list) and all(block.get("type") == "text" for block in dicts(content)):
            message["content"] = "\n".join(text_or_empty(block.get("text")) for block in dicts(content))


def _chat_files(body: Body) -> None:
    for message in _messages(body):
        for block in dicts(message.get("content")):
            if block.get("type") != "text":
                block.clear()
                block.update(note_block(_NO_PICTURE))


# -- Anthropic Messages ------------------------------------------------------

_MESSAGES = frozenset(
    [
        "model",
        "messages",
        "system",
        "tools",
        "tool_choice",
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "stream",
        "stop_sequences",
        "thinking",
        "output_config",
        "cache_control",
        "metadata",
    ]
)
_MESSAGE_TOOL = frozenset(["name", "description", "input_schema", "type", "cache_control", "strict"])
_KNOWN_BLOCKS = frozenset({"text", "image", "document", "tool_use", "tool_result", "thinking", "redacted_thinking"})


def _messages_beta(body: Body) -> None:
    _keep(body, _MESSAGES - {"metadata"})
    for tool in _tools(body):
        if "input_schema" in tool:
            _keep(tool, _MESSAGE_TOOL)


def _messages_cache(body: Body) -> None:
    _drop(body, "cache_control")
    for part in [*_tools(body), *dicts(body.get("system"))]:
        _drop(part, "cache_control")
    for message in _messages(body):
        for block in _blocks(message):
            _drop(block, "cache_control")


def _known_blocks(blocks: list[Any]) -> list[Any]:
    result: list[Any] = []
    for block in blocks:
        if isinstance(block, dict) and _kind(block) not in _KNOWN_BLOCKS:
            result += claude_blocks([block])
            continue
        if isinstance(block, dict):
            _drop(block, "citations", "caller")
            if isinstance(block.get("content"), list):
                block["content"] = _known_blocks(block["content"])
        result.append(block)
    return result


def _messages_unusual_content(body: Body) -> None:
    for message in _messages(body):
        if isinstance(message.get("content"), list) and message["content"]:
            message["content"] = _known_blocks(message["content"]) or [note_block("[Content not available here]")]


def _messages_format(body: Body) -> None:
    config = body.get("output_config")
    wanted = config.pop("format", None) if isinstance(config, dict) else None
    if not isinstance(wanted, dict):
        return
    if not config:
        _drop(body, "output_config")
    rule = note_block(_JSON_ONLY + as_json(wanted.get("schema")))
    system = body.get("system")
    body["system"] = [*(system if isinstance(system, list) else [note_block(system)] if system else []), rule]


def _messages_reasoning(body: Body) -> None:
    _drop(body, "thinking")
    if isinstance(body.get("output_config"), dict):
        _drop(body["output_config"], "effort")
        if not body["output_config"]:
            _drop(body, "output_config")
    for message in _messages(body):
        if isinstance(message.get("content"), list):
            kept = [b for b in message["content"] if not (isinstance(b, dict) and "thinking" in str(b.get("type")))]
            message["content"] = kept or [note_block("[Reasoning only]")]


def _messages_hosted_tools(body: Body) -> None:
    if "tools" in body:
        body["tools"] = [tool for tool in _tools(body) if "input_schema" in tool]
        if not body["tools"]:
            _drop(body, "tools", "tool_choice")


def _messages_files(body: Body) -> None:
    for message in _messages(body):
        for block in _blocks(message):
            if block.get("type") in ("image", "document"):
                block.clear()
                block.update(note_block(_NO_PICTURE))


# -- OpenAI Responses --------------------------------------------------------

_RESPONSES = frozenset(
    [
        "model",
        "input",
        "instructions",
        "tools",
        "tool_choice",
        "max_output_tokens",
        "temperature",
        "top_p",
        "stream",
        "store",
        "parallel_tool_calls",
        "reasoning",
        "text",
        "include",
        "previous_response_id",
        "conversation",
        "prompt",
        "frequency_penalty",
        "presence_penalty",
    ]
)
_ITEM_FIELDS = {
    "message": frozenset({"type", "role", "content"}),
    "function_call": frozenset({"type", "call_id", "name", "arguments", "namespace"}),
    "custom_tool_call": frozenset({"type", "call_id", "name", "input", "namespace"}),
    "function_call_output": frozenset({"type", "call_id", "output"}),
    "custom_tool_call_output": frozenset({"type", "call_id", "output"}),
}
_CLIENT_TOOLS = frozenset({"function", "custom", "namespace"})
_PROVIDER_ITEMS = frozenset({"web_search_call", "image_generation_call", "ghost_snapshot", "file_search_call"})


def _responses_extras(body: Body) -> None:
    _keep(body, _RESPONSES)
    if isinstance(body.get("text"), dict):
        _drop(body["text"], "verbosity")
        if not body["text"]:
            _drop(body, "text")


def _responses_items(body: Body) -> None:
    if not isinstance(body.get("input"), list):
        return
    body["input"] = [i for i in body["input"] if not (isinstance(i, dict) and _kind(i) in _PROVIDER_ITEMS)]
    for item in dicts(body["input"]):
        fields = _ITEM_FIELDS.get(_kind(item, "message"))
        if fields is not None:
            _keep(item, fields)
        for block in dicts(item.get("content")):
            _drop(block, "annotations", "logprobs")


def _responses_reasoning(body: Body) -> None:
    _drop(body, "reasoning", "include")
    if isinstance(body.get("input"), list):
        body["input"] = [i for i in body["input"] if not (isinstance(i, dict) and i.get("type") == "reasoning")]


def _responses_format(body: Body) -> None:
    text = body.get("text")
    wanted = text.pop("format", None) if isinstance(text, dict) else None
    if not text:
        _drop(body, "text")
    if isinstance(wanted, dict) and "schema" in wanted:
        rule = _JSON_ONLY + as_json(wanted["schema"])
        body["instructions"] = "\n\n".join(part for part in (text_or_empty(body.get("instructions")), rule) if part)


def _responses_hosted_tools(body: Body) -> None:
    if "tools" in body:
        body["tools"] = [
            tool for tool in _tools(body) if _kind(tool) in _CLIENT_TOOLS or tool.get("execution") == "client"
        ]
        if not body["tools"]:
            _drop(body, "tools", "tool_choice")


def _responses_files(body: Body) -> None:
    for item in dicts(body.get("input")):
        for block in [*dicts(item.get("content")), *dicts(item.get("output"))]:
            if block.get("type") in ("input_image", "input_file"):
                block.clear()
                block.update({"type": "input_text", "text": _NO_PICTURE})


def _responses_grouped_tools(body: Body) -> None:
    """Plain functions only: loses MCP and freeform tools, which beats losing the session."""
    if "tools" in body:
        body["tools"] = [tool for tool in _tools(body) if tool.get("type") == "function"]
        if not body["tools"]:
            _drop(body, "tools", "tool_choice")


Step = tuple[str, Callable[[Body], None]]

#: Per protocol: what can be left out, in the order it is put back afterwards.
_STEPS: dict[Protocol, tuple[Step, ...]] = {
    Protocol.CHAT: (
        ("extra settings", lambda body: _keep(body, _CHAT)),
        ("usage in streams", lambda body: _drop(body, "stream_options")),
        ("the name of the token limit", _chat_token_limit),
        ("tool options", _tool_options),
        ("reasoning settings", _chat_reasoning),
        ("sampling settings", _sampling),
        ("structured message content", _chat_plain_messages),
        ("detailed tool schemas", _simple_tool_schemas),
        ("enforced JSON output", _chat_format),
    ),
    Protocol.MESSAGES: (
        ("beta features", _messages_beta),
        ("cache hints", _messages_cache),
        ("tool options", _tool_options),
        ("special content blocks", _messages_unusual_content),
        ("reasoning settings", _messages_reasoning),
        ("sampling settings", _sampling),
        ("detailed tool schemas", _simple_tool_schemas),
        ("enforced JSON output", _messages_format),
        ("provider-hosted tools", _messages_hosted_tools),
    ),
    Protocol.RESPONSES: (
        ("extra settings", _responses_extras),
        ("extra fields in the history", _responses_items),
        ("tool options", _tool_options),
        ("reasoning settings", _responses_reasoning),
        ("sampling settings", _sampling),
        ("detailed tool schemas", _simple_tool_schemas),
        ("enforced JSON output", _responses_format),
        ("provider-hosted tools", _responses_hosted_tools),
    ),
}
#: Real content, left out only when the request is refused without all of the above.
_LAST_RESORT: dict[Protocol, tuple[Step, ...]] = {
    Protocol.CHAT: (("pictures and files", _chat_files),),
    Protocol.MESSAGES: (("pictures and files", _messages_files),),
    Protocol.RESPONSES: (
        ("pictures and files", _responses_files),
        ("grouped tools such as MCP servers (API type Chat Completions may keep them)", _responses_grouped_tools),
    ),
}
_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def _reduce(body: Body, steps: tuple[Step, ...], chosen: set[str]) -> tuple[Body, set[str]]:
    """The body without the chosen parts, and which of them it contained."""
    result = copy.deepcopy(body)
    changed = set()
    for name, step in steps:
        if name in chosen:
            before = as_json(result)
            step(result)
            if as_json(result) != before:
                changed.add(name)
    return result, changed


def _token_limit(message: str, body: Body) -> int | None:
    """The largest output limit the provider names, when the request asks for more."""
    asked = next((body[name] for name in _LIMIT_FIELDS if isinstance(body.get(name), int)), None)
    if asked is None or not re.search(r"max\w*[ _]tokens|max\w* output|output tokens", message):
        return None
    numbers = [int(value.replace(",", "")) for value in re.findall(r"\d[\d,]*\d", message)]
    return max((number for number in numbers if 256 <= number < asked), default=None)


class _Learned:
    """What one model of the provider refused so far."""

    def __init__(self) -> None:
        self.refused: set[str] = set()
        #: Left out with the others, and not yet tried again.
        self.unsure: set[str] = set()
        self.token_limit: int | None = None


class RequestAdapter:
    """Shared by all requests to one provider endpoint."""

    def __init__(self, protocol: Protocol | str, log: Callable[[str], None] | None = None) -> None:
        self.protocol = Protocol(protocol)
        self.steps = (*_STEPS[self.protocol], *_LAST_RESORT[self.protocol])
        self.log = log or (lambda message: None)
        self.lock = threading.Lock()
        self.models: dict[str, _Learned] = {}

    def start(self, raw: bytes) -> AdaptedRequest:
        return AdaptedRequest(self, raw)


class AdaptedRequest:
    """One request: ``data`` is what to send now."""

    def __init__(self, adapter: RequestAdapter, raw: bytes) -> None:
        self.adapter = adapter
        self.data = raw
        #: Whether the ``anthropic-beta`` header goes out with this attempt.
        self.beta = True
        self._raw = raw
        self._body: Body | None = None
        self._left_out: set[str] = set()
        self._trial: str | None = None
        self._stage = 0
        self._reason = ""
        if raw.count(_RESULT_FIELD[adapter.protocol]) > 1:
            body = self._decode()
            if body is not None and order_tool_results(body, adapter.protocol):
                self.data = self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        if adapter.models:
            self._apply_what_is_known()

    def apply_to(self, request: Request) -> None:
        """Make a urllib request carry the current attempt."""
        request.data = self.data
        if not self.beta:
            request.remove_header("Anthropic-beta")

    def _decode(self) -> Body | None:
        if self._body is None:
            try:
                body = json.loads(self._raw)
            except (ValueError, RecursionError):
                return None
            self._body = body if isinstance(body, dict) else None
        return self._body

    def _learned(self) -> _Learned:
        """This model's record; the caller holds the lock."""
        return self.adapter.models.setdefault(str((self._body or {}).get("model")), _Learned())

    def _apply_what_is_known(self) -> None:
        body = self._decode()
        if body is None or str(body.get("model")) not in self.adapter.models:
            return
        with self.adapter.lock:
            learned = self._learned()
            left_out = learned.refused | learned.unsure
            unsure = set(learned.unsure)
        for name, _ in self.adapter.steps:
            if name in unsure and _reduce(body, self.adapter.steps, {name})[1]:
                self._trial = name
                left_out.discard(name)
                break
        self._build(left_out)

    def _build(self, left_out: set[str]) -> bool:
        """Prepare the next attempt; False when it would equal the last one."""
        body = self._decode()
        if body is None:
            return False
        reduced, changed = _reduce(body, self.adapter.steps, left_out)
        with self.adapter.lock:
            limit = self._learned().token_limit
        for name in _LIMIT_FIELDS:
            if limit is not None and isinstance(reduced.get(name), int):
                reduced[name] = min(reduced[name], limit)
        beta = self.adapter.protocol != Protocol.MESSAGES or "beta features" not in left_out
        data = json.dumps(reduced, ensure_ascii=False).encode("utf-8", "replace")
        previous = (
            json.dumps(body, ensure_ascii=False).encode("utf-8", "replace") if self.data is self._raw else self.data
        )
        if data == previous and beta == self.beta:
            return False
        self.data, self.beta, self._left_out = data, beta, changed
        return True

    def refused(self, status: int | None, error: object) -> bool:
        """Whether to send ``data`` again now, after the provider refused this attempt.

        ``status`` is None for an error inside a stream that had no output yet.
        """
        kind, detail = error_detail(error)
        message = f"{kind} {detail}".lower()
        if status in (400, 422):
            pass
        elif status == 404:
            if "support" not in message:
                return False  # The model or the address does not exist.
        elif status is not None or not _NOT_SUPPORTED.search(message):
            return False
        body = self._decode()
        error_class = classify(status, error)
        if body is None or error_class in _NOT_ABOUT_THE_REQUEST:
            return False
        if error_class == "model_not_found" and "support" not in message:
            return False
        limit = _token_limit(message, json.loads(self.data))
        if limit is not None:
            with self.adapter.lock:
                self._learned().token_limit = limit
            self.adapter.log(f"adapted: the provider allows at most {limit} output tokens")
            return self._build(self._left_out)
        if error_class == "context_length":
            return False
        self._reason = self._reason or " ".join(detail.split())[:160]
        if self._trial is not None:
            with self.adapter.lock:
                learned = self._learned()
                learned.unsure.discard(self._trial)
                learned.refused.add(self._trial)
                left_out = learned.refused | learned.unsure
            self.adapter.log(f"adapted: the provider does not accept {self._trial}; left out from now on")
            self._trial = None
            if self._build(left_out):
                return True
        names = [name for name, _ in self.adapter.steps]
        first = len(_STEPS[self.adapter.protocol])
        for stage in range(first, len(names) + 1):
            if self._stage < stage:
                self._stage = stage
                if self._build(set(names[:stage])):
                    return True
        return False

    def accepted(self) -> None:
        """The provider answered this attempt."""
        with self.adapter.lock:
            if self._stage:
                learned = self._learned()
                new = self._left_out - learned.refused
                learned.unsure |= new
            elif self._trial is not None:
                self._learned().unsure.discard(self._trial)
                return
            else:
                return
        if new:
            parts = ", ".join(name for name, _ in self.adapter.steps if name in new)
            self.adapter.log(
                f"adapted: the provider refused a request ({self._reason}); it accepted it without {parts}"
            )
