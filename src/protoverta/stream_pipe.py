"""Byte-in/byte-out incremental SSE translation."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .core import ConversionError, Protocol, _check_function_names
from .json_wire import decode_json
from .lenient_stream import LenientDecoder, answer_events, json_answer, native_events
from .native_answer import AnswerCompleter
from .resources import StreamLimits
from .sse import SSEEvent, SSEParser, encode_sse
from .stream_encoder import StreamEncoder
from .streaming import Delta, DeltaTransform, StreamDecoder, StreamError, UnsupportedReasoningError

if TYPE_CHECKING:
    from .tool_policy import BoundToolPolicy


@dataclass
class _PendingBlock:
    deltas: deque[Delta] = field(default_factory=deque)
    closed: bool = False


class _MessagesOrder:
    """Stream the first block and bound buffering for overlapping later blocks.

    Block order follows first appearance, not tool completion order. This never
    executes tools or buffers a whole text response to invent a stream.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.size = 0
        self.blocks: deque[_PendingBlock] = deque()
        self.tools: dict[int, _PendingBlock] = {}

    @staticmethod
    def _size(delta: Delta) -> int:
        return 64 + sum(
            len(value.encode("utf-8")) for value in (delta.text, delta.name, delta.call_id, delta.item_id) if value
        )

    def feed(self, delta: Delta) -> list[Delta]:
        if delta.kind == "start":
            return [
                replace(
                    delta,
                    input_tokens=0,
                    output_tokens=0,
                    cached_input_tokens=None,
                    cache_creation_input_tokens=None,
                    reasoning_output_tokens=None,
                )
            ]
        if delta.kind == "finish":
            if self.blocks:
                raise StreamError("Messages conversion finished with queued blocks")
            return [delta]
        if delta.kind == "tool_start":
            if delta.tool_type == "custom":
                raise StreamError("Messages cannot preserve native custom-tool formats")
            block = _PendingBlock()
            self.tools[delta.position] = block
            self.blocks.append(block)
        elif delta.kind in {"tool_delta", "tool_end"}:
            pending = self.tools.get(delta.position)
            if pending is None or pending.closed:
                raise StreamError("Messages conversion received an invalid tool lifecycle")
            pending.closed = delta.kind == "tool_end"
            block = pending
        elif delta.kind == "text":
            block = _PendingBlock(closed=True)
            self.blocks.append(block)
        elif delta.kind == "reasoning_text":
            raise UnsupportedReasoningError()
        else:
            raise StreamError("unsupported Messages ordering delta")
        block.deltas.append(delta)
        self.size += self._size(delta)
        if self.size > self.limit:
            raise StreamError("Messages pending block buffer exceeds size limit")
        ready = []
        while self.blocks:
            front = self.blocks[0]
            while front.deltas:
                item = front.deltas.popleft()
                self.size -= self._size(item)
                ready.append(item)
            if not front.closed:
                break
            self.blocks.popleft()
        return ready


def _completed(completer: AnswerCompleter, events: Iterable[SSEEvent]) -> list[SSEEvent]:
    return [complete for event in events for complete in completer.feed(event)]


