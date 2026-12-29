"""Tell a model that called a tool that does not exist which tools there are.

The CLIs only repeat the wrong name. A model that learns nothing from that
repeats the call, or gives up its tools for the rest of the conversation.
"""

from __future__ import annotations

from difflib import get_close_matches
from typing import Any

from .core import Protocol
from .json_shapes import dicts

_LONGEST_REFUSAL = 300
_MOST_NAMES = 40
_HINT = "[There is no tool named "


def with_tool_names(refusal: str, called: str, names: list[str]) -> str:
    """A CLI's answer to a call of the unknown tool ``called``, with the real names; other texts stay as they are."""
    # The length and the name tell the refusal from a result of a tool offered earlier.
    if not called or not names or len(refusal) > _LONGEST_REFUSAL or called not in refusal or _HINT in refusal:
        return refusal
    closest = get_close_matches(called, names, n=_MOST_NAMES, cutoff=0)
    return f"{refusal}\n{_HINT}{called}. Tools: {', '.join(closest)}]"


def _tool_names(holder: dict[str, Any]) -> list[str]:
    """The names of the tools in ``holder``, including those in groups."""
    names: list[str] = []
    for tool in dicts(holder.get("tools")):
        if isinstance(tool.get("tools"), list):
            names += _tool_names(tool)
            continue
        function = tool.get("function")
        name = function.get("name") if isinstance(function, dict) else tool.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def name_tools_in_request(body: dict[str, Any], protocol: Protocol) -> bool:
    """Add the names to such answers in ``body`` in place; False when there were none."""
    items = dicts(body.get("input" if protocol == Protocol.RESPONSES else "messages"))
    names = _tool_names(body)
    if protocol == Protocol.RESPONSES:
        for item in items:  # Tools loaded during the conversation.
            names += _tool_names(item)
        calls = [(item.get("call_id"), item.get("name")) for item in items if _is_kind(item, "_call")]
        results = [(item, "call_id", "output") for item in items if _is_kind(item, "_call_output")]
    elif protocol == Protocol.CHAT:
        calls = [
            (call.get("id"), call["function"].get("name"))
            for item in items
            for call in dicts(item.get("tool_calls"))
            if isinstance(call.get("function"), dict)
        ]
        results = [(item, "tool_call_id", "content") for item in items if item.get("role") == "tool"]
    else:
        blocks = [block for item in items for block in dicts(item.get("content"))]
        calls = [(block.get("id"), block.get("name")) for block in blocks if block.get("type") == "tool_use"]
        results = [(block, "tool_use_id", "content") for block in blocks if block.get("type") == "tool_result"]
    known = set(names)
    unknown = {
        call_id: name
        for call_id, name in calls
        if isinstance(call_id, str) and isinstance(name, str) and name not in known
    }
    changed = False
    if unknown:
        for holder, id_field, text_field in results:
            call_id, text = holder.get(id_field), holder.get(text_field)
            if isinstance(call_id, str) and call_id in unknown and isinstance(text, str):
                holder[text_field] = with_tool_names(text, unknown[call_id], names)
                changed = changed or holder[text_field] != text
    return changed


def _is_kind(item: dict[str, Any], ending: str) -> bool:
    kind = item.get("type")
    return isinstance(kind, str) and kind.endswith(ending)
