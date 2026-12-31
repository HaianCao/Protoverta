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
   that is refused again, while the request works without it, stays out for this
   model; the others are used normally. New pictures are always tried once,
   because a single picture may be too large or damaged.

A provider may also fail, instead of refusing, on every request with a picture:
the part that reads pictures is down while the rest works. After two such
failures the request is sent without its pictures. If that works, they are left
out for ten minutes and then tried again.

An output limit the provider finds too high is lowered: for good when it names
its maximum, for one request when only the conversation leaves less room.

Apart from that, tool results are put in the order of their calls
(:mod:`protoverta.tool_order`).

What was left out is written to the retry log. Nothing is remembered on disk,
so a provider that improves is used fully by the next session.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from typing import Any
from urllib.request import Request

from .cli_requests import claude_blocks, note_block, portable_codex_item
from .core import Protocol
from .error_classes import (
    LIMIT_FIELDS,
    SMALLEST_OUTPUT,
    asked_output,
    classify,
    error_detail,
    other_apis,
    output_room,
)
from .json_shapes import as_json, dicts, text_or_empty
from .profiles import codex_note
from .tool_order import order_tool_results
from .unknown_tools import name_tools_in_request

Body = dict[str, Any]

_NOT_ABOUT_THE_REQUEST = frozenset({"auth", "billing", "content_policy", "backend_mismatch", "rate_limit"})
_NOT_SUPPORTED = re.compile(r"support|not allowed|not permitted|unknown|unrecogni[sz]ed|invalid")
_REFUSES = r"unsupported|unknown|unrecogni[sz]ed|unexpected|not (?:supported|allowed|permitted)"
_REFUSES_STORE = re.compile(rf"(?:{_REFUSES})[^.]{{0,40}}\bstore\b|\bstore\b[^.]{{0,40}}(?:{_REFUSES})")
#: A provider that is short of capacity says so; its failures have nothing to do with pictures.
_BUSY = re.compile(r"overload|capacity|busy|too many|rate.?limit|high (?:demand|load|traffic)|slots|queue")
_FAILURES = frozenset({"server", "overloaded", "unknown"})
_FAILURES_WITH_FILES = 2
_FILES_REST_SECONDS = 600.0
#: The smallest ``budget_tokens`` the Messages API takes.
_SMALLEST_THINKING = 1024
_RESULT_FIELD = {Protocol.CHAT: b'"tool_call_id"', Protocol.MESSAGES: b'"tool_use_id"', Protocol.RESPONSES: b'_output"'}
_JSON_ONLY = "Answer with JSON only, following this JSON schema:\n"
_NO_PICTURE = (
    "[A picture or file was left out: this model or provider cannot read it. "
    "Opening it again will not help; tell the user if the task needs it.]"
)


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
_MOST_REFERENCES = 200


class _Definitions:
    """Resolves the local ``$ref`` pointers of one tool schema."""

    def __init__(self, root: Any) -> None:
        self.root = root
        self.open = {"#"}
        self.left = _MOST_REFERENCES  # Definitions that use each other can grow without end.

    def find(self, pointer: str) -> Any:
        target = self.root
        for step in pointer.removeprefix("#/").split("/"):
            step = step.replace("~1", "/").replace("~0", "~")
            if isinstance(target, list) and step.isdecimal() and int(step) < len(target):
                target = target[int(step)]
            else:
                target = target.get(step) if isinstance(target, dict) else None
        return target


def _joined(first: Body, second: Body) -> Body:
    """One schema that asks for what both ask for."""
    result = {**first, **second}
    if "properties" in first and "properties" in second:
        result["properties"] = {**first["properties"], **second["properties"]}
    if isinstance(first.get("required"), list) and isinstance(second.get("required"), list):
        result["required"] = [
            *first["required"],
            *(name for name in second["required"] if name not in first["required"]),
        ]
    return result