class StreamTranscoder:
    """Translate complete SSE events as transport bytes arrive.

    ``finish`` is mandatory at upstream EOF and rejects interrupted streams.
    Calling code must not emit a successful terminal event after an exception.
    """

    def __init__(
        self,
        source: Protocol | str,
        target: Protocol | str,
        *,
        messages_usage_policy: str = "strict",
        max_pending_bytes: int = 8 * 1024 * 1024,
        response_transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        public_reasoning: bool = False,
        tool_name_transform: Callable[[str], str] | None = None,
        max_stream_bytes: int = 32 * 1024 * 1024,
        max_stream_items: int = 1024,
        max_tool_argument_bytes: int = 8 * 1024 * 1024,
        delta_transform: DeltaTransform | None = None,
        request_context: dict[str, Any] | None = None,
        tool_policy: BoundToolPolicy | None = None,
        text_logprobs: bool = False,
        max_top_logprobs: int | None = None,
        omit_reasoning: bool = False,
        decoder: LenientDecoder | None = None,
    ) -> None:
        """``decoder`` replaces the strict reading of the provider's stream."""
        self.source = Protocol(source)
        self.target = Protocol(target)
        if messages_usage_policy not in {"strict", "deferred"}:
            raise ValueError("messages_usage_policy must be strict or deferred")
        if max_pending_bytes <= 0:
            raise ValueError("max_pending_bytes must be positive")
        cross_messages = self.target == Protocol.MESSAGES and self.source != Protocol.MESSAGES
        if cross_messages and messages_usage_policy == "strict":
            raise StreamError(
                "incremental Messages output needs input_tokens at stream start; this source reports usage later"
            )
        self.order = _MessagesOrder(max_pending_bytes) if cross_messages else None
        self.lenient = decoder
        self.completer = None if decoder is None else AnswerCompleter(self.source)
        self.parser = SSEParser(errors="strict" if decoder is None else "replace")
        #: The start of a body that is not a stream; None once events were seen.
        self.plain: bytearray | None = None if decoder is None else bytearray()
        #: Whether the server ignored ``stream: true``; None until the first visible byte.
        self.reads_whole: bool | None = None
        limit = max_top_logprobs if max_top_logprobs is not None else (request_context or {}).get("top_logprobs")
        self.decoder: StreamDecoder = decoder or StreamDecoder(
            self.source,
            public_reasoning=public_reasoning,
            text_logprobs=text_logprobs,
            max_top_logprobs=limit,
            omit_reasoning=omit_reasoning,
        )
        if request_context is not None and self.source == self.target:
            raise ValueError("request_context requires translated Responses output")
        self.encoder = StreamEncoder(
            self.target,
            response_transform=response_transform,
            public_reasoning=public_reasoning,
            request_context=request_context,
            text_logprobs=text_logprobs,
            check_arguments=decoder is None,
        )
        self.tool_name_transform = tool_name_transform
        self.delta_transform = delta_transform
        self.tool_policy = tool_policy
        self._terminal = b""
        self._closed = False
        self.has_payload = False
        self.limits = StreamLimits(max_stream_bytes, max_stream_items, max_tool_argument_bytes)

    def feed(self, chunk: bytes) -> bytes:
        if self._closed:
            raise StreamError("stream already finished")
        self.limits.consume(chunk)
        if self.plain is not None:
            self.plain += chunk
            if self.reads_whole is None and (start := bytes(self.plain).lstrip()):
                self.reads_whole = start[:1] in (b"{", b"<")
            if self.reads_whole is not False:
                return b""
            chunk, self.plain = bytes(self.plain), None
        return self._translate(self._parse(chunk))

    def _parse(self, chunk: bytes) -> list[SSEEvent]:
        try:
            events = self.parser.feed(chunk)
        except (UnicodeError, ValueError) as exc:
            raise StreamError(str(exc)) from exc
        return events if self.completer is None else _completed(self.completer, events)

    def _translate(self, events: Iterable[SSEEvent]) -> bytes:
        output = bytearray()
        for event in events:
            self.limits.observe(event)
            for decoded in self.decoder.feed(event):
                if self.tool_policy is not None:
                    self.tool_policy.observe_delta(decoded)
                if decoded.kind == "tool_start" and self.tool_name_transform is None:
                    try:
                        _check_function_names((decoded.call_name,), self.target)
                    except ConversionError as exc:
                        raise StreamError("upstream function name is not portable to the target") from exc
                if decoded.kind == "tool_start" and self.tool_name_transform is not None:
                    try:
                        decoded = replace(decoded, name=self.tool_name_transform(decoded.call_name))
                    except ConversionError as exc:
                        raise StreamError("upstream function alias cannot be restored") from exc
                for delta in self.order.feed(decoded) if self.order else [decoded]:
                    if self.delta_transform is not None:
                        try:
                            transformed = self.delta_transform(delta)
                        except ConversionError as exc:
                            raise StreamError(str(exc)) from exc
                        deltas = [transformed] if isinstance(transformed, Delta) else list(transformed)
                    else:
                        deltas = [delta]
                    for item in deltas:
                        for encoded in self.encoder.feed(item):
                            if (
                                item.kind in {"tool_start", "reasoning_text"}
                                or item.kind == "text"
                                and bool(item.text)
                                or encoded.event == "response.output_item.added"
                                and item.kind == "tool_end"
                            ):
                                self.has_payload = True
                            wire = encode_sse(encoded.event, encoded.data, id=encoded.id)
                            if item.kind == "finish":
                                self._terminal += wire
                            else:
                                output.extend(wire)
        return bytes(output)

    def finish(self) -> bytes:
        if self._closed:
            raise StreamError("stream already finished")
        tail = b""
        if self.completer is not None:
            # Some servers close without the blank line that ends an event.
            answer = (
                answer_events(json_answer(bytes(self.plain)), self.source)
                if self.plain
                else [*self._parse(b"\n\n"), *self.completer.finish()]
            )
            tail = self._translate(answer)
        try:
            self.parser.finish(strict=True)
        except ValueError as exc:
            raise StreamError(str(exc)) from exc
        if self.decoder.only_done_missing:
            tail += self._translate([SSEEvent("message", "[DONE]")])
        self.decoder.finish()
        self.encoder.finish()
        self._closed = True
        return tail + self._terminal


