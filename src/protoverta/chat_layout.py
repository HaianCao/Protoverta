"""Rearrange client history into the shape the target API can hold.

Every API but Responses wants the results of a turn directly after its calls,
and refuses empty messages. An interrupted turn, or parallel calls that a CLI
stores one by one, break that. Chat also stores assistant text beside its tool
calls rather than in order, and a tool message holds text only. Because the CLI
resends its whole history, one such turn would block every later request too.

Only client profiles enable this. Strict conversion keeps rejecting these turns.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from difflib import get_close_matches

from .core import Part, Turn

_MEDIA = {"image", "document"}
_LONGEST_REFUSAL = 300
_MOST_NAMES = 40


def _answered_in_place(turns: list[Turn]) -> bool:
    """Whether each turn's results directly follow its calls."""
    waiting: set[str] = set()
    for turn in turns:
        results = {part.call_id for part in turn.parts if part.kind == "tool_result"}
        if results - waiting or waiting and not results:
            return False
        waiting -= results
        waiting |= {part.call_id for part in turn.parts if part.kind == "tool_call"}
    return not waiting


def pair_results(turns: list[Turn]) -> list[Turn]:
    """Put the results of every assistant turn directly after it.

    A remark made while results are outstanding joins the turn with the calls,
    so a history that ends with a result still does.
    """
    if _answered_in_place(turns):
        return turns
    results = {part.call_id: part for turn in turns for part in turn.parts if part.kind == "tool_result"}
    called = {part.call_id for turn in turns for part in turn.parts if part.kind == "tool_call"}
    paired: list[Turn] = []
    asking = Turn("assistant")
    waiting: set[str] = set()
    for turn in turns:
        waiting -= {part.call_id for part in turn.parts if part.kind == "tool_result"}
        rest = [part for part in turn.parts if part.kind != "tool_result" or part.call_id not in called]
        calls = [part.call_id for part in turn.parts if part.kind == "tool_call"]
        if turn.role == "assistant" and waiting and not calls:
            asking.parts[:0] = rest
            continue
        if rest:
            paired.append(replace(turn, parts=rest))
        if calls:
            asking = paired[-1]
            waiting.update(call_id for call_id in calls if call_id in results)
            paired.append(Turn("user", [results[call_id] for call_id in calls if call_id in results]))
    return [turn for turn in paired if turn.parts]


def name_tools(turns: list[Turn], names: list[str]) -> list[Turn]:
    """Add the real tool names to a CLI's answer to a call of a tool that does not exist.

    The CLI only repeats the wrong name, and a model that learns nothing from
    that repeats the call.
    """
    unknown = {
        part.call_id: part.name
        for turn in turns
        for part in turn.parts
        if part.kind == "tool_call" and part.name not in names
    }

    def explained(part: Part) -> Part:
        name = unknown.get(part.call_id) if part.kind == "tool_result" else None
        # The length and the name tell the refusal from a result of a tool offered earlier.
        if not name or part.result_parts or len(part.text) > _LONGEST_REFUSAL or name not in part.text:
            return part
        closest = get_close_matches(name, names, n=_MOST_NAMES, cutoff=0)
        return replace(part, text=f"{part.text}\n[There is no tool named {name}. Tools: {', '.join(closest)}]")

    if not unknown or not names:
        return turns
    return [replace(turn, parts=[explained(part) for part in turn.parts]) for turn in turns]


def _is_blank(part: Part) -> bool:
    return part.kind == "text" and not part.text.strip()


def drop_blank_text(turns: list[Turn]) -> list[Turn]:
    """Leave out text without content, and turns that hold nothing else."""
    kept = []
    for turn in turns:
        parts = [
            replace(part, result_parts=[item for item in part.result_parts if not _is_blank(item)] or None)
            if part.result_parts
            else part
            for part in turn.parts
            if not _is_blank(part)
        ]
        if parts:
            kept.append(replace(turn, parts=parts))
    return kept or turns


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
