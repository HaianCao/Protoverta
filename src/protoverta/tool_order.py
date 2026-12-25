"""Tool results in the order of the calls they answer.

A CLI runs parallel tools at once and lists their results as they finish. The
IDs still match, but many models never see the IDs and go by position: they take
the content of one file for that of another, without any error. The order carries
no meaning for the other models, so restoring it is safe for all.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .core import Protocol

_OUTPUTS = frozenset({"function_call_output", "custom_tool_call_output", "local_shell_call_output"})

#: One result: the list that holds it, its place there, and the call it answers.
_Place = tuple[list[Any], int, Any]


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _results(items: list[Any], index: int, protocol: Protocol) -> list[_Place]:
    """The results that the entry at ``index`` holds."""
    item = items[index]
    if not isinstance(item, dict):
        return []
    if protocol == Protocol.CHAT:
        return [(items, index, item.get("tool_call_id"))] if item.get("role") == "tool" else []
    if protocol == Protocol.RESPONSES:
        return [(items, index, item.get("call_id"))] if item.get("type") in _OUTPUTS else []
    content = item.get("content")
    if item.get("role") != "user" or not isinstance(content, list):
        return []
    return [
        (content, place, block.get("tool_use_id"))
        for place, block in enumerate(content)
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def _calls(item: Any, protocol: Protocol) -> list[Any]:
    if not isinstance(item, dict):
        return []
    if protocol == Protocol.CHAT:
        return [call.get("id") for call in _dicts(item.get("tool_calls"))]
    if protocol == Protocol.RESPONSES:
        return [item.get("call_id")] if str(item.get("type")).endswith("_call") else []
    return [block.get("id") for block in _dicts(item.get("content")) if block.get("type") == "tool_use"]


def _runs(items: list[Any], protocol: Protocol) -> Iterator[tuple[list[_Place], dict[Any, int]]]:
    """Each unbroken run of results, with the positions of the calls before it."""
    order: dict[Any, int] = {}
    count = 0
    run: list[_Place] = []
    for index, item in enumerate(items):
        found = _results(items, index, protocol)
        if found:
            run += found
            continue
        if run:
            yield run, order
            run = []
        for call_id in _calls(item, protocol):
            if isinstance(call_id, str):
                order[call_id] = count
                count += 1
    if run:
        yield run, order


def order_tool_results(body: dict[str, Any], protocol: Protocol | str) -> bool:
    """Sort the results in ``body`` in place; False when nothing had to move."""
    protocol = Protocol(protocol)
    items = body.get("input" if protocol == Protocol.RESPONSES else "messages")
    changed = False
    for run, order in _runs(items if isinstance(items, list) else [], protocol):
        positions = [order.get(call_id, -1) if isinstance(call_id, str) else -1 for *_, call_id in run]
        if -1 in positions or positions == sorted(positions):
            continue
        entries = [holder[place] for holder, place, _ in run]
        ranked = sorted(zip(positions, range(len(run)), strict=True))
        for (holder, place, _), (_, source) in zip(run, ranked, strict=True):
            holder[place] = entries[source]
        changed = True
    return changed
