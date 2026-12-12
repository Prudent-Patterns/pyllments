"""
A checkpoint: the one moment a fixed-start window changes what came before.

Between checkpoints a window only grows at its end, so every request repeats
the one before it and a provider's prompt cache keeps matching. When it has
outgrown its limit, the host asks the model for a note on everything so far,
as a side request on the conversation as it stands (read from the cache),
then cuts the window with the note in front of it:

    plan = history.plan_checkpoint(0.4)
    if plan:
        reply = await llm.side_request(checkpoint_request(prefix, history))
        history.apply_checkpoint(await reply.model.aget_message(), plan)

The host owns when this happens and what it costs: it holds and charges the
side request like any other.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from pyllments.payloads.message.message_payload import MessagePayload

NOTE_INSTRUCTION = (
    "Write the note that will stand for this conversation so far: the older "
    "part of it is about to leave your context, and only the last {kept_turns} "
    "turn(s) stay word for word after the note. Keep what a reader needs to "
    "carry on: the person's goals, what they asked and decided, facts with "
    "their numbers, names, dates and record links exactly as written, what was "
    "looked up and found, and anything still open. Leave out greetings and "
    "repetition. Write plain prose under 400 words. Do not call any tool: "
    "reply with the note only."
)


class StaleCheckpoint(ValueError):
    """A plan made before the history changed: the note may not cover what it should."""


@dataclass(frozen=True)
class CheckpointPlan:
    """Where a checkpoint cuts the window: the first entry it keeps, and what falls out.

    ``made_at`` marks the history it was planned on; ``apply_checkpoint`` refuses
    it once an entry was added or left, or the window moved.
    """

    made_at: tuple[int, int, int]
    start_seq: int
    dropped_entries: int
    dropped_tokens: int
    kept_turns: int


CACHED_PREFIX_BANDS = ("static", "frozen")


def request_prefix(payloads: Iterable[Any]) -> list[Any]:
    """The leading messages of a request that come before its history: the
    ``static`` and ``frozen`` bands, as last sent (``LLMChatElement.last_request``)."""
    prefix = []
    for payload in payloads:
        if getattr(payload.model, "band", "history") not in CACHED_PREFIX_BANDS:
            break
        prefix.append(payload)
    return prefix


def checkpoint_request(
    prefix: Iterable[Any],
    history: Any,
    plan: CheckpointPlan,
    *,
    instruction: str = NOTE_INSTRUCTION,
) -> list[Any]:
    """The side request that writes a checkpoint note.

    ``prefix`` is what the flow sends before its history (its system prompt and
    context, as the same payloads); then the window as last sent, then the
    instruction as a user message. Everything but the instruction repeats the
    last request, so the provider reads it from its cache.
    """
    model = getattr(history, "model", history)
    ask = MessagePayload(role="user", content=instruction.format(kept_turns=plan.kept_turns))
    return [*prefix, *model.get_context_payloads(), ask]
