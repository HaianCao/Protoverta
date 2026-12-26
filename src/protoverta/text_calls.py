"""Tool calls that a model wrote into its answer as text.

Open models are trained on several notations for tool calls. When a server does
not recognize the notation, the call arrives as text, the CLI takes it for the
final answer and the work stops halfway. The model cannot correct this, because
its turn is over. :class:`TextCalls` reads the notations by their shape, never
by the name of a model or provider.

Text that only talks about tool calls must stay text. A call is therefore
accepted only when it names a declared tool, its input is a complete JSON
object, and nothing but calls follows it until the end of the answer.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

Call = tuple[str, str]

_WRAPPER = (
    r"<[|｜]?/?(?:[\w-]+:)?(?:tool|function)[▁_]calls?(?:[▁_]section)?(?:[▁_](?:begin|end))?[|｜]?>"
    r"|\[/?TOOL_CALLS\]"
)
_OPENING = re.compile(
    r"(?<!`)(?:<[|｜]?(?:[\w-]+:)?(?:tool|function)[▁_]calls?(?:[▁_]section)?(?:[▁_]begin)?[|｜]?>"
    r"|\[TOOL_CALLS\]|<function=|<(?:[\w-]+:)?invoke\s)"
)
#: Text at the end that may still become an opening when more arrives.
_UNFINISHED = re.compile(r"(?:<[^<>\s]{0,40}|\[[A-Z_]{0,11}|`)$")
_SKIPPED = re.compile(rf"(?:\s+|{_WRAPPER}|<\|\w+\|>)+")
#: What can follow the opening of a real call.
_PLAUSIBLE = re.compile(rf"(?:\s|{_WRAPPER})*(?:$|[\[{{<]|[\w.:/-]+\s*(?:$|[<\[]))")
_CLOSING = re.compile(r"</(?:[\w-]+:)?(?:tool_calls?|function_calls?|function|invoke)>|[▁_]end[|｜]>")
_VISIBLE = re.compile(r"\S")
_SEPARATOR = r"(?:<\|tool_call_argument_begin\|>|<｜tool▁sep｜>|\[ARGS\])"
_NAMED = re.compile(rf"(?:function\s*<｜tool▁sep｜>)?([\w.:/-]+)\s*(?:{_SEPARATOR}\s*)?(?:```(?:json)?\s*)?(?=\{{)")
_FENCE_END = re.compile(r"\s*```")
_FUNCTION = re.compile(r"<function=([^>\s]+)>(.*?)</function>(?=\s*(?:<|\[|$))", re.DOTALL)
_INVOKE = re.compile(
    r"""<((?:[\w-]+:)?)invoke\s+name=["']([^"']+)["']\s*>(.*?)</\1invoke>(?=\s*(?:<|\[|$))""", re.DOTALL
)
_PARAMETER = re.compile(r"\s*<parameter=([^>\s]+)>(.*?)</parameter>(?=\s*(?:<parameter=|$))", re.DOTALL)
_NAMED_PARAMETER = re.compile(
    r"""\s*<((?:[\w-]+:)?)parameter\s+name=["']([^"']+)["'][^>]*>(.*?)</\1parameter>(?=\s*(?:<\1parameter\s|$))""",
    re.DOTALL,
)
_KEYED = re.compile(r"([\w.:/-]+)(?=\s*(?:<arg_key>|</))")
_KEYED_PARAMETER = re.compile(
    r"\s*<arg_key>([^<]*)</arg_key>\s*<arg_value>(.*?)</arg_value>(?=\s*(?:<arg_key>|</))", re.DOTALL
)
_KEYED_END = re.compile(r"\s*(?=</)")


def _typed(value: str, schema: Any) -> Any:
    """A parameter written as bare text, in the type the tool declares."""
    kinds = schema.get("type") if isinstance(schema, dict) else None
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if "string" in kinds or kinds == [None]:
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _unwrapped(value: str) -> str:
    """Without the one line break that sets a value apart from its tags."""
    return value.removeprefix("\n").removesuffix("\n")


def _pairs(parameter: re.Pattern[str], text: str, position: int = 0) -> tuple[list[tuple[str, str]], int]:
    """Names and values that follow each other directly, and where they end.

    Read one by one: a single expression for all of them, or a search for each
    start, takes far too long when a closing tag is missing.
    """
    pairs = []
    while found := parameter.match(text, position):
        pairs.append((found[found.re.groups - 1], found[found.re.groups]))
        position = found.end()
    return pairs, position


class _NotACall(ValueError):
    """The text does not read as tool calls from start to end."""


class TextCalls:
    """``find_tool`` returns the declared name a model meant, or None.

    ``schemas`` holds the declared input schema of each tool; the notations
    without JSON need it to tell the text ``1`` from the number.
    """

    def __init__(self, find_tool: Callable[[str], str | None], schemas: Mapping[str, Any]) -> None:
        self.find_tool = find_tool
        self.schemas = schemas
        #: Text from the first possible opening on, not yet shown to the client.
        self.held = ""
        self.opened = False
        #: Where the last closing tag in the held text ends, and how far it was searched.
        self.closed = self.searched = 0

    def feed(self, text: str) -> str:
        """The part of the text so far that is certainly not a tool call."""
        self.held += text
        shown = ""
        while self.held:
            if not self.opened:
                found = _OPENING.search(self.held)
                if found is None:
                    unfinished = _UNFINISHED.search(self.held)
                    cut = unfinished.start() if unfinished else len(self.held)
                    shown, self.held = shown + self.held[:cut], self.held[cut:]
                    return shown
                shown, self.held = shown + self.held[: found.start()], self.held[found.start() :]
                self.opened, self.closed, self.searched = True, 0, 0
            if self._may_be_calls():
                return shown
            # Only the opening is ruled out; a later one may be real.
            end = _OPENING.match(self.held)
            cut = end.end() if end else 1
            shown, self.held, self.opened = shown + self.held[:cut], self.held[cut:], False
        return shown

    def _may_be_calls(self) -> bool:
        opening = _OPENING.match(self.held)
        if opening is not None and opening[0][-1] in ">]" and not _PLAUSIBLE.match(self.held, opening.end()):
            return False
        # Only what is new is searched, so that long input stays cheap.
        for closing in _CLOSING.finditer(self.held, max(self.closed, self.searched - 40)):
            self.closed = closing.end()
        self.searched = len(self.held)
        following = _VISIBLE.search(self.held, self.closed) if self.closed else None
        return following is None or following[0] in "<["

    def release(self) -> str:
        """Give up on the held text; it is an ordinary part of the answer."""
        text, self.held, self.opened = self.held, "", False
        return text

    def finish(self) -> list[Call]:
        """The calls the answer ended with; the held text is then used up."""
        if not self.opened:
            return []
        try:
            calls = self._read(self.held)
        except (ValueError, RecursionError):
            return []
        self.release()
        return calls

    def _read(self, text: str) -> list[Call]:
        calls: list[Call] = []
        position = 0
        while True:
            skipped = _SKIPPED.match(text, position)
            position = skipped.end() if skipped else position
            if position == len(text):
                break
            found, position = self._next(text, position)
            calls += found
        if not calls:
            raise _NotACall
        return calls

    def _next(self, text: str, position: int) -> tuple[list[Call], int]:
        if text[position] in "[{":
            value, end = json.JSONDecoder().raw_decode(text, position)
            return [self._from_json(item) for item in (value if isinstance(value, list) else [value])], end
        if function := _FUNCTION.match(text, position):
            return [self._from_tags(function[1], _PARAMETER, function[2])], function.end()
        if invoke := _INVOKE.match(text, position):
            return [self._from_tags(invoke[2], _NAMED_PARAMETER, invoke[3])], invoke.end()
        if named := _NAMED.match(text, position):
            value, end = json.JSONDecoder().raw_decode(text, named.end())
            fence = _FENCE_END.match(text, end) if "```" in named[0] else None
            return [self._call(named[1], value)], fence.end() if fence else end
        if keyed := _KEYED.match(text, position):
            pairs, end = _pairs(_KEYED_PARAMETER, text, keyed.end())
            if closing := _KEYED_END.match(text, end):
                return [self._from_pairs(keyed[1], pairs)], closing.end()
        raise _NotACall

    def _from_json(self, value: Any) -> Call:
        if not isinstance(value, dict):
            raise _NotACall
        if isinstance(value.get("function"), dict):
            value = value["function"]
        name = value.get("name", value.get("function"))
        keys = [key for key in ("arguments", "parameters", "input") if key in value]
        arguments = value[keys[0]] if keys else {}
        return self._call(name, json.loads(arguments) if isinstance(arguments, str) else arguments)

    def _from_tags(self, name: str, parameter: re.Pattern[str], text: str) -> Call:
        pairs, end = _pairs(parameter, text)
        if text[end:].strip():
            raise _NotACall
        return self._from_pairs(name, pairs)

    def _from_pairs(self, name: str, pairs: list[tuple[str, str]]) -> Call:
        known = self.find_tool(name)
        schema = self.schemas.get(known or "")
        properties = schema.get("properties") if isinstance(schema, dict) else None
        properties = properties if isinstance(properties, dict) else {}
        return self._call(
            name, {key.strip(): _typed(_unwrapped(value), properties.get(key.strip())) for key, value in pairs}
        )

    def _call(self, name: Any, arguments: Any) -> Call:
        known = self.find_tool(name) if isinstance(name, str) else None
        if known is None or not isinstance(arguments, dict):
            raise _NotACall
        return known, json.dumps(arguments, ensure_ascii=False)


class LeadingThoughts:
    """Splits off reasoning written as ``<think>...</think>`` before the answer."""

    _OPEN = re.compile(r"\s*<(think|thinking|thought)>")
    _MAYBE = re.compile(r"\s*(?:<[a-z]{0,8})?$")

    def __init__(self) -> None:
        self.held = ""
        self.tag = ""
        #: Whether everything that follows is the answer.
        self.over = False
        #: Whether the blank lines between reasoning and answer are still to come.
        self.gap = False

    def feed(self, text: str) -> tuple[str, str]:
        """New reasoning and new answer text."""
        if self.over:
            text = text.lstrip() if self.gap else text
            self.gap = self.gap and not text
            return "", text
        self.held += text
        if not self.tag:
            opening = self._OPEN.match(self.held)
            if opening is None:
                return ("", "") if self._MAYBE.match(self.held) else ("", self._end())
            self.tag, self.held = opening[1], self.held[opening.end() :]
            text = self.held
        closing = f"</{self.tag}>"
        end = self.held.find(closing, max(0, len(self.held) - len(text) - len(closing)))
        if end < 0:
            return "", ""
        thought, answer = self.held[:end], self.held[end + len(closing) :].lstrip()
        self.held, self.over, self.gap = "", True, not answer
        return thought, answer

    def _end(self) -> str:
        text, self.held, self.over = self.held, "", True
        return text

    def release(self) -> str:
        """Text still held when the answer goes on or ends; unfinished reasoning is all there is."""
        return "" if self.over else self._end()