class _LifecycleValidator:
    """Check native stream lifecycle without interpreting feature payloads.

    With ``tolerant``, deviations that no coding CLI minds are accepted: missing or
    repeated sequence numbers and a missing ``response.created``.
    """

    def __init__(self, protocol: Protocol | str, *, tolerant: bool = False) -> None:
        self.protocol = Protocol(protocol)
        self.tolerant = tolerant
        self.started = False
        self.ended = False
        self.sequence = -1
        self.open_items: set[int] = set()
        self.seen_items: set[int] = set()
        self.finished_choices: set[int] = set()
        self.finish_reasons: dict[int, str] = {}
        self.usage_postludes: set[int] = set()
        self.choices: set[int] = set()
        self.stop_reason = False
        self.saw_trailing_done = False
        self.truncated = False
        # An upstream-reported failure in the client's own protocol. It is
        # forwarded verbatim (not replaced by a gateway error) and ends the
        # stream; only that protocol's own failure epilogue may follow it.
        self.upstream_error = False

    def _upstream_failure(self, body: dict[str, Any], kind: str | None) -> None:
        if self.protocol == Protocol.RESPONSES:
            self._check_sequence(body)
            if kind == "response.failed":
                response = body.get("response")
                if (
                    not (self.started or self.tolerant)
                    or not isinstance(response, dict)
                    or response.get("status") != "failed"
                ):
                    raise StreamError("Responses failure event disagrees with lifecycle")
                self.ended = True
            elif self.upstream_error:
                raise StreamError("duplicate upstream Responses error event")
        else:
            if not isinstance(body.get("error"), dict):
                raise StreamError("upstream stream error has no error object")
            # Messages has no epilogue after `error`; Chat may end with [DONE].
            self.ended = self.protocol == Protocol.MESSAGES
        self.upstream_error = True

    def _check_sequence(self, body: dict[str, Any]) -> None:
        if self.tolerant or "sequence_number" not in body:  # Some compatible servers do not number events.
            return
        sequence = self._index(body, "sequence_number")
        if sequence <= self.sequence:
            raise StreamError("Responses sequence_number did not increase")
        self.sequence = sequence

    def _index(self, body: dict[str, Any], field: str) -> int:
        value = body.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise StreamError(f"invalid native stream {field}")
        return value

    def feed(self, event: SSEEvent) -> None:
        if self.ended:
            if (
                self.protocol != Protocol.CHAT
                and event.event == "message"
                and event.data == "[DONE]"
                and not self.saw_trailing_done
            ):
                self.saw_trailing_done = True
                return
            raise StreamError("event after stream completion")
        if self.protocol == Protocol.CHAT and event.data == "[DONE]":
            if self.upstream_error:
                self.ended = True
                return
            if not self.started or not self.choices or self.choices != self.finished_choices:
                raise StreamError("Chat stream ended before all choices finished")
            self.ended = True
            return
        try:
            body = decode_json(event.data)
        except (ValueError, TypeError, RecursionError) as exc:
            raise StreamError("native stream event is not valid JSON") from exc
        if not isinstance(body, dict):
            raise StreamError("native stream event must be an object")
        kind = body.get("type")
        if (
            event.event == "error"
            or kind == "error"
            or self.protocol != Protocol.RESPONSES
            and body.get("error") is not None
        ):
            self._upstream_failure(body, "error")
            return
        if self.protocol == Protocol.RESPONSES and kind == "response.failed" and event.event in {"message", kind}:
            self._upstream_failure(body, kind)
            return
        if self.upstream_error:
            raise StreamError("event after an upstream stream error")
        if self.protocol == Protocol.CHAT:
            choices = body.get("choices")
            if not isinstance(choices, list):
                raise StreamError("native Chat event requires choices")
            for choice in choices:
                if not isinstance(choice, dict):
                    raise StreamError("invalid native Chat choice")
                index = self._index(choice, "index")
                if index in self.finished_choices:
                    if self.tolerant:
                        continue
                    delta = choice.get("delta")
                    if (
                        isinstance(delta, dict)
                        and set(delta) <= {"role", "content"}
                        and delta.get("role") in (None, "assistant")
                        and delta.get("content") in (None, "")
                        and choice.get("finish_reason") == self.finish_reasons[index]
                        and isinstance(body.get("usage"), dict)
                        and index not in self.usage_postludes
                    ):
                        self.usage_postludes.add(index)
                        continue
                    raise StreamError("Chat delta after choice completion")
                self.choices.add(index)
                if choice.get("finish_reason") is not None:
                    self.finished_choices.add(index)
                    self.finish_reasons[index] = choice["finish_reason"]
                    if choice["finish_reason"] == "length":
                        self.truncated = True
            self.started = True
            return
        if not isinstance(kind, str) or event.event not in {"message", kind}:
            raise StreamError("native event/data type mismatch")
        if self.protocol == Protocol.MESSAGES:
            if kind == "ping":
                return
            if kind == "message_start":
                if self.started:
                    raise StreamError("duplicate message_start")
                self.started = True
                return
            if not self.started:
                raise StreamError("Messages event before message_start")
            if kind in {"content_block_start", "content_block_delta", "content_block_stop"}:
                index = self._index(body, "index")
                if kind == "content_block_start":
                    if index in self.seen_items or self.stop_reason:
                        raise StreamError("duplicate or late content block")
                    self.seen_items.add(index)
                    self.open_items.add(index)
                elif index not in self.open_items:
                    raise StreamError("Messages event without an open content block")
                elif kind == "content_block_stop":
                    self.open_items.remove(index)
            elif kind == "message_delta":
                delta = body.get("delta")
                if not isinstance(delta, dict):
                    raise StreamError("invalid Messages delta")
                if delta.get("stop_reason") is not None:
                    self.stop_reason = True
                    if delta.get("stop_reason") == "max_tokens":
                        self.truncated = True
            elif kind == "message_stop":
                if self.open_items or not self.stop_reason:
                    raise StreamError("Messages stopped before content/stop reason completed")
                self.ended = True
            return
        if not kind.startswith("response."):
            return  # Provider notices such as keepalives and rate limits.
        self._check_sequence(body)
        if self.tolerant and kind != "response.created":
            self.started = True
        if kind == "response.created":
            if self.started:
                raise StreamError("duplicate response.created")
            self.started = True
        elif not self.started:
            if kind != "response.queued":
                raise StreamError("Responses event before response.created")
        elif kind == "response.output_item.added":
            index = self._index(body, "output_index")
            if index in self.seen_items:
                raise StreamError("duplicate Responses output item")
            self.seen_items.add(index)
            self.open_items.add(index)
        elif kind == "response.output_item.done":
            index = self._index(body, "output_index")
            if index in self.seen_items and index not in self.open_items:
                raise StreamError("duplicate Responses output item")
            self.seen_items.add(index)  # The finished item is whole, announced or not.
            self.open_items.discard(index)
        elif kind in {"response.completed", "response.incomplete"}:
            response = body.get("response")
            expected = "completed" if kind == "response.completed" else "incomplete"
            cut_off = self.tolerant and expected == "incomplete"
            if self.open_items and not cut_off or not isinstance(response, dict) or response.get("status") != expected:
                raise StreamError("Responses terminal event disagrees with lifecycle")
            if (
                kind == "response.incomplete"
                and isinstance(response.get("incomplete_details"), dict)
                and response["incomplete_details"].get("reason") == "max_output_tokens"
            ):
                self.truncated = True
            self.ended = True

    def finish(self) -> None:
        if not self.ended and not self.upstream_error:
            raise StreamError("stream ended before its terminal event")


