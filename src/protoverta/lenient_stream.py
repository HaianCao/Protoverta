"""Read provider streams the way a coding CLI needs them read.

The strict decoders in :mod:`protoverta.streaming` refuse anything they cannot
carry over without loss. Behind Claude Code or Codex that ends the turn, and the
CLI repeats the same request until it gives up. Real providers deviate in ways
that do not change the answer: extra fields and events, citations, unknown
finish reasons, missing or repeated call IDs. The decoder here keeps the text,
the tool calls and the usage, and leaves the rest out.

Tool calls a model wrote as text become calls again (:mod:`protoverta.text_calls`).

It never invents an answer: a stream that stops early, an error the provider
reports and a filtered answer are still failures. Tool input that is not valid
JSON is passed on unchanged, because both CLIs report it to the model, which
then corrects itself.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .chat_compat import call_arguments
from .cli_requests import scrub_unicode
from .core import ConversionError, Protocol, _arguments
from .errors import UnsupportedFeatureError
from .half_characters import HalfCharacters
from .json_wire import decode_json
from .sse import SSEEvent
from .streaming import (
    Delta,
    EmptyAnswerError,
    StreamDecoder,
    StreamError,
    UnsupportedReasoningError,
    UnsupportedStreamFeatureError,
    UpstreamReportedError,
    _json_event,
    _reported_error,
    _Tool,
)
from .text_calls import LeadingThoughts, TextCalls

_TRUNCATED = frozenset({"length", "max_tokens", "max_output_tokens", "model_length", "model_context_window_exceeded"})
_FILTERED = frozenset({"content_filter", "content_filtered", "safety", "recitation", "prohibited_content"})
_FAILED = frozenset({"error", "abort", "aborted", "cancelled", "failed", "insufficient_system_resource"})
#: Stands in for a missing name, which the APIs do not allow.
_NO_NAME = "unnamed_tool"
_CALL_PREFIX = re.compile(r"^(?:functions?|tools?)[.:]")
_CALL_SUFFIX = re.compile(r"(?:<\||:\d+$).*", re.DOTALL)


def _is_object(raw: str) -> bool:
    try:
        _arguments(raw, "tool arguments")
    except ConversionError:
        return False
    return True


def _once_decoded(raw: str) -> str:
    """Arguments some servers encode twice, as a JSON string holding the object."""
    try:
        inner = json.loads(raw)
    except (ValueError, RecursionError):
        return raw
    return inner if isinstance(inner, str) and _is_object(inner) else raw


def _same_input(first: str, second: str) -> bool:
    """Whether two JSON texts hold the same tool input."""
    try:
        return bool(json.loads(first) == json.loads(second))
    except (ValueError, RecursionError):
        return first == second


def _argument_text(value: Any) -> str:
    """Tool input as JSON text; some servers send the object itself."""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _plain_text(value: Any) -> str:
    """The text of a string or of a list of text blocks."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    texts = (block.get("text") for block in value if isinstance(block, dict))
    return "".join(text for text in texts if isinstance(text, str))


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _position(value: Any, default: int = 0) -> int:
    return value if type(value) is int and value >= 0 else default


@dataclass(slots=True)
class _Partial:
    """A Chat call whose name or ID has not arrived yet."""

    call_id: Any = None
    name: str = ""
    arguments: str = ""


