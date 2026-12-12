"""
A checkpoint: the one moment a fixed-start window changes what came before.

Between checkpoints a window only grows at its end, so every request repeats
the one before it and a provider's prompt cache keeps matching. When it has
outgrown its limit, a note on everything so far goes in front of a cut window:

    await history.checkpoint(0.4, when_over=0.8)

The history handler plans the cut, sends the window on ``checkpoint_output``
to what writes notes (a SummarizerElement, whose request repeats the
conversation's last one and is read from the cache), and applies the note
that comes back on ``note_input``. The host owns when this happens and what it
costs: it runs it on the flow as a run of its own (``flow.start(driver=...)``).
"""

from __future__ import annotations

from dataclasses import dataclass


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
