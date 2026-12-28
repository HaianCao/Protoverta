"""Complete an answer stream that stays in the client's own API.

A provider that copies an API often leaves out a field nobody reads. The coding
CLIs still check for it: Codex treats a finished answer without a response ID or
a token total as a lost connection and asks for the same answer again, up to
nine times. :class:`AnswerCompleter` adds what they require and keeps every
other event as it is.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .core import Protocol
from .half_characters import HalfCharacters
from .json_shapes import dicts
from .sse import SSEEvent

_USAGE_DETAILS = {"input_tokens_details": "cached_tokens", "output_tokens_details": "reasoning_tokens"}
_FINISHED = {"response.completed": "completed", "response.incomplete": "incomplete"}


def _count(value: object) -> int | None:
    """A token count; some servers write whole numbers as ``5.0``."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**63 else None


def _complete_usage(usage: object) -> dict[str, Any] | None:
    """Token usage with every field Codex requires; None when the basic counts are unknown."""
    if not isinstance(usage, dict):
        return None
    inputs, outputs = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    if inputs is None or outputs is None:
        return None
    total = _count(usage.get("total_tokens"))
    result = {
        **usage,
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs if total is None else total,
    }
    for name, field in _USAGE_DETAILS.items():
        details = result.get(name)
        if isinstance(details, dict):
            result[name] = {**details, field: _count(details.get(field)) or 0}
        else:
            result.pop(name, None)
    return result


class AnswerCompleter:
    """Pass the events of one stream through :meth:`feed`, which returns those to send."""

    def __init__(self, protocol: Protocol | str) -> None:
        self.protocol = Protocol(protocol)
        self._halves = HalfCharacters()
        self._response_id = ""
        self._items_finished = False
        self._open_blocks: list[object] = []

    def feed(self, event: SSEEvent) -> list[SSEEvent]:
        if self.protocol == Protocol.CHAT:
            return [event]
        try:
            body = json.loads(event.data)
        except (ValueError, RecursionError):
            return [event]
        if not isinstance(body, dict):
            return [event]
        changed = False
        if self._halves.concerns(event.data):
            received, body = body, self._halves.mend(body)
            changed = body != received
        named = event.event != "message"
        if not isinstance(body.get("type"), str) and named:
            changed = True
            body["type"] = event.event
        kind = body.get("type")
        if not isinstance(kind, str) or not kind.isprintable() or not kind:
            return [event]
        if self.protocol == Protocol.MESSAGES:
            before = self._messages(kind, body)
        else:
            before = self._responses(kind, body)
            if kind in _FINISHED:
                changed = self._complete_response(kind, body) or changed
        if changed:
            event = SSEEvent(event.event if named else kind, json.dumps(body, ensure_ascii=False), event.id)
        elif not named:
            event = SSEEvent(kind, event.data, event.id)  # The SDK of Claude Code skips unnamed events.
        return [*before, event]

    def _messages(self, kind: str, body: dict[str, Any]) -> list[SSEEvent]:
        """The missing ends of content blocks; Claude Code uses a block only once it ended."""
        index = body.get("index")
        ended: list[object] = []
        if kind in ("message_delta", "message_stop"):
            ended, self._open_blocks = self._open_blocks, []
        elif kind == "content_block_start":
            # Blocks may overlap, so another block that starts does not end this one.
            if index in self._open_blocks:
                ended = [index]
            else:
                self._open_blocks.append(index)
        elif kind == "content_block_stop" and index in self._open_blocks:
            self._open_blocks.remove(index)
        return [
            SSEEvent("content_block_stop", json.dumps({"type": "content_block_stop", "index": block}))
            for block in ended
        ]

    def _responses(self, kind: str, body: dict[str, Any]) -> list[SSEEvent]:
        """Finished items that appear only in the final response; Codex reads them from their own events."""
        response = body.get("response")
        if isinstance(response, dict) and isinstance(response.get("id"), str):
            self._response_id = self._response_id or response["id"]
        if kind == "response.output_item.done":
            self._items_finished = True
        # With some items finished the numbering is the provider's own, and a call must never run twice.
        if self._items_finished or kind not in _FINISHED or not isinstance(response, dict):
            return []
        return [
            SSEEvent(
                "response.output_item.done",
                json.dumps(
                    {"type": "response.output_item.done", "output_index": index, "item": item}, ensure_ascii=False
                ),
            )
            for index, item in enumerate(dicts(response.get("output")))
        ]

    def _complete_response(self, kind: str, body: dict[str, Any]) -> bool:
        """Add the missing fields of the final response; whether there were any."""
        response = body.get("response")
        if not isinstance(response, dict):
            return False
        complete = {
            **response,
            "id": response.get("id")
            if isinstance(response.get("id"), str) and response["id"]
            else self._response_id or f"resp_{uuid.uuid4().hex}",
            "status": response.get("status") if isinstance(response.get("status"), str) else _FINISHED[kind],
        }
        if "usage" in response:
            complete["usage"] = _complete_usage(response["usage"])
        body["response"] = complete
        return json.dumps(complete) != json.dumps(response)  # 5 and 5.0 are equal only in Python.