class LenientDecoder(StreamDecoder):
    """A :class:`StreamDecoder` for one CLI request and one provider answer.

    ``tool_names`` are the tools the request declared. ``used_call_ids`` are the
    IDs already in the conversation: some servers number the calls of every
    answer from zero, and a repeated ID would make the next request invalid.
    ``tool_schemas`` are the declared input schemas by tool name.

    An answer without text and without a call is an error, so that the CLI asks
    again. ``allow_empty`` accepts it; ``on_empty`` is told about each refusal.
    """

    def __init__(
        self,
        protocol: Protocol | str,
        *,
        public_reasoning: bool = False,
        omit_reasoning: bool = False,
        model: str = "",
        tool_names: Iterable[str] = (),
        used_call_ids: Iterable[str] = (),
        tool_schemas: Mapping[str, Any] | None = None,
        allow_empty: bool = False,
        on_empty: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(protocol, public_reasoning=public_reasoning, omit_reasoning=omit_reasoning)
        self.requested_model = model
        self.tool_names = frozenset(tool_names)
        self.call_ids = set(used_call_ids)
        self.halves = HalfCharacters()
        self.partials: dict[int, _Partial] = {}
        #: Arguments held back: they opened with a quote, so they may be encoded twice.
        self.quoted: dict[int, str] = {}
        #: Complete Messages tool input that came with the opening event.
        self.initial_input: dict[int, str] = {}
        #: Whitespace that is only worth sending when text follows it.
        self.blank = ""
        self.text_open = False
        #: Whether the answer had text, shown or still held back.
        self.said = False
        #: Text already sent per Responses (output, content) index.
        self.sent: dict[tuple[int, int], str] = {}
        self.latest = 0
        self.allow_empty = allow_empty
        self.on_empty = on_empty
        self.text_calls = TextCalls(self._declared, tool_schemas or {}) if self.tool_names else None
        self.thoughts = LeadingThoughts() if public_reasoning or omit_reasoning else None

    def feed(self, event: SSEEvent) -> list[Delta]:
        if self.ended:
            return []  # Late usage, a second terminal event or a trailing marker.
        if self.protocol == Protocol.CHAT:
            return self._read_chat(event)
        if event.data.strip() == "[DONE]":
            return self._done() if self.reason is not None else []
        body = self._body(event, "stream event")
        kind = body.get("type")
        kind = kind if isinstance(kind, str) else event.event
        if kind == "error" or body.get("error") and "response" not in body:
            raise self._error(body)
        return self._read_messages(body, kind) if self.protocol == Protocol.MESSAGES else self._read_output(body, kind)

    @property
    def only_done_missing(self) -> bool:
        return self.reason is not None and not self.ended

    # -- Shared pieces -------------------------------------------------------

    def _body(self, event: SSEEvent, label: str) -> dict[str, Any]:
        try:
            return _json_event(event, label)
        except StreamError:
            try:
                mended = json.dumps(self.halves.mend(json.loads(event.data)))
            except (ValueError, RecursionError):
                mended = event.data
            return _json_event(replace(event, data=mended), label)

    @staticmethod
    def _error(body: dict[str, Any]) -> UpstreamReportedError:
        error = body.get("error")
        return _reported_error({"message": error} if isinstance(error, str) else body)

    def _begin(self, model: Any) -> list[Delta]:
        if self.started:
            return []
        return self._start(
            model if isinstance(model, str) and model else self.requested_model, self.input_tokens, self.output_tokens
        )

    def _usage(self, usage: Any) -> None:
        """Keep the last usable report; wrong numbers must not fail an answer."""
        if not isinstance(usage, dict):
            return
        previous = dict(self.raw_usage)
        try:
            super()._usage(
                {
                    key: int(value) if isinstance(value, float) and value.is_integer() else value
                    for key, value in usage.items()
                    if value is not None
                }
            )
        except StreamError:
            self.raw_usage = previous

    def _say(self, text: str) -> list[Delta]:
        """Answer text, after reasoning and tool calls written into it are set apart."""
        deltas: list[Delta] = []
        self.said = self.said or bool(text.strip())
        if self.thoughts is not None and text:
            thought, text = self.thoughts.feed(text)
            deltas = self._think(thought) if thought.strip() else []
        if self.text_calls is not None and text:
            text = self.text_calls.feed(text)
        return deltas + self._write(text)

    def _release(self) -> list[Delta]:
        """Show held text that turned out to be ordinary."""
        text = self.thoughts.release() if self.thoughts is not None else ""
        if self.text_calls is not None:
            text = self.text_calls.release() + text
        return self._write(text)

    def _written_calls(self) -> list[Delta]:
        """Turn calls at the end of the answer text into real ones."""
        if self.text_calls is None or self.saw_tool or self.reason == "length":
            return []
        deltas: list[Delta] = []
        for name, arguments in self.text_calls.finish():
            index = max(self.tools, default=-1) + 1
            deltas += self._open(index, name, None) + self._argue(index, arguments)
        return deltas

    def _write(self, text: str) -> list[Delta]:
        """Text, without blocks that would hold only whitespace.

        Models often put line breaks around tool calls. As a block of its own
        such text is refused by some providers when the history comes back.
        """
        if not text:
            return []
        if not self.text_open and not text.strip():
            self.blank += text
            return []
        text, self.blank = self.blank + text, ""
        self.text_open = self.saw_text = self.reasoning_closed = True
        return [Delta("text", text=text)]

    def _think(self, text: Any) -> list[Delta]:
        if not self.public_reasoning and not self.omit_reasoning:
            raise UnsupportedReasoningError()
        if not self.public_reasoning or self.reasoning_closed or not isinstance(text, str) or not text:
            self.omitted_reasoning = True
            return []
        return [Delta("reasoning_text", text=text)]

    def _declared(self, name: str) -> str | None:
        """The declared tool a model meant by ``functions.Read`` or ``read``."""
        name = name.strip()
        if name in self.tool_names:
            return name
        bare = _CALL_SUFFIX.sub("", _CALL_PREFIX.sub("", name)).strip()
        if bare in self.tool_names:
            return bare
        similar = [known for known in self.tool_names if known.casefold() == bare.casefold()]
        return similar[0] if len(similar) == 1 else None

    def _tool_name(self, value: Any) -> str:
        """A name the CLI can answer; it tells the model when no such tool exists."""
        name = value.strip() if isinstance(value, str) else ""
        return self._declared(name) or name or _NO_NAME

    def _call_id(self, value: Any) -> str:
        call_id = value if isinstance(value, str) and value and value not in self.call_ids else ""
        call_id = call_id or f"call_{uuid.uuid4().hex[:24]}"
        self.call_ids.add(call_id)
        return call_id

    def _open(self, index: int, name: Any, call_id: Any) -> list[Delta]:
        held = self._release()
        tool = _Tool(call_id=self._call_id(call_id), name=self._tool_name(name), opened=True)
        self.tools[index] = tool
        self.saw_tool = self.reasoning_closed = True
        self.text_open = False
        self.blank = ""
        return [*held, Delta("tool_start", index=index, call_id=tool.call_id, name=tool.name)]

    def _argue(self, index: int, text: str) -> list[Delta]:
        tool = self.tools[index]
        if not text or tool.closed:
            return []
        if index in self.quoted or text.lstrip().startswith('"') and not tool.arguments.strip():
            self.quoted[index] = self.quoted.get(index, "") + text
            return []
        tool.arguments += text
        return [Delta("tool_delta", index=index, call_id=tool.call_id, text=text)]

    def _end(self, index: int, *, truncated: bool = False) -> list[Delta]:
        tool = self.tools[index]
        if tool.closed:
            return []
        rest = _once_decoded(self.quoted.pop(index)) if index in self.quoted else ""
        if not rest and not truncated and call_arguments(tool.arguments) != tool.arguments:
            rest = "{}"
        deltas = []
        if rest:
            tool.arguments += rest
            deltas.append(Delta("tool_delta", index=index, call_id=tool.call_id, text=rest))
        tool.closed = True
        cut = truncated and not _is_object(tool.arguments)
        return [*deltas, Delta("tool_end", index=index, call_id=tool.call_id, reason="length" if cut else None)]

    def _set_reason(self, value: Any) -> None:
        """Classify a finish reason; an unknown one means the answer is complete."""
        reason = value.lower() if isinstance(value, str) else ""
        if not reason:
            return
        if reason in _FILTERED:
            raise UnsupportedStreamFeatureError("content_filter")
        if reason == "refusal":
            raise UnsupportedStreamFeatureError("refusal")
        if reason in _FAILED:
            raise UpstreamReportedError(f"the provider stopped the answer early ({reason})", status=503)
        self.reason = (
            "length" if reason in _TRUNCATED else "tool_calls" if reason in {"tool_calls", "tool_use"} else "stop"
        )

    def _done(self) -> list[Delta]:
        if not self.started:
            raise StreamError("the provider sent no answer")
        deltas: list[Delta] = []
        for index, partial in sorted(self.partials.items()):
            deltas += self._open(index, partial.name, partial.call_id) + self._argue(index, partial.arguments)
        self.partials.clear()
        deltas += self._written_calls() or self._release()
        for index in sorted(self.tools):
            deltas += self._end(index, truncated=self.reason == "length")
        if not (self.saw_tool or self.saw_text or self.reason == "length" or self.allow_empty):
            if self.on_empty is not None:
                self.on_empty()
            announced = "announced a tool call but sent none" if self.reason == "tool_calls" else "sent an empty answer"
            raise EmptyAnswerError(f"the provider {announced}")
        if self.reason != "length":
            self.reason = "tool_calls" if self.saw_tool else "stop"
        self.ended = True
        return [
            *deltas,
            Delta(
                "finish",
                reason=self.reason,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                service_tier=self.service_tier,
                **self.usage_details,
            ),
        ]

    # -- Chat Completions ----------------------------------------------------

    def _read_chat(self, event: SSEEvent) -> list[Delta]:
        if event.data.strip() == "[DONE]":
            if self.reason is None and not (self.saw_text or self.saw_tool or self.partials):
                raise StreamError("the stream ended without an answer")
            return self._done()
        body = self._body(event, "Chat chunk")
        if body.get("error") or body.get("object") == "error" or event.event == "error":
            raise self._error(body)
        self._tier(body.get("service_tier"))
        self._usage(body.get("usage"))
        choices = body.get("choices")
        choice = next(
            (
                item
                for item in (choices if isinstance(choices, list) else [])
                if isinstance(item, dict) and item.get("index") in (None, 0)
            ),
            None,
        )
        if choice is None:
            return []
        if choice.get("error"):
            raise self._error(choice)
        deltas = self._begin(body.get("model"))
        delta = _dict(choice.get("delta"))
        if not delta and not (self.said or self.saw_tool or self.partials):
            delta = _dict(choice.get("message"))  # Some servers repeat the whole answer in the last chunk.
        thought = next((delta[key] for key in ("reasoning_content", "reasoning") if delta.get(key)), None)
        if thought is not None or delta.get("reasoning_details"):
            deltas += self._think(thought)
        for value in (delta.get("content"), delta.get("refusal")):
            deltas += self._say(_plain_text(value))
        calls = delta.get("tool_calls")
        calls = calls if isinstance(calls, list) else [calls] if isinstance(calls, dict) else []
        if isinstance(delta.get("function_call"), dict):
            calls = [*calls, {"index": 0, "function": delta["function_call"]}]
        for call in calls:
            if isinstance(call, dict):
                deltas += self._chat_call(call)
        self._set_reason(choice.get("finish_reason"))
        return deltas

    def _chat_call(self, call: dict[str, Any]) -> list[Delta]:
        call = self.chat_tools.normalize(call)
        index = _position(call.get("index"))
        function = _dict(call.get("function"))
        arguments = _argument_text(function.get("arguments"))
        if index in self.tools:
            return self._argue(index, arguments)
        partial = self.partials.setdefault(index, _Partial())
        partial.call_id = partial.call_id or call.get("id")
        partial.name = partial.name or function.get("name") or ""
        partial.arguments += arguments
        if not partial.name or not (partial.call_id or partial.arguments):
            return []
        self.partials.pop(index)
        return self._open(index, partial.name, partial.call_id) + self._argue(index, partial.arguments)

    # -- Anthropic Messages --------------------------------------------------

    def _read_messages(self, body: dict[str, Any], kind: str) -> list[Delta]:
        if kind == "message_start":
            message = _dict(body.get("message"))
            self._usage(message.get("usage"))
            return self._begin(message.get("model"))
        if kind == "message_delta":
            self._usage(body.get("usage"))
            self._set_reason(_dict(body.get("delta")).get("stop_reason"))
            return []
        if kind == "message_stop":
            return self._begin(None) + self._done()
        if kind not in {"content_block_start", "content_block_delta", "content_block_stop"}:
            return []
        index = _position(body.get("index"))
        deltas = self._begin(None)
        if kind == "content_block_start":
            self.text_open = False
            block = _dict(body.get("content_block"))
            block_type = block.get("type")
            if block_type in ("thinking", "redacted_thinking"):
                return deltas + self._think(None)
            if block_type == "text":
                return deltas + self._say(_plain_text(block.get("text")))
            if block_type == "tool_use" and index not in self.tools:
                deltas += self._open(index, block.get("name"), block.get("id"))
                if block.get("input"):
                    # Complete input in the opening event; the deltas may repeat it.
                    self.initial_input[index] = _argument_text(block["input"])
            return deltas
        if kind == "content_block_delta":
            delta = _dict(body.get("delta"))
            if delta.get("type") == "text_delta":
                return deltas + self._say(_plain_text(delta.get("text")))
            if delta.get("type") == "input_json_delta" and index in self.tools:
                return deltas + self._argue(index, _argument_text(delta.get("partial_json")))
            return deltas
        if index not in self.tools:
            return deltas
        initial = self.initial_input.pop(index, "")
        if initial and not self.tools[index].arguments and index not in self.quoted:
            deltas += self._argue(index, initial)
        # Whether unfinished input was cut short is known only at message_delta.
        finished = not self.tools[index].arguments.strip() or _is_object(self.tools[index].arguments)
        return deltas + self._end(index) if finished and index not in self.quoted else deltas

    # -- OpenAI Responses ----------------------------------------------------

    def _read_output(self, body: dict[str, Any], kind: str) -> list[Delta]:
        response = _dict(body.get("response"))
        if kind == "response.failed":
            raise self._error(response)
        if kind in {"response.completed", "response.incomplete", "response.done"}:
            return self._finish_output(response, kind)
        if not kind.startswith("response."):
            return []  # Provider notices such as keepalives and rate limits.
        deltas = self._begin(response.get("model"))
        index = self.latest = _position(body.get("output_index"), self.latest)
        part = _position(body.get("content_index"))
        if kind in {"response.output_text.delta", "response.refusal.delta"}:
            return deltas + self._output_text(index, part, body.get("delta"))
        if kind in {"response.output_text.done", "response.refusal.done"}:
            return deltas + self._output_text(index, part, body.get("text") or body.get("refusal"), whole=True)
        if kind == "response.function_call_arguments.delta" and index in self.tools:
            return deltas + self._argue(index, _argument_text(body.get("delta")))
        if kind == "response.output_item.added":
            self.text_open = False
            item = _dict(body.get("item"))
            if item.get("type") == "function_call" and index not in self.tools:
                deltas += self._open(index, item.get("name"), item.get("call_id") or item.get("id"))
            elif item.get("type") == "reasoning":
                deltas += self._think(None)
        elif kind == "response.output_item.done":
            deltas += self._output_item(index, _dict(body.get("item")))
        return deltas

    def _output_text(self, index: int, part: int, value: Any, *, whole: bool = False) -> list[Delta]:
        """Send new text; a ``done`` event only adds what no delta carried."""
        text = _plain_text(value)
        sent = self.sent.get((index, part), "")
        if whole:
            text = text[len(sent) :] if text.startswith(sent) else ""
        self.sent[index, part] = sent + text
        return self._say(text)

    def _output_item(self, index: int, item: dict[str, Any]) -> list[Delta]:
        """Whatever a completed item holds that its events did not deliver."""
        kind = item.get("type")
        if kind == "message":
            deltas: list[Delta] = []
            content = item.get("content")
            for part, block in enumerate(content if isinstance(content, list) else []):
                block = _dict(block)
                deltas += self._output_text(index, part, block.get("text") or block.get("refusal"), whole=True)
            return deltas
        if kind == "custom_tool_call":
            raise StreamError("the provider called a tool type this request did not offer")
        if kind != "function_call":
            return []
        deltas = [] if index in self.tools else self._open(index, item.get("name"), item.get("call_id"))
        if not self.tools[index].arguments and index not in self.quoted:
            deltas += self._argue(index, _argument_text(item.get("arguments")))
        return deltas + self._end(index, truncated=item.get("status") == "incomplete")

    def _listed_call(self, item: dict[str, Any]) -> list[Delta]:
        """A call of the final list: the rest of one that was streamed, or one that only the list has.

        The IDs may differ between the two, and no call must run twice.
        """
        name = self._tool_name(item.get("name"))
        arguments = call_arguments(_once_decoded(_argument_text(item.get("arguments"))))
        same = [index for index, tool in self.tools.items() if tool.call_id == item.get("call_id")] or [
            index
            for index, tool in self.tools.items()
            if tool.name == name
            and (not tool.closed or _same_input(call_arguments(_once_decoded(tool.arguments)), arguments))
        ]
        if same:
            return self._output_item(same[0], item)
        return self._output_item(max(self.tools, default=-1) + 1, item) if _is_object(arguments) else []

    def _finish_output(self, response: dict[str, Any], kind: str) -> list[Delta]:
        if response.get("error"):
            raise self._error(response)
        deltas = self._begin(response.get("model"))
        output = response.get("output")
        said, streamed = self.said, self.said or self.saw_tool
        for index, item in enumerate(output if isinstance(output, list) else []):
            item = _dict(item)
            if streamed and item.get("type") == "function_call":
                deltas += self._listed_call(item)
            elif not streamed or item.get("type") == "message" and not said:
                deltas += self._output_item(index, item)
        self._usage(response.get("usage"))
        self._tier(response.get("service_tier"))
        if kind == "response.incomplete" or response.get("status") == "incomplete":
            reason = _dict(response.get("incomplete_details")).get("reason")
            self._set_reason(reason if reason in _FILTERED else "length")
        else:
            self._set_reason("stop")
        return deltas + self._done()


def answer_events(body: dict[str, Any], protocol: Protocol | str) -> list[SSEEvent]:
    """The stream events of a complete JSON answer."""
    protocol = Protocol(protocol)
    if body.get("error"):
        events: list[dict[str, Any]] = [{"type": "error", **body}]
    elif protocol == Protocol.CHAT:
        events = [body]
    elif protocol == Protocol.RESPONSES:
        events = [{"type": "response.completed", "response": body}]
    else:
        content = body.get("content")
        blocks = content if isinstance(content, list) else []
        events = [{"type": "message_start", "message": body}]
        for index, block in enumerate(blocks):
            events.append({"type": "content_block_start", "index": index, "content_block": block})
            events.append({"type": "content_block_stop", "index": index})
        events.append({"type": "message_delta", "delta": {"stop_reason": body.get("stop_reason")}})
        events.append({"type": "message_stop"})
    result = [SSEEvent("message", json.dumps(event)) for event in events]
    return [*result, SSEEvent("message", "[DONE]")] if protocol == Protocol.CHAT else result


def _message_events(body: dict[str, Any]) -> list[dict[str, Any]]:
    content = body.get("content")
    empty: dict[str, Any] = {"content": [], "stop_reason": None, "stop_sequence": None}
    events: list[dict[str, Any]] = [{"type": "message_start", "message": {**body, **empty}}]
    for index, block in enumerate(content if isinstance(content, list) else []):
        kind = block.get("type") if isinstance(block, dict) else None
        deltas: list[dict[str, Any]] = []
        if kind == "text":
            deltas = [{"type": "text_delta", "text": block.get("text") or ""}]
            block = {**block, "text": ""}
        elif kind == "thinking":
            deltas = [{"type": "thinking_delta", "thinking": block.get("thinking") or ""}]
            if block.get("signature"):
                deltas.append({"type": "signature_delta", "signature": block["signature"]})
            block = {**block, "thinking": "", "signature": ""}
        elif kind == "tool_use":
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})}]
            block = {**block, "input": {}}
        events.append({"type": "content_block_start", "index": index, "content_block": block})
        events += [{"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas]
        events.append({"type": "content_block_stop", "index": index})
    end = {"stop_reason": body.get("stop_reason") or "end_turn", "stop_sequence": body.get("stop_sequence")}
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {"output_tokens": 0}
    return [*events, {"type": "message_delta", "delta": end, "usage": usage}, {"type": "message_stop"}]


def _response_events(body: dict[str, Any]) -> list[dict[str, Any]]:
    output = body.get("output")
    status = body.get("status") if body.get("status") in ("incomplete", "failed") else "completed"
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": {**body, "status": "in_progress", "output": []}},
        *(
            {"type": "response.output_item.done", "output_index": index, "item": item}
            for index, item in enumerate(output if isinstance(output, list) else [])
        ),
        {"type": f"response.{status}", "response": {**body, "status": status}},
    ]
    return [{**event, "sequence_number": number} for number, event in enumerate(events)]


def _chat_events(body: dict[str, Any]) -> list[dict[str, Any]]:
    choices = []
    for choice in body.get("choices") or []:
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            raise StreamError("the provider sent an answer without a message")
        delta = dict(message)
        if isinstance(delta.get("tool_calls"), list):
            delta["tool_calls"] = [{"index": index, **call} for index, call in enumerate(delta["tool_calls"])]
        choices.append({**choice, "delta": delta, "finish_reason": choice.get("finish_reason") or "stop"})
        del choices[-1]["message"]
    return [{**body, "object": "chat.completion.chunk", "choices": choices}]


def native_events(body: dict[str, Any], protocol: Protocol) -> list[SSEEvent]:
    """A complete JSON answer as the stream its own protocol would send."""
    if body.get("error"):
        return [SSEEvent("error", json.dumps({"type": "error", **body}))]
    if protocol == Protocol.CHAT:
        events = _chat_events(body)
        return [*(SSEEvent("message", json.dumps(event)) for event in events), SSEEvent("message", "[DONE]")]
    events = _message_events(body) if protocol == Protocol.MESSAGES else _response_events(body)
    return [SSEEvent(event["type"], json.dumps(event)) for event in events]


def portable_answer(body: dict[str, Any], decoder: LenientDecoder) -> dict[str, Any]:
    """A provider's JSON answer as a plain Chat Completions object."""
    text = ""
    calls: dict[int, dict[str, Any]] = {}
    finish: Delta | None = None
    try:
        for event in answer_events(body, decoder.protocol):
            for delta in decoder.feed(event):
                if delta.kind == "text":
                    text += delta.content
                elif delta.kind == "tool_start":
                    calls[delta.position] = {
                        "id": delta.call_id,
                        "type": "function",
                        "function": {"name": delta.name, "arguments": ""},
                    }
                elif delta.kind == "tool_delta":
                    calls[delta.position]["function"]["arguments"] += delta.content
                elif delta.kind == "finish":
                    finish = delta
    except UnsupportedStreamFeatureError as exc:
        raise UnsupportedFeatureError(exc.feature) from exc
    if finish is None:
        raise StreamError("the provider sent no complete answer")
    for call in calls.values():
        if not _is_object(call["function"]["arguments"]):
            call["function"]["arguments"] = json.dumps({"invalid_arguments": call["function"]["arguments"]})
    usage: dict[str, Any] = {}
    if finish.input_tokens is not None and finish.output_tokens is not None:
        usage = {"prompt_tokens": finish.input_tokens, "completion_tokens": finish.output_tokens}
        usage["total_tokens"] = finish.input_tokens + finish.output_tokens
        if finish.cached_input_tokens is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": finish.cached_input_tokens}
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = list(calls.values())
    answer_id = body.get("id")
    return {
        "id": answer_id if isinstance(answer_id, str) and answer_id else f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": 0,
        "model": decoder.model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish.reason}],
        **({"usage": usage} if usage else {}),
    }


def json_answer(raw: bytes) -> dict[str, Any]:
    """The JSON body of a server that ignored ``stream: true``."""
    if raw.lstrip()[:1] == b"<":
        raise UpstreamReportedError("the provider sent a web page instead of an answer")
    try:
        body = decode_json(scrub_unicode(raw))
    except (ConversionError, ValueError, RecursionError) as exc:
        raise StreamError("the provider sent neither a stream nor valid JSON") from exc
    if not isinstance(body, dict):
        raise StreamError("the provider sent an answer that is not a JSON object")
    return body
