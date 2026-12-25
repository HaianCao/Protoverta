"""Read JSON values from a client or model whose shape is not certain."""

from __future__ import annotations

import json
from typing import Any


def dicts(value: Any) -> list[dict[str, Any]]:
    """The objects in ``value``, if it is a list."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def text_or_empty(value: Any) -> str:
    return value if isinstance(value, str) else ""


def as_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
