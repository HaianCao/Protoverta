"""Incremental UTF-8 Server-Sent Events framing primitives.

Protocol-specific event translation belongs in later codec modules. This
parser does not assume that a network read aligns with an SSE line or event.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass

#: Room for a complete answer in one event, such as ``response.completed`` with a large file in it.
MAX_EVENT_CHARS = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """One server-sent event: its ``event`` name, ``data`` text and optional ``id``."""

    event: str
    data: str
    id: str | None = None


class SSEParser:
    """Incremental server-sent-events parser; feed it arbitrary byte chunks and receive complete events."""

    def __init__(self, *, max_event_chars: int = MAX_EVENT_CHARS, errors: str = "strict") -> None:
        if max_event_chars <= 0:
            raise ValueError("max_event_chars must be positive")
        self._max_event_chars = max_event_chars
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors)
        self._started = False
        self._line: list[str] = []
        self._pending_cr = False
        self._event_type = ""
        self._data: list[str] = []
        self._id: str | None = None
        self._event_chars = 0

    def _dispatch(self) -> list[SSEEvent]:
        if not self._data:
            self._event_type = ""
            self._event_chars = 0
            return []
        event = SSEEvent(self._event_type or "message", "\n".join(self._data), self._id)
        self._event_type = ""
        self._data = []
        self._event_chars = 0
        # Some servers keep the connection open with empty data; no API gives it a meaning.
        return [event] if event.data.strip() else []

    def _process_line(self) -> list[SSEEvent]:
        line = "".join(self._line)
        self._line.clear()
        if not line:
            return self._dispatch()
        if line.startswith(":"):
            return []
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event_type = value
        elif field == "data":
            self._data.append(value)
        elif field == "id" and "\x00" not in value:
            self._id = value
        return []

    def _extend_line(self, text: str) -> None:
        if text:
            self._line.append(text)
        self._event_chars += len(text)
        if self._event_chars > self._max_event_chars:
            raise ValueError("SSE event exceeds size limit")

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        text = self._decoder.decode(chunk)
        if text and not self._started:
            self._started = True
            text = text.removeprefix("\ufeff")
        if self._pending_cr and text:
            self._pending_cr = False
            text = text.removeprefix("\n")
        if "\r" in text:
            # The other half of a CRLF at the end may be in the next chunk.
            self._pending_cr = text.endswith("\r")
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        *lines, rest = text.split("\n")
        events: list[SSEEvent] = []
        for line in lines:
            self._extend_line(line)
            events += self._process_line()
        self._extend_line(rest)
        return events

    def finish(self, *, strict: bool = False) -> list[SSEEvent]:
        remaining = self._decoder.decode(b"", final=True)
        if remaining:
            self._line.append(remaining)
        incomplete = bool(self._line or self._data or self._event_type)
        # An EOF without a blank line is an incomplete event, not completion.
        self._line.clear()
        self._data = []
        self._event_type = ""
        self._event_chars = 0
        if strict and incomplete:
            raise ValueError("SSE stream ended with an incomplete event")
        return []


def encode_sse(event: str, data: str, *, id: str | None = None) -> bytes:
    """Encode one server-sent event as bytes (multi-line data becomes several ``data:`` lines)."""
    if not event or any(char in event for char in "\r\n\x00"):
        raise ValueError("invalid SSE event name")
    lines = [f"event: {event}"]
    if id is not None:
        if any(char in id for char in "\r\n\x00"):
            raise ValueError("invalid SSE event ID")
        lines.append(f"id: {id}")
    lines.extend("data: " + part for part in data.split("\n"))
    return ("\n".join(lines) + "\n\n").encode("utf-8")
