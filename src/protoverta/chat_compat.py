"""Harmless wire deviations of OpenAI-compatible Chat servers.

Many servers implement Chat Completions almost, but not exactly, like OpenAI.
The deviations normalized here lose no information: an explicit ``null`` or
empty value says the same as an omitted field, and a tool call is a tool call
whatever ``finish_reason`` claims. Everything that carries data the portable
model cannot represent still reaches the strict decoders and is rejected there.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

_CONTENT_FIELDS = frozenset({"role", "content", "tool_calls"})


def is_empty(value: Any) -> bool:
    """Whether a JSON value carries no data (``null``, ``false``, ``""``, ``[]`` or ``{}``)."""
    return value is None or value is False or value == "" or value == [] or value == {}


def drop_empty_fields(message: dict[str, Any]) -> dict[str, Any]:
    """Drop empty optional fields some servers always emit (``audio``, ``name``, ...)."""
    return {key: value for key, value in message.items() if key in _CONTENT_FIELDS or not is_empty(value)}


def call_arguments(value: Any) -> Any:
    """A call without parameters is ``{}``; some servers send nothing instead."""
    return "{}" if value is None or isinstance(value, str) and not value.strip() else value


def finish_reason(reason: Any, *, has_calls: bool, has_output: bool) -> Any:
    """Make ``stop``/``tool_calls`` agree with the output that was actually produced.

    Servers disagree on the reason for a turn that calls tools, notably when
    the tool was forced. An empty turn claiming ``tool_calls`` has lost its
    call, so that contradiction is left for the caller to reject.
    """
    if reason == "stop" and has_calls:
        return "tool_calls"
    if reason == "tool_calls" and not has_calls and has_output:
        return "stop"
    return reason


class ToolDeltas:
    """Normalize the ``tool_calls`` entries of consecutive Chat stream chunks.

    Continuation chunks may repeat ``id``, ``type`` or ``name`` as ``null`` or
    ``""``. Some servers omit ``index``, or send every parallel call as index 0,
    and some of them omit ``id`` as well.
    """

    def __init__(self) -> None:
        #: Position of the call each upstream index currently refers to.
        self._position: dict[int, int] = {}
        self._ids: dict[int, str] = {}
        #: The name of each call, and the pieces of its input.
        self._names: dict[int, str] = {}
        self._input: dict[int, list[str]] = {}
        self._latest: int | None = None

    def _resolve(self, index: Any, call_id: Any, starts_call: bool) -> Any:
        if index is None:
            known = [position for position, value in self._ids.items() if value == call_id]
            if known:
                return known[0]
            if not starts_call and self._latest is not None:
                return self._latest
            following = self._next()
            self._position.setdefault(following, following)  # Later chunks may name it.
            return following
        if type(index) is not int or index < 0:
            return index  # The strict decoder reports it.
        position = self._position.get(index)
        if position is None:
            position = index if index not in self._ids and index not in self._names else self._next()
        elif starts_call and (call_id is None or self._ids.get(position) not in (None, call_id)):
            position = self._next()
        self._position[index] = position
        return position

    def _next(self) -> int:
        return max((*self._ids, *self._names), default=-1) + 1

    def _is_another(self, index: Any, name: str) -> bool:
        """Whether a named call without an ID is a new one and not the rest of the call before it."""
        position = self._latest if index is None else self._position.get(index) if type(index) is int else None
        known = None if position is None else self._names.get(position)
        if position is None or known is None:
            return False
        given = "".join(self._input.get(position, ()))
        if not given.strip():
            return index is None and name != known
        try:
            json.loads(given)
        except (ValueError, RecursionError):
            return False
        return True

    def normalize(self, partial: dict[str, Any]) -> dict[str, Any]:
        result = {key: value for key, value in partial.items() if not (key in {"id", "type"} and is_empty(value))}
        function = result.get("function")
        if isinstance(function, dict):
            result["function"] = {
                key: value
                for key, value in function.items()
                if not (value is None or key == "name" and is_empty(value))
            }
        elif function is None:
            result.pop("function", None)
        call_id = result.get("id")
        function = result.get("function")
        function = function if isinstance(function, dict) else {}
        name, given = function.get("name"), function.get("arguments")
        index = result.get("index")
        starts_call = "name" in function and (
            call_id is not None or isinstance(name, str) and self._is_another(index, name)
        )
        position = self._resolve(index, call_id, starts_call)
        result["index"] = position
        if type(position) is int:
            self._latest = position
            if isinstance(call_id, str):
                self._ids.setdefault(position, call_id)
            if isinstance(name, str):
                self._names.setdefault(position, name)
            if given is not None and given != "":
                self._input.setdefault(position, []).append(given if isinstance(given, str) else json.dumps(given))
        return result


def message_delta(message: Any) -> dict[str, Any]:
    """A whole message in place of a delta; its calls are separate, whatever they lack."""
    if not isinstance(message, dict):
        return {}
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return message
    numbered = [{**call, "index": index} for index, call in enumerate(calls) if isinstance(call, dict)]
    return {**message, "tool_calls": numbered}


def carries_output(delta: dict[str, Any], *, ignore: Iterable[str] = ("role",)) -> bool:
    """Whether a stream delta still holds content (used after a choice finished)."""
    skipped = set(ignore)
    return any(key not in skipped and not is_empty(value) for key, value in delta.items())
