"""Answers that arrive compressed although nobody asked for it.

Requests ask for uncompressed answers, so that streams can be read event by
event. Some proxies in front of a provider compress them all the same.
"""

from __future__ import annotations

import zlib
from typing import Any, Self

_GZIP_OR_ZLIB = zlib.MAX_WBITS | 32
_PIECE = 64 * 1024


def uncompressed(response: Any) -> Any:
    """The response, or a reader of its content when a proxy compressed it."""
    if isinstance(response, _Uncompressed):
        return response
    headers = getattr(response, "headers", None)
    encoding = headers.get("Content-Encoding") if headers is not None else None
    if not isinstance(encoding, str) or encoding.strip().lower() not in {"gzip", "x-gzip", "deflate"}:
        return response
    return _Uncompressed(response)


class _Uncompressed:
    """Reads never return more than was asked for, however well the content was compressed."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self._inflater = zlib.decompressobj(_GZIP_OR_ZLIB)
        self._more = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def read1(self, size: int = -1) -> bytes:
        limit = size if size is not None and size >= 0 else _PIECE
        while limit:
            packed = self._inflater.unconsumed_tail
            if self._inflater.eof:
                return b""
            if not packed and not self._more:
                packed = getattr(self._response, "read1", self._response.read)(4096)
                if not packed:
                    return b""
            try:
                data = self._inflater.decompress(packed, limit)
            except zlib.error as exc:
                raise OSError(f"unreadable compressed answer: {exc}") from None
            self._more = len(data) == limit
            if data:
                return data
        return b""

    def read(self, size: int = -1) -> bytes:
        wanted = size if size is not None and size >= 0 else None
        pieces = bytearray()
        while wanted is None or len(pieces) < wanted:
            piece = self.read1(_PIECE if wanted is None else wanted - len(pieces))
            if not piece:
                break
            pieces += piece
        return bytes(pieces)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._response.close()