def _simple_schema(schema: Any, definitions: _Definitions) -> Body:
    """The part of JSON Schema every tool-calling API understands."""
    if not isinstance(schema, dict):
        return {}
    result = {key: schema[key] for key in _SCHEMA_KEYS if key in schema}
    pointer = schema.get("$ref")
    if isinstance(pointer, str) and (pointer == "#" or pointer.startswith("#/")):
        if pointer in definitions.open or not definitions.left:
            return {"type": "object", **result}
        definitions.left -= 1
        definitions.open.add(pointer)
        result = {**_simple_schema(definitions.find(pointer), definitions), **result}
        definitions.open.remove(pointer)
    kinds = result.get("type")
    if isinstance(kinds, list):
        result["type"] = next((kind for kind in kinds if kind != "null"), "string")
        if isinstance(result.get("enum"), list):  # Without the null type, null is no choice either.
            result["enum"] = [choice for choice in result["enum"] if choice is not None]
            if not result["enum"]:
                del result["enum"]
    if "const" in schema:
        result["enum"] = [schema["const"]]
    if isinstance(schema.get("properties"), dict):
        result["properties"] = {
            name: _simple_schema(value, definitions) for name, value in schema["properties"].items()
        }
    if "items" in schema:
        result["items"] = _simple_schema(schema["items"], definitions)
    for part in dicts(schema.get("allOf")):
        result = _joined(_simple_schema(part, definitions), result)
    choices = next((schema[key] for key in ("anyOf", "oneOf") if isinstance(schema.get(key), list)), None)
    if choices is not None and "type" not in result:
        options = [_simple_schema(choice, definitions) for choice in dicts(choices) if choice.get("type") != "null"]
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
                    schema = _simple_schema(holder[key], _Definitions(holder[key]))
                    holder[key] = {"type": "object", "properties": {}, **schema}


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
        if isinstance(block, dict) and _kind(block) == "text" and not text_or_empty(block.get("text")).strip():
            continue  # Some models write blank text before a call, which strict servers refuse.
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
        if message.get("role") == "system":  # Only some models take one inside the conversation.
            message["role"] = "user"
        content = message.get("content")
        if isinstance(content, str) and not content.strip():
            content = [note_block(content)]
        if isinstance(content, list) and content:
            message["content"] = _known_blocks(content) or [note_block("[Content not available here]")]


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
    items = [i for i in body["input"] if not (isinstance(i, dict) and _kind(i) in _PROVIDER_ITEMS)]
    body["input"] = [(codex_note(i) or i) if isinstance(i, dict) else i for i in items]
    for item in dicts(body["input"]):
        fields = _ITEM_FIELDS.get(_kind(item, "message"))
        if fields is not None:
            _keep(item, fields)
        for block in dicts(item.get("content")):
            _drop(block, "annotations", "logprobs")


def _responses_plain_items(body: Body) -> None:
    if isinstance(body.get("input"), list):
        body["input"] = [portable_codex_item(item) if isinstance(item, dict) else item for item in body["input"]]


def _responses_earlier_reasoning(body: Body) -> None:
    if isinstance(body.get("input"), list):
        body["input"] = [i for i in body["input"] if not (isinstance(i, dict) and i.get("type") == "reasoning")]


def _responses_reasoning(body: Body) -> None:
    _drop(body, "reasoning", "include")
    _responses_earlier_reasoning(body)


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


def _responses_grouped_tools(body: Body) -> None:
    """Plain functions only: loses MCP and freeform tools, which beats losing the session."""
    if "tools" in body:
        body["tools"] = [tool for tool in _tools(body) if tool.get("type") == "function"]
        if not body["tools"]:
            _drop(body, "tools", "tool_choice")


# -- Pictures and files ------------------------------------------------------

_FILES = "pictures and files"
_FILE_KINDS = {
    Protocol.CHAT: frozenset({"image_url", "input_audio", "file", "video_url"}),
    Protocol.MESSAGES: frozenset({"image", "document"}),
    Protocol.RESPONSES: frozenset({"input_image", "input_file"}),
}


def _files(body: Body, protocol: Protocol) -> Iterator[tuple[str, Body]]:
    """Every picture or file block with a digest of its content."""
    for entry in dicts(body.get("input")) if protocol == Protocol.RESPONSES else _messages(body):
        for block in [*_blocks(entry), *dicts(entry.get("output"))]:
            if _kind(block) in _FILE_KINDS[protocol]:
                content = {key: value for key, value in block.items() if key != "cache_control"}
                yield hashlib.sha256(as_json(content).encode("utf-8", "replace")).hexdigest(), block


