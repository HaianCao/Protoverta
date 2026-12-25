"""Rearrange client history into the shape Chat Completions can hold.

Chat stores assistant text beside its tool calls rather than in order, and a
tool message holds text only. Coding CLIs routinely produce both: a remark after
a tool call, or a tool that returns a screenshot. Because the CLI resends its
whole history, rejecting such a turn would block every later request too.

Only client profiles enable this. Strict conversion keeps rejecting these turns.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from .core import Part, Turn

_MEDIA = {"image", "document"}


def _split_result(part: Part) -> tuple[Part, list[Part]]:
    """A text-only tool result, plus labelled media for the next user message."""
    media = [item for item in part.result_parts or [] if item.kind in _MEDIA]
    if not media:
        return part, []
    kinds = " and ".join(sorted({item.kind for item in media}))
    note = f"[{kinds} output of this tool call is attached in the next user message]"
    text = part.text + "\n" + note if part.text else note
    label = Part("text", text=f"[{kinds} output of tool call {part.call_id}]")
    return replace(part, text=text, result_parts=None), [label, *media]


def arrange_for_chat(turns: Iterable[Turn]) -> list[Turn]:
    """Move text before tool calls, and media after the complete run of tool results."""
    arranged: list[Turn] = []
    pending: list[Part] = []

    def flush() -> None:
        if pending:
            arranged.append(Turn("user", pending.copy()))
            pending.clear()

    for turn in turns:
        results = [part for part in turn.parts if part.kind == "tool_result"]
        if turn.role == "user" and results:
            # Every tool message must directly follow the calls it answers.
            texts = []
            for result in results:
                text, media = _split_result(result)
                texts.append(text)
                pending.extend(media)
            arranged.append(Turn("user", texts))
            pending.extend(part for part in turn.parts if part.kind != "tool_result")
            continue
        flush()
        if turn.role == "assistant":
            calls = [part for part in turn.parts if part.kind == "tool_call"]
            others = [part for part in turn.parts if part.kind != "tool_call"]
            turn = Turn(turn.role, others + calls)
        arranged.append(turn)
    flush()
    return arranged