class StreamValidator:
    """Validate native SSE framing/lifecycle while preserving feature payloads.

    Unlike cross-protocol decoding, native forwarding can carry thinking,
    multimodal and hosted-tool events without interpreting their contents.

    With ``tolerant``, for the coding CLIs, a whole JSON answer becomes a stream, small
    deviations are accepted and missing fields are added (:mod:`protoverta.native_answer`).
    """

    def __init__(
        self,
        protocol: Protocol | str,
        *,
        max_stream_bytes: int = 32 * 1024 * 1024,
        max_stream_items: int = 1024,
        max_tool_argument_bytes: int = 8 * 1024 * 1024,
        event_guard: Callable[[SSEEvent], object] | None = None,
        tolerant: bool = False,
    ) -> None:
        self.parser = SSEParser(errors="replace" if tolerant else "strict")
        #: The body of a server that ignored ``stream: true``; None once events were seen.
        self.plain: bytearray | None = bytearray() if tolerant else None
        self.reads_whole = False
        self.completer = AnswerCompleter(protocol) if tolerant else None
        self.decoder = _LifecycleValidator(protocol, tolerant=tolerant)
        self.limits = StreamLimits(max_stream_bytes, max_stream_items, max_tool_argument_bytes)
        self._terminal = b""
        self._closed = False
        self.event_guard = event_guard

    def feed(self, chunk: bytes) -> bytes:
        if self._closed:
            raise StreamError("stream already finished")
        self.limits.consume(chunk)
        if self.plain is not None:
            self.plain += chunk
            if not self.reads_whole:
                start = bytes(self.plain).lstrip()
                self.reads_whole = start.startswith(b"{")
            if self.reads_whole or not start:
                return b""
            chunk, self.plain = bytes(self.plain), None
        return self._forward(self._parse(chunk))

    def _parse(self, chunk: bytes) -> list[SSEEvent]:
        try:
            events = self.parser.feed(chunk)
        except (UnicodeError, ValueError) as exc:
            raise StreamError(str(exc)) from exc
        return events if self.completer is None else _completed(self.completer, events)

    def _forward(self, events: Iterable[SSEEvent]) -> bytes:
        output = bytearray()
        for event in events:
            self.limits.observe(event)
            if self.completer is not None and self.decoder.ended:
                continue  # Nothing after the end changes the answer.
            self.decoder.feed(event)
            if self.event_guard is not None:
                try:
                    self.event_guard(event)
                except StreamError:
                    raise
                except ValueError as exc:
                    # Reported as a stream error, because the SSE headers may already be sent.
                    raise StreamError(f"native stream guard rejected an event: {type(exc).__name__}") from exc
            wire = encode_sse(event.event, event.data, id=event.id)
            if self.decoder.ended:
                self._terminal += wire
            else:
                output.extend(wire)
        return bytes(output)

    def finish(self) -> bytes:
        if self._closed:
            raise StreamError("stream already finished")
        tail = b""
        if self.plain is not None and self.plain.strip():
            events = native_events(json_answer(bytes(self.plain)), self.decoder.protocol)
            tail = self._forward(events if self.completer is None else _completed(self.completer, events))
        elif self.completer is not None:
            # The last event may lack its blank line.
            tail = self._forward([*self._parse(b"\n\n"), *self.completer.finish()])
        try:
            self.parser.finish(strict=True)
        except (UnicodeError, ValueError) as exc:
            raise StreamError(str(exc)) from exc
        self.decoder.finish()
        self._closed = True
        return tail + self._terminal
