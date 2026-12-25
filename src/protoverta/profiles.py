"""Explicit client compatibility policies layered above strict wire conversion."""

from __future__ import annotations

import copy
from typing import Any

from .core import ConversionError, Protocol
from .formats import decode_output_format


def _blank_assistant_message(item: dict[str, Any]) -> bool:
    """Recognize only validated, whitespace-only Codex text placeholders."""
    if (
        item.get("type", "message") != "message"
        or item.get("role") != "assistant"
        or set(item) - {"type", "id", "status", "role", "content"}
        or item.get("status") not in (None, "completed")
    ):
        return False
    content = item.get("content")
    if isinstance(content, str):
        return not content.strip()
    return isinstance(content, list) and all(
        isinstance(block, dict)
        and block.get("type") in ("input_text", "output_text")
        and not (set(block) - {"type", "text", "annotations", "logprobs"})
        and isinstance(block.get("text"), str)
        and not block["text"].strip()
        and block.get("annotations") in (None, [])
        and block.get("logprobs") in (None, [])
        for block in content
    )


def _portable_effort(effort: Any) -> Any:
    """Clamp a CLI-only effort level to the nearest one every protocol defines.

    The user picks these inside the running CLI, where a rejected request
    would only repeat until they guess the reason.
    """
    return {"minimal": "low", "xhigh": "high", "max": "high"}.get(effort, effort) if isinstance(effort, str) else effort


def prepare_claude_request(body: dict[str, Any]) -> dict[str, Any]:
    """Opt-in text/function policy, never a silent thinking/feature downgrade.

    Cache hints and client telemetry are deliberately not forwarded across
    providers. Structural tool-result errors become explicitly labelled text.
    Thinking blocks in resumed history are signed for the model that wrote them,
    so they are left out, as in any other cross-model replay.
    The launcher must disable thinking and experimental features before sending.
    """
    result = copy.deepcopy(body)
    if "metadata" in result:
        if not isinstance(result["metadata"], dict):
            raise ConversionError("Claude metadata must be an object")
        result.pop("metadata")
    if "thinking" in result and result.pop("thinking") != {"type": "disabled"}:
        raise ConversionError("Claude cross-protocol gateway requires thinking disabled")

    def strip_cache(value: Any) -> None:
        if not isinstance(value, dict) or "cache_control" not in value:
            return
        hint = value.pop("cache_control")
        if (
            not isinstance(hint, dict)
            or hint.get("type") != "ephemeral"
            or set(hint) - {"type", "ttl"}
            or hint.get("ttl", "5m") not in ("5m", "1h")
        ):
            raise ConversionError("unsupported Claude cache hint")

    def content(blocks: Any) -> None:
        if not isinstance(blocks, list):
            return
        for block in blocks:
            strip_cache(block)
            if isinstance(block, dict) and block.get("type") == "tool_result":
                content(block.get("content"))
                if block.get("is_error") is True:
                    value = block.get("content", "")
                    prefix = "[Tool execution error]\n"
                    if isinstance(value, str):
                        block["content"] = prefix + value
                    elif isinstance(value, list):
                        block["content"] = [{"type": "text", "text": prefix}, *value]
                    block.pop("is_error")

    content(result.get("system"))
    messages = result.get("messages")
    if isinstance(messages, list):
        result["messages"] = [message for message in map(_without_thinking, messages) if message is not None]
        for message in result["messages"]:
            strip_cache(message)
            if isinstance(message, dict):
                content(message.get("content"))
    if isinstance(result.get("output_config"), dict) and "effort" in result["output_config"]:
        result["output_config"]["effort"] = _portable_effort(result["output_config"]["effort"])
    for tool in result.get("tools", []) if isinstance(result.get("tools"), list) else []:
        strip_cache(tool)
        if isinstance(tool, dict):
            for key in ("strict", "defer_loading"):
                if tool.get(key) is False:
                    tool.pop(key)
    return result


