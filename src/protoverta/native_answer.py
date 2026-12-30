"""Complete an answer stream that stays in the client's own API.

A provider that copies an API often leaves out a field nobody reads, numbers
its blocks in its own way or forgets to end one. The coding CLIs still rely on
all of that: Codex treats a finished answer without a response ID or a token
total as a lost connection and asks for the same answer again, up to nine
times, and Claude Code uses a content block only once it ended.
:class:`AnswerCompleter` adds what they require and keeps every other event as
it is. An answer that was cut off stays cut off.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Iterable
from typing import Any

from .chat_compat import ToolDeltas, carries_output, message_delta
from .core import Protocol
from .half_characters import HalfCharacters
from .json_shapes import as_json, dicts, text_or_empty
from .sse import SSEEvent

Body = dict[str, Any]

_NO_NAME = "unnamed_tool"
_USAGE_DETAILS = {"input_tokens_details": "cached_tokens", "output_tokens_details": "reasoning_tokens"}
_FINISHED = {"response.completed": "completed", "response.incomplete": "incomplete"}


def _count(value: object) -> int | None:
    """A token count or a position; some servers write whole numbers as ``5.0``."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**63 else None


def _dict(value: object) -> Body:
    return value if isinstance(value, dict) else {}


def _same(first: object, second: object) -> bool:
    """Whether both are written alike in JSON; 5 and 5.0 are equal only in Python."""
    if isinstance(first, dict | list) or type(first) is not type(second):
        return first is second
    return first == second


def _with(body: Body, **fields: object) -> Body:
    """``body`` with these fields; the same object when it has them already."""
    if all(name in body and _same(body[name], value) for name, value in fields.items()):
        return body
    return {**body, **fields}


def _encoded(bodies: Iterable[Body]) -> list[SSEEvent]:
    return [SSEEvent(text_or_empty(body.get("type")) or "message", as_json(body)) for body in bodies]


class _Numbers:
    """The position of each content block or output item.

    The provider's own numbers are kept as long as each is used once.
    """

    def __init__(self) -> None:
        self._own: dict[int, int] = {}
        self._used: set[int] = set()
        self._latest: int | None = None

    def new(self, number: object) -> int:
        """The position of a block that starts now."""
        theirs = _count(number)
        own = theirs if theirs is not None and theirs not in self._used else max(self._used, default=-1) + 1
        self._used.add(own)
        self._own[own if theirs is None else theirs] = self._latest = own
        return own

    def find(self, number: object) -> int | None:
        """The position of the block an event belongs to; without a number, the latest one."""
        theirs = _count(number)
        return self._latest if theirs is None else self._own.get(theirs)


# -- Anthropic Messages ------------------------------------------------------

#: The delta that carries the content of each kind of block, and its field.
_CONTENT = {
    "text": ("text_delta", "text"),
    "thinking": ("thinking_delta", "thinking"),
    "tool_use": ("input_json_delta", "partial_json"),
}
_BLOCK_EVENTS = frozenset({"content_block_start", "content_block_delta", "content_block_stop"})


def _whole_counts(usage: Body, *required: str) -> Body:
    """Token usage with whole numbers, and zero for a required count that is missing."""
    counts: Body = {name: _count(usage.get(name)) or 0 for name in required}
    counts.update((name, int(value)) for name, value in usage.items() if type(value) is float and _count(value))
    return _with(usage, **counts)


