"""Join characters that a server cut in half between two events.

JavaScript counts an emoji as two characters, so a router that splits text by
length leaves half of it in each event. No UTF-8 encoder accepts such a half,
and strict JSON readers, such as the one of Codex, drop the whole event.
"""

from __future__ import annotations

import re
from typing import Any

_ESCAPED = re.compile(r"\\u[dD][89a-fA-F]")


class HalfCharacters:
    """Joins the halves in the parsed events of one stream."""

    def __init__(self) -> None:
        self.waiting: dict[tuple[str | int, ...], str] = {}

    def concerns(self, raw: str) -> bool:
        """Whether an event with this JSON text may need :meth:`mend`."""
        return bool(self.waiting or _ESCAPED.search(raw))

    def mend(self, value: Any, path: tuple[str | int, ...] = ()) -> Any:
        """A copy without halves; one at the end of a text goes to the next text in the same place."""
        if isinstance(value, dict):
            return {self._text(key, ()): self.mend(item, (*path, key)) for key, item in value.items()}
        if isinstance(value, list):
            return [self.mend(item, (*path, index)) for index, item in enumerate(value)]
        return self._text(value, path) if isinstance(value, str) else value

    def _text(self, text: str, path: tuple[str | int, ...]) -> str:
        first = self.waiting.pop(path, "")
        if first and "\udc00" <= text[:1] <= "\udfff":
            text = first + text
        if path and "\ud800" <= text[-1:] <= "\udbff":
            self.waiting[path], text = text[-1], text[:-1]
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