def _leave_out_files(body: Body, protocol: Protocol, kept: frozenset[str]) -> None:
    kind = "input_text" if protocol == Protocol.RESPONSES else "text"
    for digest, block in list(_files(body, protocol)):
        if digest not in kept:
            block.clear()
            block.update({"type": kind, "text": _NO_PICTURE})


# -- Call IDs ----------------------------------------------------------------

#: The IDs that strict servers of each API accept; some Chat servers want exactly nine characters.
_CALL_ID = {
    Protocol.CHAT: re.compile(r"[A-Za-z0-9]{9}"),
    Protocol.MESSAGES: re.compile(r"[A-Za-z0-9_-]{1,64}"),
    Protocol.RESPONSES: re.compile(r"[A-Za-z0-9_-]{1,64}"),
}


def _call_id_fields(body: Body, protocol: Protocol) -> Iterator[tuple[Body, str, bool]]:
    """Each place with a call ID, in order, and whether it is the call itself."""
    if protocol == Protocol.RESPONSES:
        for item in dicts(body.get("input")):
            if "call_id" in item:
                yield item, "call_id", not _kind(item).endswith("_output")
        return
    for message in _messages(body):
        if protocol == Protocol.CHAT:
            for call in dicts(message.get("tool_calls")):
                yield call, "id", True
            if message.get("role") == "tool":
                yield message, "tool_call_id", False
            continue
        for block in _blocks(message):
            if _kind(block) == "tool_use":
                yield block, "id", True
            elif _kind(block) == "tool_result":
                yield block, "tool_use_id", False


def _plain_call_ids(body: Body, protocol: Protocol) -> None:
    """Replace unusual or repeated call IDs; a history from another provider may hold them.

    The same history always gets the same IDs, so prompt caches stay valid.
    """
    accepted = _CALL_ID[protocol]
    used: set[str] = set()
    waiting: dict[str, deque[str]] = {}
    for holder, field, is_call in _call_id_fields(body, protocol):
        original = holder.get(field)
        if not isinstance(original, str):
            continue
        if is_call:
            call_id, count = original, 0
            while call_id in used or not accepted.fullmatch(call_id):
                call_id = hashlib.sha256(f"{count} {original}".encode("utf-8", "replace")).hexdigest()[:9]
                count += 1
            used.add(call_id)
            waiting.setdefault(original, deque()).append(call_id)
            holder[field] = call_id
        elif waiting.get(original):
            holder[field] = waiting[original].popleft()


Step = tuple[str, Callable[[Body], None]]

