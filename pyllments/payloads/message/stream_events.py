from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pyllments.payloads.message.usage import TurnUsage, Usage


MessageStreamEventType = Literal[
    "token",
    "tool_call_delta",
    "tool_calls_complete",
    "tool_results",
    "done",
    "cancelled",
    "error",
]


@dataclass(frozen=True)
class MessageStreamEvent:
    """
    Provider-neutral streaming event emitted while consuming a message stream.
    """

    type: MessageStreamEventType
    content_delta: str | None = None
    tool_call_delta: dict | None = None
    tool_calls: list[dict] | None = None
    tool_results: list[dict] | None = None
    raw: Any | None = None
    error: str | None = None
    usage: Usage | None = None
    turn_usage: TurnUsage | None = None
    round_index: int | None = None
