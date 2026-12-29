"""Make requests from Claude Code and Codex usable by another provider.

A CLI repeats its whole conversation in every request. One item the target
protocol cannot carry would therefore not fail once: it would block the
conversation for good. This happens after switching providers (search results,
picture generation, citations), after a model produced a broken tool call, and
after a CLI update that adds a field.

The rules here apply only to the CLI profiles. Hints that do not change the
answer are left out. Content with no counterpart becomes text, or is left out
when the visible conversation already contains its result. A request that needs
state only its own provider holds is still refused, because leaving that out
would silently lose part of the conversation.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import deque
from typing import Any

from .core import ConversionError, Protocol, _arguments
from .documents import decode_pdf
from .errors import UnsupportedFeatureError
from .formats import _portable_schema
from .images import decode_image
from .json_shapes import as_json, dicts, text_or_empty
from .tool_order import order_tool_results

_EFFORTS = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
    "ultra": "high",
}
_NO_RESULT = "[No result was recorded for this call.]"
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NOT_IN_NAME = re.compile(r"[^A-Za-z0-9_-]")


def _fields(value: dict[str, Any], *names: str) -> dict[str, Any]:
    return {name: value[name] for name in names if name in value}


def portable_effort(effort: Any) -> str | None:
    """The nearest effort level every protocol defines; None leaves it to the provider."""
    return _EFFORTS.get(effort) if isinstance(effort, str) else None


def _base64(data: Any) -> Any:
    """The same data without the line breaks and with the padding that providers insist on."""
    if not isinstance(data, str):
        return data
    data = "".join(data.split()).rstrip("=")
    return data + "=" * (-len(data) % 4)


def _data_url(value: Any) -> Any:
    if not isinstance(value, str) or not value.startswith("data:"):
        return value
    header, separator, data = value.partition(",")
    return header.replace("data:image/jpg;", "data:image/jpeg;") + separator + _base64(data)


def _readable(block: dict[str, Any], source: str) -> bool:
    """Whether the picture or PDF can be sent; a damaged one would block the conversation for good."""
    try:
        if block["type"] in ("image", "input_image"):
            decode_image(block, source)
        else:
            decode_pdf(block, source)
    except ConversionError:
        return False
    return True


def valid_arguments(value: Any) -> str:
    """Tool input as a JSON object, also when a model once wrote something else.

    The CLI has already told the model about the broken call. Providers refuse
    the history unless the input parses, so the original text is kept inside.
    """
    raw = value if isinstance(value, str) else as_json({} if value is None else value)
    if not raw.strip():
        return "{}"
    try:
        return _arguments(raw, "arguments")
    except ConversionError:
        return as_json({"invalid_arguments": raw})


def scrub_unicode(raw: bytes) -> bytes:
    """Replace half emoji, which JavaScript leaves when it cuts text, in a JSON body."""
    value = json.loads(raw)
    return json.dumps(value, ensure_ascii=False).encode("utf-8", "replace")


class _CallIds:
    """Unique, portable call IDs, paired in order with their results.

    The same history always gets the same IDs, so provider prompt caches stay
    valid from one request to the next.
    """

    def __init__(self, target: Protocol) -> None:
        # Chat servers accept their own ID formats, and some models rely on them.
        self.any_format = target == Protocol.CHAT
        self.used: set[str] = set()
        self.waiting: dict[str, deque[str]] = {}
        self.abandoned: set[str] = set()
        self.turns: dict[str, int] = {}
        self.turn = 0

    def next_turn(self) -> None:
        """Calls after this user message belong to another answer of the model."""
        self.turn += 1

    def call(self, value: Any) -> str:
        original = value if isinstance(value, str) else ""
        base = original
        if not base or not self.any_format and not _ID.fullmatch(base):
            base = "call_" + hashlib.sha256(original.encode("utf-8", "replace")).hexdigest()[:24]
        call_id, count = base, 1
        while call_id in self.used:
            count += 1
            call_id = f"{base[:56]}_{count}"
        self.used.add(call_id)
        if self.turns.get(original) != self.turn:
            # An interrupted call must not take the result of a later one with its ID.
            self.abandoned.update(self.waiting.pop(original, ()))
        self.turns[original] = self.turn
        self.waiting.setdefault(original, deque()).append(call_id)
        return call_id

    def result(self, value: Any) -> str | None:
        """The call this result answers; None when there is no such open call."""
        waiting = self.waiting.get(value if isinstance(value, str) else "")
        return waiting.popleft() if waiting else None

    def unanswered(self) -> set[str]:
        return self.abandoned.union(*self.waiting.values())


def conversation_call_ids(*bodies: dict[str, Any]) -> set[str]:
    """Every call ID in these requests, whatever their protocol."""
    found: set[str] = set()
    for body in bodies:
        for item in dicts(body.get("messages")) + dicts(body.get("input")):
            for part in [item, *dicts(item.get("content")), *dicts(item.get("tool_calls"))]:
                found.update(part[key] for key in ("id", "call_id") if isinstance(part.get(key), str))
    return found


# -- Codex -------------------------------------------------------------------

_CODEX_FIELDS = frozenset(
    {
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
        "frequency_penalty",
        "presence_penalty",
        "top_logprobs",
        "include",
    }
)
#: Fields that refer to a conversation or prompt stored by one provider.
_CODEX_STATE = ("previous_response_id", "conversation", "prompt")
_FUNCTION = ("type", "name", "description", "parameters", "strict")
_LEFT_OUT = frozenset({"web_search_call", "image_generation_call", "ghost_snapshot", "other", "additional_tools"})


def _codex_content(value: Any, target: Protocol) -> Any:
    if not isinstance(value, list):
        return value
    blocks: list[dict[str, Any]] = []
    for block in dicts(value):
        kind = block.get("type")
        if kind in ("input_text", "output_text", "text"):
            blocks.append({"type": "input_text" if kind == "text" else kind, "text": text_or_empty(block.get("text"))})
        elif kind == "refusal":
            blocks.append({"type": "output_text", "text": text_or_empty(block.get("refusal"))})
        elif kind == "input_image" and _readable(
            image := {"type": kind, "image_url": _data_url(block.get("image_url"))}, "responses"
        ):
            detailed = {**image, **_fields(block, "detail")}
            blocks.append(detailed if _readable(detailed, "responses") else image)
        elif kind == "input_file" and _readable(
            file := {"type": kind, "file_data": _data_url(block.get("file_data"))}, "responses"
        ):
            name = {} if target == Protocol.MESSAGES else _fields(block, "filename")
            blocks.append({**file, **name} if _readable({**file, **name}, "responses") else file)
        elif kind not in ("encrypted_content", "reasoning_text", "summary_text"):
            blocks.append({"type": "input_text", "text": f"[{kind} content is not available on this connection]"})
    return blocks


def _codex_function(tool: dict[str, Any], *, nested: bool = False) -> dict[str, Any]:
    result = _fields(tool, *_FUNCTION)
    result["description"] = text_or_empty(tool.get("description"))
    if not isinstance(result.get("parameters"), dict):
        result["parameters"] = {"type": "object", "properties": {}}
    if nested or result.get("strict") is None:
        result.pop("strict", None)
    return result


def _codex_tools(value: Any, *, custom: bool, search: bool) -> list[dict[str, Any]]:
    """The callable tools; hosted ones run at their own provider only."""
    tools: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for tool in dicts(value):
        kind, name = text_or_empty(tool.get("type")), text_or_empty(tool.get("name"))
        if (kind, name) in seen:
            continue
        seen.add((kind, name))
        if kind == "function":
            tools.append(_codex_function(tool))
        elif kind == "namespace":
            children = [
                _codex_function(child, nested=True) if not search else child
                for child in dicts(tool.get("tools"))
                if search or child.get("type") == "function"
            ]
            if children:
                tools.append({**_fields(tool, "type", "name"), "description": text_or_empty(tool.get("description"))})
                tools[-1]["tools"] = children
        elif kind == "custom" and custom or kind == "tool_search" and search:
            tools.append(tool)
    return tools


def _codex_call(item: dict[str, Any], call_id: str, *, custom: bool) -> dict[str, Any]:
    kind = item["type"]
    if kind == "custom_tool_call" and custom:
        return {**_fields(item, "type", "name", "input"), "call_id": call_id}
    name, arguments = item.get("name"), item.get("arguments")
    if kind == "custom_tool_call":
        arguments = {"input": item.get("input")}
    elif kind == "local_shell_call":
        name, arguments = "local_shell", item.get("action")
    elif kind == "tool_search_call":
        name = "tool_search"
    call = {
        "type": "function_call",
        "call_id": call_id,
        "name": _NOT_IN_NAME.sub("_", text_or_empty(name).strip()) or "unknown_tool",
        "arguments": valid_arguments(arguments),
    }
    if isinstance(item.get("namespace"), str) and item["namespace"]:
        call["namespace"] = _NOT_IN_NAME.sub("_", item["namespace"])
    return call


def _codex_output(item: dict[str, Any], target: Protocol) -> Any:
    if item["type"] == "tool_search_output":
        return as_json(item.get("tools"))
    output = _codex_content(item.get("output"), target)
    return output if isinstance(output, str | list) else as_json(output)


def _agent_message(item: dict[str, Any], target: Protocol) -> dict[str, Any]:
    author = text_or_empty(item.get("author")) or "another agent"
    blocks = _codex_content(item.get("content"), target)
    label = {"type": "input_text", "text": f"[Message from {author}]"}
    return {"type": "message", "role": "user", "content": [label, *(blocks if isinstance(blocks, list) else [])]}


def portable_codex_item(item: dict[str, Any]) -> dict[str, Any]:
    """The item in a form every Responses server reads.

    Kinds of calls that only some servers know become function calls, and tool
    input that a model wrote as broken JSON becomes valid.
    """
    kind = item.get("type")
    call_id = item.get("call_id") or item.get("id")
    if kind == "agent_message":
        return _agent_message(item, Protocol.RESPONSES)
    if kind == "function_call":
        return {**item, "arguments": valid_arguments(item.get("arguments"))}
    if not isinstance(call_id, str):
        return item
    if kind in ("custom_tool_call", "local_shell_call", "tool_search_call"):
        return _codex_call(item, call_id, custom=False)
    if kind in ("custom_tool_call_output", "local_shell_call_output", "tool_search_output"):
        return {"type": "function_call_output", "call_id": call_id, "output": _codex_output(item, Protocol.RESPONSES)}
    return item


def _codex_items(value: list[Any], target: Protocol, *, custom: bool, search: bool) -> list[Any]:
    calls = {"function_call", "custom_tool_call", "local_shell_call"}
    results = {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}
    if not search:
        calls.add("tool_search_call")
        results.add("tool_search_output")
    ids = _CallIds(target)
    items: list[Any] = []
    for item in value:
        if not isinstance(item, dict):
            items.append(item)  # The strict decoder reports it.
            continue
        kind = item.get("type", "message")
        if not isinstance(kind, str):
            raise ConversionError("input.type must be a string")
        if kind == "message":
            if item.get("role") == "user":
                ids.next_turn()
            items.append(
                {"type": "message", "role": item.get("role"), "content": _codex_content(item.get("content"), target)}
            )
        elif kind in calls:
            items.append(_codex_call(item, ids.call(item.get("call_id") or item.get("id")), custom=custom))
        elif kind in results and item.get("call_id") is not None:
            output = _codex_output(item, target)
            call_id = ids.result(item["call_id"])
            if call_id is not None:
                name = kind if kind == "custom_tool_call_output" and custom else "function_call_output"
                items.append({"type": name, "call_id": call_id, "output": output})
            else:
                blocks = [{"type": "input_text", "text": output}] if isinstance(output, str) else output
                label = {"type": "input_text", "text": "[Result of an earlier tool call]"}
                items.append({"type": "message", "role": "user", "content": [label, *blocks]})
        elif kind == "agent_message":
            items.append(_agent_message(item, target))
        elif kind in ("compaction", "compaction_summary", "context_compaction"):
            raise UnsupportedFeatureError("compaction")
        elif kind not in _LEFT_OUT:
            items.append(item)
    unanswered = ids.unanswered()
    completed: list[Any] = []
    for item in items:
        completed.append(item)
        if isinstance(item, dict) and str(item.get("type")).endswith("_call") and item.get("call_id") in unanswered:
            kind = "custom_tool_call_output" if item["type"] == "custom_tool_call" else "function_call_output"
            completed.append({"type": kind, "call_id": item["call_id"], "output": _NO_RESULT})
    return completed


def clean_codex_request(body: dict[str, Any], target: Protocol, *, search: bool = False) -> dict[str, Any]:
    """Codex's request with only what Chat and Messages providers understand.

    ``search`` keeps client-side tool search for the gateway's own mapping.
    """
    for field in _CODEX_STATE:
        if body.get(field) is not None:
            raise ConversionError(f"{field} refers to state stored by another provider; start a new session")
    result = copy.deepcopy({key: value for key, value in body.items() if key in _CODEX_FIELDS})
    # Freeform tools have a counterpart only in complete Chat answers.
    custom = target == Protocol.CHAT and body.get("stream") is not True
    items = result.get("input")
    if "tools" in result or isinstance(items, list):
        offered = dicts(result.get("tools"))
        for item in dicts(items):
            if item.get("type") == "additional_tools":
                offered += dicts(item.get("tools"))
        tools = _codex_tools(offered, custom=custom, search=search)
        if tools or "tools" in result:
            result["tools"] = tools
    if isinstance(items, list):
        result["input"] = _codex_items(items, target, custom=custom, search=search)
        order_tool_results(result, Protocol.RESPONSES)
    choice = result.get("tool_choice")
    names = [tool.get("name") for tool in dicts(result.get("tools"))]
    if isinstance(choice, dict) and choice.get("namespace") is None and choice.get("name") not in names:
        result["tool_choice"] = "auto"
    if not result.get("tools"):
        result.pop("tool_choice", None)
        result.pop("parallel_tool_calls", None)
    reasoning = result.pop("reasoning", None)
    effort = portable_effort(reasoning.get("effort")) if isinstance(reasoning, dict) else None
    if effort is not None:
        result["reasoning"] = {"effort": effort}
    text = result.pop("text", None)
    if isinstance(text, dict) and isinstance(text.get("format"), dict) and text["format"].get("type") != "text":
        result["text"] = {"format": text["format"]}
    include = result.pop("include", None)
    if isinstance(include, list) and "message.output_text.logprobs" in include:
        result["include"] = ["message.output_text.logprobs"]
    return result


# -- Claude Code -------------------------------------------------------------

_CLAUDE_FIELDS = (
    "model",
    "system",
    "messages",
    "tools",
    "tool_choice",
    "max_tokens",
    "temperature",
    "top_p",
    "stream",
    "output_config",
    "stop_sequences",
)
_ERROR_PREFIX = "[Tool execution error]\n"


def note_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _document(block: dict[str, Any]) -> list[dict[str, Any]]:
    """A PDF as a PDF; text documents as text."""
    raw = block.get("source")
    source: dict[str, Any] = raw if isinstance(raw, dict) else {}
    title = text_or_empty(block.get("title"))
    kind = source.get("type")
    pdf = {"type": "document", "source": {**_fields(source, "type", "media_type"), "data": _base64(source.get("data"))}}
    if _readable(pdf, "messages"):
        return [pdf]
    if kind == "text":
        text = text_or_empty(source.get("data"))
    elif kind == "content":
        content = source.get("content")
        if not isinstance(content, str):
            return ([note_block(title)] if title else []) + claude_blocks(content)
        text = content
    else:
        return [note_block(f"[Document {title} is not available on this connection]".replace("  ", " "))]
    return [note_block(f"{title}\n{text}" if title else text)]


def claude_blocks(value: Any) -> list[dict[str, Any]]:
    """Content blocks without calls, thinking or anything only Anthropic can read."""
    if isinstance(value, str):
        return [note_block(value)]
    blocks: list[dict[str, Any]] = []
    for block in dicts(value):
        kind = block.get("type")
        if kind == "text":
            blocks.append(note_block(text_or_empty(block.get("text"))))
        elif kind == "image":
            raw = block.get("source")
            source = _fields(raw if isinstance(raw, dict) else {}, "type", "media_type", "data", "url")
            if source.get("type") == "base64":
                source["data"] = _base64(source.get("data"))
            if source.get("media_type") == "image/jpg":
                source["media_type"] = "image/jpeg"
            image = {"type": "image", "source": source}
            if _readable(image, "messages"):
                blocks.append(image)
            else:
                blocks.append(note_block("[Picture is not available on this connection]"))
        elif kind == "document":
            blocks += _document(block)
        elif kind == "search_result":
            heading = " - ".join(
                part for part in (text_or_empty(block.get("title")), text_or_empty(block.get("source"))) if part
            )
            blocks += [note_block(heading), *claude_blocks(block.get("content"))]
        elif kind == "tool_reference":
            blocks.append(note_block(f"The tool {text_or_empty(block.get('tool_name'))} is available."))
        elif kind == "compaction" and block.get("content"):
            blocks += claude_blocks(block["content"])
    return blocks


def _tool_result(block: dict[str, Any], call_id: str) -> dict[str, Any]:
    value = block.get("content")
    content: Any = value if isinstance(value, str) else claude_blocks(value) or ""
    if block.get("is_error") is True:
        content = _ERROR_PREFIX + content if isinstance(content, str) else [note_block(_ERROR_PREFIX), *content]
    return {"type": "tool_result", "tool_use_id": call_id, "content": content}


def _claude_messages(value: list[Any], target: Protocol) -> list[Any]:
    ids = _CallIds(target)
    messages: list[Any] = []
    for message in value:
        if not isinstance(message, dict):
            messages.append(message)  # The strict decoder reports it.
            continue
        if message.get("role") == "user":
            ids.next_turn()
        content = message.get("content")
        if not isinstance(content, list):
            messages.append(_fields(message, "role", "content"))
            continue
        blocks: list[dict[str, Any]] = []
        for block in dicts(content):
            kind = block.get("type")
            if kind == "tool_use" and message.get("role") == "assistant":
                arguments = json.loads(valid_arguments(block.get("input")))
                name = text_or_empty(block.get("name")) or "unknown_tool"
                blocks.append({"type": kind, "id": ids.call(block.get("id")), "name": name, "input": arguments})
            elif kind == "tool_result":
                call_id = ids.result(block.get("tool_use_id"))
                result = _tool_result(block, call_id or "")
                if call_id is not None:
                    blocks.append(result)
                else:
                    blocks += [
                        note_block("[Result of an earlier tool call]"),
                        *claude_blocks(result["content"] or None),
                    ]
            else:
                blocks += claude_blocks([block])
        if blocks or not content:
            messages.append({"role": message.get("role"), "content": blocks})
    return _answer_open_calls(messages, ids.unanswered())


def _answer_open_calls(messages: list[Any], unanswered: set[str]) -> list[Any]:
    """Give every call a result; providers refuse a history where one is missing."""
    completed: list[Any] = []
    missing: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role") if isinstance(message, dict) else None
        if missing and role == "user":
            content = message.get("content")
            message = {"role": "user", "content": missing + _content_list(content)}
            missing = []
        elif missing and role == "system":
            completed.append({"role": "user", "content": missing})
            missing = []
        completed.append(message)
        if role == "assistant":
            missing += [
                {"type": "tool_result", "tool_use_id": block["id"], "content": _NO_RESULT}
                for block in dicts(message.get("content"))
                if block.get("type") == "tool_use" and block["id"] in unanswered
            ]
    return [*completed, {"role": "user", "content": missing}] if missing else completed


def _content_list(content: Any) -> list[Any]:
    return content if isinstance(content, list) else [note_block(text_or_empty(content))]


def _claude_tools(value: Any) -> list[dict[str, Any]]:
    tools = []
    for tool in dicts(value):
        if not isinstance(tool.get("input_schema"), dict):
            raise ConversionError(
                f"{text_or_empty(tool.get('name')) or 'this tool'} runs on Anthropic's servers and is not available on this connection"
            )
        result = _fields(tool, "name", "input_schema")
        result["description"] = text_or_empty(tool.get("description"))
        if tool.get("strict") is True and _is_portable(tool["input_schema"]):
            result["strict"] = True
        tools.append(result)
    return tools


def _is_portable(schema: Any) -> bool:
    try:
        _portable_schema(schema)
    except ConversionError:
        return False
    return True


def prepare_claude_request(body: dict[str, Any], target: Protocol = Protocol.CHAT) -> dict[str, Any]:
    """Claude Code's request with only what other providers understand."""
    result = copy.deepcopy(_fields(body, *_CLAUDE_FIELDS))
    system = result.get("system")
    if isinstance(system, list):
        result["system"] = claude_blocks(system)
    if isinstance(result.get("messages"), list):
        result["messages"] = _claude_messages(result["messages"], target)
        order_tool_results(result, Protocol.MESSAGES)
    if "tools" in result:
        result["tools"] = _claude_tools(result["tools"])
    config = result.pop("output_config", None)
    if isinstance(config, dict):
        effort = portable_effort(config.get("effort"))
        kept: dict[str, Any] = {"effort": effort} if effort else {}
        wanted = config.get("format")
        if isinstance(wanted, dict) and wanted.get("type") == "json_schema":
            if _is_portable(wanted.get("schema")):
                kept["format"] = _fields(wanted, "type", "schema")
            else:
                # Providers differ in the schema features they enforce, so ask in words.
                rule = note_block(
                    f"Answer with JSON only, following this JSON schema:\n{as_json(wanted.get('schema'))}"
                )
                result["system"] = [*(_content_list(result["system"]) if result.get("system") else []), rule]
        if kept:
            result["output_config"] = kept
    stops = result.pop("stop_sequences", None)
    # Responses has no such setting; Chat accepts up to four.
    if target != Protocol.RESPONSES and isinstance(stops, list):
        stops = [stop for stop in stops if isinstance(stop, str) and stop][:4]
        if stops:
            result["stop_sequences"] = stops
    return result