class _MessagesEvents:
    """The events of one Messages stream."""

    def __init__(self) -> None:
        self.started = self.ended = False
        #: The event with the stop reason, kept back because some servers send it before the last block.
        self.last: Body | None = None
        self.numbers = _Numbers()
        #: The open blocks as they started.
        self.open: dict[int, Body] = {}
        #: Content that came with the start of a block; clients read only the deltas.
        self.initial: dict[int, str] = {}
        #: The open blocks without any delta so far.
        self.fresh: set[int] = set()
        self.called = False
        self.output_tokens = 0

    def complete(self, kind: str, body: Body) -> list[Body]:
        if self.ended:
            return []
        if kind == "message_start":
            return self._start(body)
        if kind in _BLOCK_EVENTS:
            before = [] if self.started else self._start({"type": "message_start"})
            if kind == "content_block_start":
                return before + self._open(body)
            return before + (self._delta(body) if kind == "content_block_delta" else self._close(body))
        if kind == "message_delta":
            return self._message_delta(body)
        if kind == "message_stop" and self.started:
            if self.last is None:
                reason = "tool_use" if self.called else "end_turn"
                self._message_delta({"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}})
            self.ended = True
            return [*self._end_blocks(), *([self.last] if self.last else []), body]
        return [body]

    def finish(self) -> list[SSEEvent]:
        return _encoded(self.complete("message_stop", {"type": "message_stop"})) if self.last else []

    def _start(self, body: Body) -> list[Body]:
        if self.started:
            return []
        self.started = True
        message = _dict(body.get("message"))
        usage = _whole_counts(_dict(message.get("usage")), "input_tokens", "output_tokens")
        self.output_tokens = usage["output_tokens"]
        message = _with(
            message,
            id=text_or_empty(message.get("id")) or f"msg_{uuid.uuid4().hex}",
            type="message",
            role="assistant",
            model=text_or_empty(message.get("model")),
            content=message["content"] if message.get("content") == [] else [],
            usage=usage,
        )
        return [_with(body, message=message)]

    def _open(self, body: Body) -> list[Body]:
        before: list[Body] = []
        block = _dict(body.get("content_block"))
        earlier = self.numbers.find(body.get("index")) if _count(body.get("index")) is not None else None
        if earlier in self.open:
            if earlier in self.fresh and self.open[earlier] == block:
                return []  # The same event twice.
            before = self._end(earlier)
        for other in self.open:
            if self._kind(other) != "tool_use" and (held := self.initial.pop(other, "")):
                before += self._content(other, held)  # That block has no end; its text comes first.
        index = self.numbers.new(body.get("index"))
        self.open[index] = block
        self.fresh.add(index)
        kind = block.get("type")
        if not isinstance(kind, str):
            kind = "tool_use" if "name" in block else "text"
        block = _with(block, type=kind)
        if kind == "tool_use":
            self.called = True
            given = block.get("input")
            self.initial[index] = given if isinstance(given, str) else as_json(given) if given else ""
            block = _with(
                block,
                id=text_or_empty(block.get("id")) or f"toolu_{uuid.uuid4().hex[:24]}",
                name=text_or_empty(block.get("name")) or _NO_NAME,
                input=given if given == {} else {},
            )
        elif kind in _CONTENT:
            self.initial[index] = text_or_empty(block.get(kind))
            block = _with(block, **{kind: ""})
        return [*before, _with(body, index=index, content_block=block)]

    def _delta(self, body: Body) -> list[Body]:
        delta = _dict(body.get("delta"))
        kind = delta.get("type")
        fields = dict(_CONTENT.values())
        if not isinstance(kind, str):
            kind = next((name for name, field in fields.items() if field in delta), "")
        field = fields.get(kind)
        value = delta.get(field) if field else None
        if isinstance(value, dict):
            value = as_json(value)
        if not kind or field and not isinstance(value, str):
            return []
        before: list[Body] = []
        index = self.numbers.find(body.get("index"))
        if index not in self.open:
            if kind != "text_delta":
                return []  # Nothing says what this belongs to.
            before = self._open({"type": "content_block_start", "index": body.get("index"), "content_block": {}})
            index = before[-1]["index"]
        initial = self.initial.pop(index, "")
        # Some servers repeat the content of the start in the first delta.
        if initial and kind != "input_json_delta" and not (field and str(value).startswith(initial)):
            before += self._content(index, initial)
        self.fresh.discard(index)
        delta = _with(delta, type=kind, **({field: value} if field else {}))
        return [*before, _with(body, index=index, delta=delta)]

    def _content(self, index: int, text: str) -> list[Body]:
        """The delta for content that came with the start of a block."""
        kind, field = _CONTENT[self._kind(index)]
        return [{"type": "content_block_delta", "index": index, "delta": {"type": kind, field: text}}]

    def _kind(self, index: int) -> str:
        kind = self.open[index].get("type")
        return kind if isinstance(kind, str) else "tool_use" if "name" in self.open[index] else "text"

    def _close(self, body: Body) -> list[Body]:
        index = self.numbers.find(body.get("index"))
        return self._end(index, body) if index in self.open else []

    def _end(self, index: int, body: Body | None = None) -> list[Body]:
        initial = self.initial.pop(index, "")
        before = self._content(index, initial) if initial else []
        del self.open[index]
        self.fresh.discard(index)
        return [*before, _with(body or {"type": "content_block_stop"}, index=index)]

    def _end_blocks(self) -> list[Body]:
        return [event for index in list(self.open) for event in self._end(index)]

    def _message_delta(self, body: Body) -> list[Body]:
        delta = _dict(body.get("delta"))
        stopped = bool(text_or_empty(delta.get("stop_reason")))
        if not stopped:
            delta = _with(delta, stop_reason=None)
        usage = _dict(body.get("usage"))
        if _count(usage.get("output_tokens")) is None:
            usage = {**usage, "output_tokens": self.output_tokens}
        usage = _whole_counts(usage, "output_tokens")
        self.output_tokens = usage["output_tokens"]
        if self.last is not None:  # Some servers send the usage after the stop reason.
            usage = {**self.last["usage"], **usage}
            delta = delta if stopped else self.last["delta"]
            stopped = True
        body = _with(body, delta=delta, usage=usage)
        if not stopped:
            return [body]
        self.last = body
        return []


# -- OpenAI Responses --------------------------------------------------------


def _complete_usage(usage: object) -> Body | None:
    """Token usage with every field Codex requires; None when the basic counts are unknown."""
    if not isinstance(usage, dict):
        return None
    inputs, outputs = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    if inputs is None or outputs is None:
        return None
    total = _count(usage.get("total_tokens"))
    result = _with(
        usage, input_tokens=inputs, output_tokens=outputs, total_tokens=inputs + outputs if total is None else total
    )
    for name, field in _USAGE_DETAILS.items():
        details = result.get(name)
        if isinstance(details, dict):
            result = _with(result, **{name: _with(details, **{field: _count(details.get(field)) or 0})})
        elif name in result:
            result = {key: value for key, value in result.items() if key != name}
    return result


def _identity(item: Body) -> str:
    return text_or_empty(item.get("call_id")) or text_or_empty(item.get("id"))


def _is_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except (ValueError, RecursionError):
        return False


def _arguments(call: Body) -> str:
    arguments = call.get("arguments")
    return as_json(arguments) if isinstance(arguments, dict) else text_or_empty(arguments)


def _call_content(item: Body) -> tuple[str, ...]:
    """What a call does, whatever its ID and the layout of its JSON; empty for other items."""
    if item["type"] == "function_call":
        arguments = _arguments(item) or "{}"
        with contextlib.suppress(ValueError, RecursionError):
            arguments = json.dumps(json.loads(arguments), sort_keys=True)
        return "function_call", text_or_empty(item.get("name")), arguments
    if item["type"] == "custom_tool_call":
        return "custom_tool_call", text_or_empty(item.get("name")), text_or_empty(item.get("input"))
    return ()


class _ResponsesEvents:
    """The events of one Responses stream."""

    def __init__(self) -> None:
        self.started = self.ended = False
        self.response_id = ""
        self.numbers = _Numbers()
        #: The announced items that did not finish yet, and those that did, by identity.
        self.open: dict[int, Body] = {}
        self.finished: set[str] = set()
        self.items_finished = False
        #: The finished calls by their content, and whether any text was sent.
        self.calls: set[tuple[str, ...]] = set()
        self.spoken = False
        #: Text and tool input as streamed, for an item whose end lacks them.
        self.streamed: dict[int, str] = {}

    def complete(self, kind: str, body: Body) -> list[Body]:
        if self.ended:
            return []
        if kind == "response.done":
            kind, body = "response.completed", {**body, "type": "response.completed"}
        if not kind.startswith("response.") or kind == "response.failed":
            return [body]
        self.response_id = self.response_id or text_or_empty(_dict(body.get("response")).get("id"))
        repeated, self.started = self.started, True
        if kind == "response.created":
            return [] if repeated else [body]
        if kind == "response.output_item.added":
            return self._added(body)
        if kind == "response.output_item.done":
            return self._done(body)
        if kind in _FINISHED:
            return self._completed(kind, body)
        return self._part(kind, body) if "output_index" in body or kind.endswith(".delta") else [body]

    def finish(self) -> list[SSEEvent]:
        return []  # Only the final response holds the usage and whether the answer is whole.

    def _added(self, body: Body) -> list[Body]:
        item = _dict(body.get("item"))
        if not isinstance(item.get("type"), str):
            return []  # The finished item tells what it is.
        earlier = self.numbers.find(body.get("output_index")) if _count(body.get("output_index")) is not None else None
        if earlier in self.open and _identity(self.open[earlier]) == _identity(item):
            return []  # The same event twice.
        index = self.numbers.new(body.get("output_index"))
        if item["type"] == "function_call":
            if not text_or_empty(item.get("name")):
                self.open[index] = item
                return []
            item = _with(item, call_id=_identity(item) or f"call_{uuid.uuid4().hex[:24]}")
        self.open[index] = item
        return [_with(body, output_index=index, item=item)]

    def _part(self, kind: str, body: Body) -> list[Body]:
        before: list[Body] = []
        index = self.numbers.find(body.get("output_index"))
        piece = body.get("delta")
        is_text = kind == "response.output_text.delta"
        if is_text and isinstance(piece, str) and piece and index not in self.open and not self.items_finished:
            identity = text_or_empty(body.get("item_id")) or f"msg_{uuid.uuid4().hex}"
            item = {"type": "message", "id": identity, "role": "assistant", "content": []}
            before = self._added(
                {"type": "response.output_item.added", "output_index": body.get("output_index"), "item": item}
            )
            index = before[-1]["output_index"]
        self.spoken = self.spoken or is_text and bool(piece)
        if index is None:
            return [body]
        if isinstance(piece, str) and (is_text or kind == "response.function_call_arguments.delta"):
            self.streamed[index] = self.streamed.get(index, "") + piece
        return [*before, _with(body, output_index=index)]

    def _done(self, body: Body) -> list[Body]:
        item = _dict(body.get("item"))
        if not isinstance(item.get("type"), str):
            return []  # The item stays open until the end of the answer.
        identity = _identity(item)
        named = [index for index, known in self.open.items() if identity and _identity(known) == identity]
        index = named[0] if named else self.numbers.find(body.get("output_index"))
        if index not in self.open:
            if identity and identity in self.finished:
                return []
            index = self.numbers.new(body.get("output_index"))
        return [_with(body, output_index=index, item=self._whole(index, item))]

    def _whole(self, index: int, item: Body) -> Body:
        """A finished item, with what only earlier events told about it."""
        known = self.open.pop(index, {})
        streamed = self.streamed.pop(index, "")
        self.items_finished = True
        if item["type"] == "function_call":
            arguments = _arguments(item) or streamed or "{}"
            item = _with(
                item,
                call_id=text_or_empty(item.get("call_id"))
                or _identity(known)
                or _identity(item)
                or f"call_{uuid.uuid4().hex[:24]}",
                name=text_or_empty(item.get("name")) or text_or_empty(known.get("name")) or _NO_NAME,
                arguments=arguments,
            )
        elif item["type"] == "message":
            content = item.get("content")
            usable = isinstance(content, list) and all(
                isinstance(part, dict) and (part.get("type") != "output_text" or isinstance(part.get("text"), str))
                for part in content
            )
            if not usable or not content and streamed:
                item = _with(item, content=[{"type": "output_text", "text": streamed, "annotations": []}])
            item = _with(item, role=text_or_empty(item.get("role")) or "assistant")
            self.spoken = True
        self.finished |= {_identity(item), _identity(known)}
        if content := _call_content(item):
            self.calls.add(content)
        return item

    def _listed(self, output: list[Body], *, whole: bool) -> list[tuple[int, Body]]:
        """The calls and messages that only the final list has.

        A list may name its items anew, so calls are compared by content as well.
        """
        found = []
        spoken = self.spoken
        for item in output:
            if item["type"] == "message":
                missing = not spoken
            elif item["type"] == "function_call":
                missing = _is_object(_arguments(item) or "{}")
            else:
                missing = item["type"] == "custom_tool_call" and whole
            if missing and _identity(item) not in self.finished - {""} and _call_content(item) not in self.calls:
                index = self.numbers.new(None)
                found.append((index, self._whole(index, item)))
        return found

    def _final_form(self, index: int, known: Body, output: list[Body]) -> Body:
        """An unfinished item as the final list has it; a call without input may have another ID there."""
        for item in output:
            if _identity(item) and _identity(item) == _identity(known):
                return item
        if known["type"] == "function_call" and not self.streamed.get(index):
            taken = (self.finished | {_identity(other) for other in self.open.values()}) - {""}
            streamed = {
                _call_content({**other, "arguments": self.streamed[place]})
                for place, other in self.open.items()
                if self.streamed.get(place)
            }
            for item in output:
                if (
                    item["type"] == "function_call"
                    and text_or_empty(known.get("name")) in ("", item.get("name"))
                    and _identity(item) not in taken
                    and _call_content(item) not in self.calls | streamed
                ):
                    return item
        return known

    def _completed(self, kind: str, body: Body) -> list[Body]:
        response = _dict(body.get("response"))
        output = [item for item in dicts(response.get("output")) if isinstance(item.get("type"), str)]
        ended: list[tuple[int, Body]] = []
        # With some items finished the numbering is the provider's own, and a call must never run twice.
        if self.items_finished or self.open:
            for index, known in list(self.open.items()):
                item = self._final_form(index, known, output)
                if (
                    kind == "response.incomplete"
                    and item.get("type") == "function_call"
                    and not _is_object(_arguments(item) or self.streamed.get(index, ""))
                ):
                    continue  # Cut off; it must not run.
                ended.append((index, self._whole(index, item)))
            ended += self._listed(output, whole=kind == "response.completed")
        else:
            ended = [(index, self._whole(index, item)) for index, item in enumerate(output)]
        self.ended = True
        done = [{"type": "response.output_item.done", "output_index": index, "item": item} for index, item in ended]
        status = response.get("status")
        complete = _with(
            response,
            id=text_or_empty(response.get("id")) or self.response_id or f"resp_{uuid.uuid4().hex}",
            status=status if isinstance(status, str) else _FINISHED[kind],
        )
        if "usage" in response:
            complete = _with(complete, usage=_complete_usage(response["usage"]))
        return [*done, _with(body, response=complete)]


# -- Chat Completions --------------------------------------------------------


class _ChatEvents:
    """The chunks of one Chat Completions stream."""

    def __init__(self) -> None:
        self.ended = False
        self.tools: dict[int, ToolDeltas] = {}
        #: The name of each call that was announced, by choice and position.
        self.names: dict[tuple[int, object], str] = {}
        #: The calls without any input so far.
        self.bare: set[tuple[int, object]] = set()
        #: The choices with output so far, and those that finished.
        self.spoken: set[int] = set()
        self.finished: set[int] = set()
        self.frame: Body = {}

    def complete(self, kind: str, body: Body) -> list[Body]:
        if body.get("error"):
            return [body]
        self.frame = self.frame or {name: body[name] for name in ("id", "object", "created", "model") if name in body}
        given = body.get("choices")
        choices = [self._choice(choice) for choice in dicts(given)]
        kept = [choice for choice in choices if choice is not None]
        if choices and not kept and not body.get("usage"):
            return []
        unchanged = isinstance(given, list) and len(given) == len(kept) and all(map(_same, given, kept))
        return [body if unchanged else {**body, "choices": kept}]

    def _choice(self, choice: Body) -> Body | None:
        index = _count(choice.get("index")) or 0
        delta = _dict(choice.get("delta"))
        if not delta and index not in self.spoken:
            delta = message_delta(choice.get("message"))  # Some servers repeat the whole answer in the last chunk.
        if index in self.finished:
            if not carries_output(delta):
                return None
            choice = _with(choice, finish_reason=None)  # Output after the finish reason, which was sent already.
        if delta.get("content") is not None and not isinstance(delta["content"], str):
            texts = [text_or_empty(part.get("text")) for part in dicts(delta["content"])]
            delta = {**delta, "content": "".join(texts)}
        if isinstance(delta.get("tool_calls"), list | dict):
            given = delta["tool_calls"]
            calls = [self._call(index, call) for call in dicts([given] if isinstance(given, dict) else given)]
            if not isinstance(given, list) or len(calls) != len(given) or not all(map(_same, given, calls)):
                delta = {**delta, "tool_calls": calls}
        if carries_output(delta):
            self.spoken.add(index)
        if choice.get("finish_reason") not in (None, "", "length") and (bare := self._without_input(index)):
            delta = {**delta, "tool_calls": [*dicts(delta.get("tool_calls")), *bare]}
        if choice.get("finish_reason"):
            self.finished.add(index)
        return _with(choice, index=index, delta=delta)

    def _call(self, choice: int, call: Body) -> Body:
        numbered = _with(call, index=_count(call.get("index")))
        complete = self.tools.setdefault(choice, ToolDeltas()).normalize(numbered)
        function = _dict(complete.get("function"))
        if isinstance(function.get("arguments"), dict):
            complete["function"] = function = {**function, "arguments": as_json(function["arguments"])}
        place = (choice, complete.get("index"))
        name = text_or_empty(function.get("name"))
        if self.names.get(place):
            if name == self.names[place]:  # Clients join the pieces of a name.
                complete["function"] = {key: value for key, value in function.items() if key != "name"}
        elif complete.get("id") or name:
            self.bare.add(place)
            if place not in self.names:
                complete.setdefault("id", f"call_{uuid.uuid4().hex[:24]}")
                complete.setdefault("type", "function")
            self.names[place] = name
        if text_or_empty(function.get("arguments")).strip():
            self.bare.discard(place)
        return call if complete == call else complete

    def _without_input(self, choice: int) -> list[Body]:
        """The missing input of calls to tools without parameters; clients parse it as JSON."""
        places = sorted((place for place in self.bare if place[0] == choice), key=str)
        self.bare.difference_update(places)
        return [{"index": place[1], "function": {"arguments": "{}"}} for place in places]

    def finish(self) -> list[SSEEvent]:
        whole = self.finished and not self.ended and not self.spoken - self.finished
        return [SSEEvent("message", "[DONE]")] if whole else []

    def last_chunk(self) -> list[Body]:
        """A finish reason for every choice that has output and none."""
        self.ended = True
        open_choices = sorted(self.spoken - self.finished)
        self.finished |= self.spoken
        if not open_choices:
            return []
        choices: list[Body] = [
            {
                "index": index,
                "delta": {"tool_calls": bare} if (bare := self._without_input(index)) else {},
                "finish_reason": "tool_calls" if any(place[0] == index for place in self.names) else "stop",
            }
            for index in open_choices
        ]
        return [{**self.frame, "choices": choices}]


class AnswerCompleter:
    """Pass the events of one stream through :meth:`feed`, which returns those to send."""

    def __init__(self, protocol: Protocol | str) -> None:
        protocol = Protocol(protocol)
        self._halves = HalfCharacters()
        self._chat = _ChatEvents() if protocol == Protocol.CHAT else None
        self._events: _ChatEvents | _MessagesEvents | _ResponsesEvents = self._chat or (
            _MessagesEvents() if protocol == Protocol.MESSAGES else _ResponsesEvents()
        )

    def feed(self, event: SSEEvent) -> list[SSEEvent]:
        if self._chat is not None and event.data.strip() == "[DONE]":
            return [*_encoded(self._chat.last_chunk()), event]
        try:
            body = json.loads(event.data)
        except (ValueError, RecursionError):
            return [event]
        if not isinstance(body, dict):
            return [event]
        received = body
        if self._halves.concerns(event.data):
            mended = self._halves.mend(body)
            body = body if mended == body else mended
        kind = body.get("type")
        if self._chat is None:
            if not text_or_empty(kind) and event.event != "message":
                kind = event.event
                body = {**body, "type": kind}
            if not isinstance(kind, str) or not kind or not kind.isprintable():
                return [event]
        result = []
        for ready in self._events.complete(text_or_empty(kind), body):
            # Named, because the SDK of Claude Code skips events without a name.
            name = event.event if self._chat is not None else ready["type"]
            data = event.data if ready is received else as_json(ready)
            result.append(SSEEvent(name, data, event.id if ready.get("type") == kind else None))
        return result

    def finish(self) -> list[SSEEvent]:
        """What is missing when the provider closes the connection after a whole answer."""
        return self._events.finish()