def _without_thinking(message: Any) -> Any:
    """The message minus its thinking blocks; None when nothing else was in it."""
    if (
        not isinstance(message, dict)
        or message.get("role") != "assistant"
        or not isinstance(message.get("content"), list)
    ):
        return message
    kept = [
        block
        for block in message["content"]
        if not (isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking"))
    ]
    if len(kept) == len(message["content"]):
        return message
    return {**message, "content": kept} if kept else None


def _opaque_reasoning(item: Any, public_reasoning: bool) -> bool:
    """Reasoning state only its own provider can read, such as encrypted content."""
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return False
    return not public_reasoning or item.get("encrypted_content") is not None or item.get("summary") not in (None, [])


_CALLS = frozenset({"function_call", "custom_tool_call"})
_RESULTS = frozenset({"function_call_output", "custom_tool_call_output"})


def _labelled(content: Any, label: str = "") -> list[Any]:
    """Text blocks between ``<system-reminder>`` tags, the form Claude Code itself falls back to."""
    blocks = [{"type": "input_text", "text": content}] if isinstance(content, str) else list(content)
    opening = f"<system-reminder>\n{label}:" if label else "<system-reminder>"
    return [{"type": "input_text", "text": opening}, *blocks, {"type": "input_text", "text": "</system-reminder>"}]


def _reminder(item: dict[str, Any]) -> dict[str, Any]:
    """Later instructions as labelled user text."""
    content = item.get("content")
    if not isinstance(content, str | list):
        return {**item, "role": "user"}  # The strict decoder reports the invalid content.
    return {**item, "role": "user", "content": _labelled(content)}


def _portable_history(entries: list[Any]) -> list[Any]:
    """Codex history items in an order and shape the other protocols accept.

    Codex adds notes of its own, such as the current goal, as a tool output that
    answers no call; they become labelled user text. A message that arrived
    while tool calls were running follows their results, because Chat and
    Messages require the results right after the calls.
    """
    answered = {item.get("call_id") for item in entries if isinstance(item, dict) and item.get("type") in _RESULTS} - {
        None
    }
    history: list[Any] = []
    waiting: list[Any] = []
    open_calls: set[Any] = set()
    for item in entries:
        if isinstance(item, dict):
            kind = item.get("type", "message")
            output = item.get("output")
            if (
                kind == "function_call_output"
                and item.get("call_id") is None
                and isinstance(item.get("name"), str)
                and isinstance(output, str | list)
            ):
                label = ".".join(part for part in (item.get("namespace"), item["name"]) if isinstance(part, str))
                item = {"type": "message", "role": "user", "content": _labelled(output, label)}
                kind = "message"
            if kind in _CALLS and item.get("call_id") in answered:
                open_calls.add(item["call_id"])
            elif kind in _RESULTS:
                open_calls.discard(item.get("call_id"))
            elif kind == "message" and item.get("role") != "assistant" and open_calls:
                waiting.append(item)
                continue
        history.append(item)
        if not open_calls:
            history += waiting
            waiting = []
    return history + waiting


def _place_instructions(entries: list[Any], mid_system: bool) -> list[Any]:
    """Keep every instruction usable in a Messages conversation.

    Messages holds system text only before the first turn. Codex adds developer
    text later as well (after compacting, or when the model or permissions
    change) and repeats it in every following request, so refusing it would end
    the session. Such text stays where it is as labelled user text. Models listed
    as accepting mid-conversation system text get that role where it is allowed.
    """

    def instruction(item: Any) -> bool:
        return isinstance(item, dict) and item.get("role") in ("system", "developer")

    placed: list[Any] = []
    started = False
    for index, item in enumerate(entries):
        if not instruction(item):
            started = started or isinstance(item, dict)
            placed.append(item)
            continue
        before = next((entry for entry in reversed(entries[:index]) if not instruction(entry)), None)
        after = next((entry for entry in entries[index + 1 :] if not instruction(entry)), None)
        allowed = (
            mid_system
            and isinstance(before, dict)
            and (before.get("role") == "user" or before.get("type") in _RESULTS)
            and (
                after is None
                or isinstance(after, dict)
                and (after.get("role") == "assistant" or after.get("type") in _CALLS)
            )
        )
        placed.append({**item, "role": "system"} if allowed or not started else _reminder(item))
    return placed


def _drop_image_detail(entries: list[Any]) -> None:
    """Remove the resolution hint Codex adds to every picture; Messages has none."""
    for item in entries:
        for blocks in (item.get("content"), item.get("output")) if isinstance(item, dict) else ():
            for block in blocks if isinstance(blocks, list) else ():
                if isinstance(block, dict) and block.get("type") == "input_image":
                    block.pop("detail", None)


def prepare_codex_request(
    body: dict[str, Any],
    target: Protocol,
    *,
    default_max_output_tokens: int | None = None,
    messages_mid_system: bool = False,
    public_reasoning: bool = False,
) -> dict[str, Any]:
    """Adapt Codex's stateless text/function subset under an opt-in policy.

    Cache hints and client telemetry have no cross-provider equivalent. Hidden
    reasoning state is not replayed. Summary generation must be disabled by the
    launcher. Namespace flattening is a separate gateway policy; hosted tools
    remain errors in the strict converter.
    """
    result = copy.deepcopy(body)
    if isinstance(result.get("input"), list):
        kept = [item for item in result["input"] if not _opaque_reasoning(item, public_reasoning)]
        result["input"] = _portable_history(kept)
    if target == Protocol.CHAT and isinstance(result.get("input"), list):
        # Codex may replay a whitespace-only assistant placeholder between a
        # function call and its result. Chat cannot represent this ordering.
        # This explicit client profile omits only those validated placeholders;
        # meaningful text, annotations and unknown features still fail strictly.
        inputs: list[Any] = []
        after_call = False
        for item in result["input"]:
            if isinstance(item, dict):
                if after_call and _blank_assistant_message(item):
                    continue
                if item.get("type") == "function_call":
                    after_call = True
                elif item.get("role") != "assistant":
                    after_call = False
            inputs.append(item)
        result["input"] = inputs
    if "client_metadata" in result:
        if not isinstance(result["client_metadata"], dict):
            raise ConversionError("Codex client_metadata must be an object")
        result.pop("client_metadata")
    if "prompt_cache_key" in result:
        if not isinstance(result["prompt_cache_key"], str):
            raise ConversionError("Codex prompt_cache_key must be a string")
        result.pop("prompt_cache_key")
    include = result.pop("include", [])
    if not isinstance(include, list) or any(
        value not in ("reasoning.encrypted_content", "message.output_text.logprobs") for value in include
    ):
        raise ConversionError("Codex profile only permits the encrypted reasoning include hint")
    if "message.output_text.logprobs" in include:
        result["include"] = ["message.output_text.logprobs"]
    if "reasoning" in result:
        reasoning = result["reasoning"]
        if not isinstance(reasoning, dict) or set(reasoning) - {"effort", "summary"}:
            raise ConversionError("unsupported Codex reasoning settings")
        if reasoning.get("summary") not in (None, "none"):
            raise ConversionError("Codex gateway requires model_reasoning_summary='none'")
        reasoning.pop("summary", None)
        if "effort" in reasoning:
            reasoning["effort"] = _portable_effort(reasoning["effort"])
        if not reasoning:
            result.pop("reasoning")
    if result.get("text") == {"format": {"type": "text"}}:
        result.pop("text")
    elif "text" in result:
        decode_output_format(result, Protocol.RESPONSES)
    for tool in result.get("tools", []) if isinstance(result.get("tools"), list) else []:
        if isinstance(tool, dict) and (tool.get("type") == "namespace" or "tools" in tool):
            raise ConversionError(
                "Codex gateway cannot translate namespaced tools without namespace_tools='flatten'; enable mapping for synchronous function tools or use native Responses"
            )
    if target == Protocol.MESSAGES:
        if "max_output_tokens" not in result and default_max_output_tokens is not None:
            result["max_output_tokens"] = default_max_output_tokens
        entries = result.get("input")
        if isinstance(entries, str):
            entries = [{"role": "user", "content": entries}]
            result["input"] = entries
        if isinstance(entries, list):
            _drop_image_detail(entries)
            if "instructions" in result:
                entries.insert(0, {"role": "system", "content": result.pop("instructions")})
            result["input"] = _place_instructions(entries, messages_mid_system)
    return result