_IDS = "call IDs of another provider"
_HISTORY_FIELDS = "extra fields in the history"
_EARLIER_REASONING = "earlier reasoning"
#: What only the provider that wrote it can read.
_OWNED = frozenset({_HISTORY_FIELDS, _EARLIER_REASONING})
#: Per protocol: what can be left out, in the order it is put back afterwards.
_STEPS: dict[Protocol, tuple[Step, ...]] = {
    Protocol.CHAT: (
        ("extra settings", lambda body: _keep(body, _CHAT)),
        (_IDS, lambda body: _plain_call_ids(body, Protocol.CHAT)),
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
        (_IDS, lambda body: _plain_call_ids(body, Protocol.MESSAGES)),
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
        (_HISTORY_FIELDS, _responses_items),
        (_EARLIER_REASONING, _responses_earlier_reasoning),
        ("special or broken tool calls in the history", _responses_plain_items),
        (_IDS, lambda body: _plain_call_ids(body, Protocol.RESPONSES)),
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
    Protocol.CHAT: ((_FILES, lambda body: _leave_out_files(body, Protocol.CHAT, frozenset())),),
    Protocol.MESSAGES: ((_FILES, lambda body: _leave_out_files(body, Protocol.MESSAGES, frozenset())),),
    Protocol.RESPONSES: (
        (_FILES, lambda body: _leave_out_files(body, Protocol.RESPONSES, frozenset())),
        ("grouped tools such as MCP servers (API type Chat Completions may keep them)", _responses_grouped_tools),
    ),
}


def _reduce(body: Body, steps: tuple[Step, ...], chosen: set[str]) -> tuple[Body, set[str]]:
    """The body without the chosen parts, and which of them it contained."""
    result = copy.deepcopy(body)
    changed = set()
    for name, step in steps:
        if name in chosen:
            before = copy.deepcopy(result)  # Texts and pictures are shared, not copied.
            step(result)
            if result != before:
                changed.add(name)
    return result, changed


def _token_limit(message: str, body: Body) -> int | None:
    """The largest output limit the provider names, when the request asks for more."""
    asked = asked_output(body)
    if asked is None or not re.search(r"max\w*[ _]tokens|max\w* output|output tokens", message):
        return None
    numbers = [int(value.replace(",", "")) for value in re.findall(r"\d[\d,]*\d", message)]
    return max((number for number in numbers if 256 <= number < asked), default=None)


def _fit_thinking(body: Body, limit: int) -> None:
    """Keep the thinking budget of a Messages request below its output limit, as the API requires."""
    thinking = body.get("thinking")
    budget = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
    if isinstance(budget, int) and budget >= limit:
        if limit // 2 < _SMALLEST_THINKING:
            _drop(body, "thinking")
        else:
            body["thinking"] = {**body["thinking"], "budget_tokens": limit // 2}


class _Learned:
    """What one model of the provider refused so far."""

    def __init__(self) -> None:
        self.refused: set[str] = set()
        #: Left out with the others, and not yet tried again.
        self.unsure: set[str] = set()
        self.token_limit: int | None = None
        #: ``store: false`` asks the provider to keep nothing, so it is left out only when the
        #: provider names it: such a provider does not know the setting.
        self.no_store = False
        #: Digests of pictures and files that worked, and of those that did not.
        self.good_files: set[str] = set()
        self.bad_files: set[str] = set()
        #: Digests of those the provider failed on, and when to try them again.
        self.resting_files: dict[str, float] = {}

    def __bool__(self) -> bool:
        return bool(self.refused or self.unsure or self.token_limit is not None or self.no_store or self.resting_files)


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
        #: The request as the client sent it, and as the current attempt has it.
        self._body: Body | None = None
        self._sent: Body | None = None
        self._left_out: set[str] = set()
        #: The part this request puts back, and the one refused when put back.
        self._trial: str | None = None
        self._suspect: str | None = None
        self._kept_files: frozenset[str] = frozenset()
        self._stage = 0
        #: The output limit that fits beside this conversation.
        self._room: int | None = None
        self._reason = ""
        #: How often the provider said that a part of the history is not its own.
        self._mismatches = 0
        #: Failures while the request had pictures, and the pictures now left out to see if they are why.
        self._failures = 0
        self._resting: set[str] = set()
        self._kept_before: frozenset[str] = frozenset()
        self._left_out_before: set[str] = set()
        if _RESULT_FIELD[adapter.protocol] in raw:
            body = self._decode()
            if body is not None and (
                order_tool_results(body, adapter.protocol) | name_tools_in_request(body, adapter.protocol)
            ):
                self.data = self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        if any(adapter.models.values()):
            self._apply_what_is_known()

    def apply_to(self, request: Request) -> None:
        """Make a urllib request carry the current attempt."""
        request.data = self.data
        if not self.beta:
            request.remove_header("Anthropic-beta")

    @property
    def asked_output(self) -> int | None:
        """The output limit of the current attempt; the launchers' relay reads it."""
        body = self._sent or self._decode()
        return None if body is None else asked_output(body)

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

    def _file_digests(self) -> set[str]:
        return {digest for digest, _ in _files(self._body or {}, self.adapter.protocol)}

    def _apply_what_is_known(self) -> None:
        body = self._decode()
        if body is None or not self.adapter.models.get(str(body.get("model"))):
            return
        with self.adapter.lock:
            learned = self._learned()
            left_out = learned.refused | learned.unsure
            unsure = learned.unsure - {_FILES}
            good, bad = frozenset(learned.good_files), frozenset(learned.bad_files)
            now = time.monotonic()
            resting = {digest for digest, until in learned.resting_files.items() if until > now}
            learned.resting_files = {digest: learned.resting_files[digest] for digest in resting}
        if _FILES in left_out:
            self._kept_files = good
            new = self._file_digests() - good - bad
            if new:
                self._trial = _FILES
                self._kept_files = good | new
        if resting:
            kept = self._kept_files if _FILES in left_out else frozenset(self._file_digests())
            self._kept_files = kept - resting
            left_out.add(_FILES)
        if self._trial is None:
            for name, _ in self.adapter.steps:
                if name in unsure and _reduce(body, self.adapter.steps, {name})[1]:
                    self._trial = name
                    left_out.discard(name)
                    break
        self._build(left_out)

    def _steps(self) -> tuple[Step, ...]:
        """The steps, with the pictures this attempt keeps."""
        protocol, kept = self.adapter.protocol, self._kept_files
        if not kept:
            return self.adapter.steps
        return tuple(
            (name, (lambda body: _leave_out_files(body, protocol, kept)) if name == _FILES else step)
            for name, step in self.adapter.steps
        )

    def _build(self, left_out: set[str]) -> bool:
        """Prepare the next attempt; False when it would equal the last one."""
        body = self._decode()
        if body is None:
            return False
        try:
            reduced, changed = _reduce(body, self._steps(), left_out)
        except RecursionError:
            return False  # Nested too deeply to be copied.
        with self.adapter.lock:
            limits = [limit for limit in (self._learned().token_limit, self._room) if limit is not None]
            if self._learned().no_store:
                _drop(reduced, "store")
        for name in LIMIT_FIELDS:
            if limits and isinstance(reduced.get(name), int):
                reduced[name] = min(reduced[name], *limits)
                _fit_thinking(reduced, reduced[name])
        beta = self.adapter.protocol != Protocol.MESSAGES or "beta features" not in left_out
        if reduced == (self._sent or body) and beta == self.beta:
            return False
        self.data = json.dumps(reduced, ensure_ascii=False).encode("utf-8", "replace")
        self._sent, self.beta, self._left_out = reduced, beta, changed
        return True

    def _lower_output_limit(self, message: str) -> bool | None:
        """Whether to send again with a lower limit; None when the message is about something else."""
        body = self._sent or self._body or {}
        room = output_room(message, asked_output(body))
        if room is not None:
            if room < SMALLEST_OUTPUT or self._room is not None:
                return False  # The conversation has to be shortened, which only the CLI can do.
            self._room = room - room // 50  # Some providers only estimate the prompt.
            self.adapter.log(f"adapted: this conversation leaves room for {self._room} output tokens")
            return self._build(self._left_out)
        limit = _token_limit(message, body)
        if limit is None:
            return None
        with self.adapter.lock:
            self._learned().token_limit = limit
        self.adapter.log(f"adapted: the provider allows at most {limit} output tokens")
        return self._build(self._left_out)

    def refused(self, status: int | None, error: object) -> bool:
        """Whether to send ``data`` again now, after the provider refused this attempt.

        ``status`` is None for an error inside a stream that had no output yet.
        """
        kind, detail = error_detail(error)
        message = f"{kind} {detail}".lower()
        failed = (status is None or status >= 500) and classify(status, error) in _FAILURES
        if failed and self._fails_on_files(detail.lower()):
            return True
        if classify(status, error) == "backend_mismatch":
            return self._without_owned_parts()
        if status in (400, 415, 422):
            pass
        elif status == 404:
            if "support" not in message:
                return False  # The model or the address does not exist.
        elif status is not None or not _NOT_SUPPORTED.search(message):
            return False
        error_class = classify(status, error)
        if self._decode() is None or error_class in _NOT_ABOUT_THE_REQUEST:
            return False
        if other_apis(status, error, self.adapter.protocol.value):
            return False
        if error_class == "model_not_found" and "support" not in message:
            return False
        lowered = self._lower_output_limit(message)
        if lowered is not None:
            return lowered
        if error_class == "context_length":
            return False
        if self._refuses_store(message):
            return self._build(self._left_out)
        self._reason = self._reason or " ".join(detail.split())[:160]
        return self._without_the_trial() or self._without_more()

    def _without_owned_parts(self) -> bool:
        """Leave out what another provider wrote, unless a repeated request may reach the right server."""
        self._mismatches += 1
        if self._trial in _OWNED:
            return self._without_the_trial()
        return self._mismatches > 1 and self._build(self._left_out | _OWNED)

    def _fails_on_files(self, detail: str) -> bool:
        """Whether to send again without the pictures the provider may be failing on.

        ``detail`` excludes the error's type: the Messages API calls every 503 ``overloaded_error``.
        """
        if self._resting:  # It fails without them too, so they go back in.
            self._resting = set()
            self._kept_files = self._kept_before
            self._build(self._left_out_before)
            return False
        if self._failures >= _FAILURES_WITH_FILES or _BUSY.search(detail) or self._decode() is None:
            return False
        sent = {digest for digest, _ in _files(self._sent or self._body or {}, self.adapter.protocol)}
        if not sent:
            return False
        self._failures += 1
        if self._failures < _FAILURES_WITH_FILES:
            return False
        self._kept_before, self._left_out_before = self._kept_files, set(self._left_out)
        self._kept_files = frozenset()
        self._resting = sent
        return self._build(self._left_out | {_FILES})

    def _refuses_store(self, message: str) -> bool:
        """Whether the provider does not know the ``store`` setting this attempt carried."""
        if "store" not in (self._sent or self._body or {}) or not _REFUSES_STORE.search(message):
            return False
        with self.adapter.lock:
            self._learned().no_store = True
        self.adapter.log("adapted: the provider does not accept the store setting; left out from now on")
        return True

    def _without_the_trial(self) -> bool:
        """Leave out the part that was put back, if there was one."""
        if self._trial is None:
            return False
        self._suspect, self._trial = self._trial, None
        with self.adapter.lock:
            learned = self._learned()
            left_out = learned.refused | learned.unsure | {self._suspect}
            self._kept_files = frozenset(learned.good_files)
        return self._build(left_out)

    def _without_more(self) -> bool:
        """Leave out all optional parts, then real content too."""
        self._suspect = None  # The request fails without it as well.
        names = [name for name, _ in self.adapter.steps]
        with self.adapter.lock:
            refused = set(self._learned().refused)
        for stage in range(len(_STEPS[self.adapter.protocol]), len(names) + 1):
            if self._stage < stage:
                self._stage = stage
                self._kept_files = frozenset()
                if self._build(refused | set(names[:stage])):
                    return True
        return False

    def accepted(self) -> None:
        """The provider answered this attempt."""
        new: set[str] = set()
        if self._resting:
            until = time.monotonic() + _FILES_REST_SECONDS
            with self.adapter.lock:
                self._learned().resting_files.update(dict.fromkeys(self._resting, until))
            self.adapter.log("adapted: the provider fails on pictures and files at the moment; left out for 10 minutes")
        with self.adapter.lock:
            if self._suspect is not None:
                learned = self._learned()
                self._refuse(learned, self._suspect)
                self.adapter.log(f"adapted: the provider does not accept {self._suspect}; left out from now on")
            elif self._stage:
                learned = self._learned()
                new = self._left_out - learned.refused
                last = self.adapter.steps[self._stage - 1][0]
                if self._stage > len(_STEPS[self.adapter.protocol]):
                    # It was refused without the optional parts, so they were not the cause.
                    self._refuse(learned, last)
                    new = {last}
                else:
                    learned.unsure |= new
            elif self._mismatches and self._left_out & _OWNED:
                new = self._left_out & _OWNED - self._learned().unsure
                self._learned().unsure |= new
                self._reason = "part of the history belongs to another provider"
            elif self._trial == _FILES:
                self._learned().good_files |= self._kept_files
            elif self._trial is not None:
                self._learned().unsure.discard(self._trial)
        if new:
            parts = ", ".join(name for name, _ in self.adapter.steps if name in new)
            self.adapter.log(
                f"adapted: the provider refused a request ({self._reason}); it accepted it without {parts}"
            )

    def _refuse(self, learned: _Learned, name: str) -> None:
        learned.unsure.discard(name)
        learned.refused.add(name)
        if name == _FILES:
            learned.bad_files |= self._file_digests() - learned.good_files
