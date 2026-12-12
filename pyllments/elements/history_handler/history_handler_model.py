from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, List, Optional, Union

import param

from pyllments.base.model_base import Model
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.payloads.message.parts import has_media
from pyllments.payloads.structured.summary_contract import (
    build_summary_request,
    is_summary_artifact,
    summary_artifact_entry_ids,
)
from pyllments.runtime.scheduler import schedule_task

from .history_projection import (
    HistoryEntry,
    ProjectionContext,
    TierInterval,
    normalize_projection_tiers,
    payload_token_count,
    project_payload,
    prompt_size,
    repair_tool_pairs,
    resolve_tier_interval,
    validate_tool_pairs,
)
from .checkpoint import CheckpointPlan, StaleCheckpoint
from .history_store import (
    HistoryRecord,
    HistoryStore,
    SQLiteHistoryStore,
    dict_to_payload,
    new_entry_id,
    payload_to_dict,
    payload_to_record,
    record_to_payload,
)

SupportedPayload = Union[MessagePayload, ToolUsePayload]


class HistoryHandlerModel(Model):
    """
    Raw history ledger with token-tiered projection for context emission.

    Stores original payloads in ``history``. Context and summarization candidates are
    derived at emit time. Optional persistence uses a pluggable HistoryStore.
    """

    history_token_limit = param.Integer(
        default=32000,
        bounds=(1, None),
        doc="Max raw tokens retained in the history ledger.",
    )
    history = param.ClassSelector(class_=deque, default=deque())
    history_token_count = param.Integer(default=0, bounds=(0, None))

    context_token_limit = param.Integer(
        default=16000,
        bounds=(0, None),
        doc="Max projected tokens emitted on context_output.",
    )
    outside_tokens = param.Integer(
        default=0,
        bounds=(0, None),
        doc=(
            "What each request sends besides this window (system prompt, context, "
            "tool schemas), estimated. A provider's reported input counts the whole "
            "request, so a window sized from it (the G7 anchor) subtracts this."
        ),
    )
    projection_tiers = param.Dict(
        default=None,
        allow_None=True,
        doc="Numeric tier boundaries -> {payload_type: projector}.",
    )
    trim_to_fraction = param.Number(
        default=None,
        allow_None=True,
        bounds=(0.05, 1.0),
        doc=(
            "When set, the context window's first message stays fixed and moves only "
            "when a user message starts a turn and the window has outgrown "
            "context_token_limit: then it is cut to this fraction of the limit, opening "
            "on a user message. Within a turn the window only grows, so a provider's "
            "prompt cache and the turn's reasoning stay valid. Unset, the window slides "
            "forward one message at a time."
        ),
    )
    summary_token_threshold = param.Integer(
        default=8000,
        bounds=(0, None),
        doc="Raw entries older than this token distance from newest are eligible for summarization.",
    )

    tokenizer_model = param.String(default="gpt-4o")

    persist = param.Boolean(default=False)
    db_path = param.String(default=None)

    def __init__(self, history_store: Optional[HistoryStore] = None, **params):
        super().__init__(**params)
        self._tier_intervals: List[TierInterval] = normalize_projection_tiers(
            self.projection_tiers,
            self.context_token_limit,
        )
        self._last_summary_candidate_entry_ids: List[str] = []

        self._history_store: Optional[HistoryStore] = history_store
        if self.persist and self._history_store is None:
            self._history_store = SQLiteHistoryStore(db_path=self.db_path, name=self.name)

        self._pending_delete_ids: List[str] = []
        self._pending_append_records: List[HistoryRecord] = []
        self._sync_tasks: set[asyncio.Task[Any]] = set()
        self._next_seq = 0
        self._window_start_seq = 0
        self._anchor_floor_seq = 0
        self._note: Optional[HistoryEntry] = None
        self._turn = 0
        self._loading = False
        self._store_load_task = None
        self._context_limit_getter = None
        self._active_model_getter = None
        self._managed_by_flow = False
        # Only prefetch when a loop is already running. Workers construct
        # elements from sync code; an orphan task on a new unused loop hangs
        # await_store_ready forever.
        if self._history_store is not None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._store_load_task = self._schedule_task(self.hydrate_from_store())

    @staticmethod
    def _schedule_task(coro):
        return schedule_task(coro)

    def _refresh_tier_intervals(self):
        self._tier_intervals = normalize_projection_tiers(
            self.projection_tiers,
            self.context_token_limit,
        )

    @param.depends("projection_tiers", "context_token_limit", watch=True)
    def _on_projection_config_changed(self):
        self._refresh_tier_intervals()

    async def hydrate_from_store(self):
        """Load persisted raw records into memory, estimating missing counts and repairing broken tool pairs."""
        if self._history_store is None:
            return
        entries: List[HistoryEntry] = []
        for record in await self._history_store.load_records():
            payload = record_to_payload(record)
            if payload is None:
                continue
            payload_tokens = getattr(getattr(payload, "model", None), "tokens", None)
            if isinstance(payload_tokens, int) and payload_tokens > 0:
                raw_tokens = payload_tokens
            elif record.raw_token_count > 0:
                raw_tokens = record.raw_token_count
                if hasattr(payload.model, "tokens"):
                    payload.model.tokens = raw_tokens
                    if hasattr(payload.model, "tokens_source") and payload.model.tokens_source is None:
                        payload.model.tokens_source = "estimated"
            else:
                raw_tokens = payload_token_count(payload, self.tokenizer_model)
            entries.append(
                HistoryEntry(
                    payload=payload,
                    raw_token_count=raw_tokens,
                    timestamp=record.timestamp,
                    entry_id=record.entry_id,
                    summarized=record.summarized,
                    metadata=record.metadata,
                )
            )
        entries, repair_stats = repair_tool_pairs(entries, tokenizer_model=self.tokenizer_model)
        if repair_stats["synthesized_results"] or repair_stats["dropped_orphans"]:
            if self.logger:
                self.logger.warning(
                    "Repaired loaded history tool pairs: synthesized_results={} dropped_orphans={}",
                    repair_stats["synthesized_results"],
                    repair_stats["dropped_orphans"],
                )
        for entry in entries:
            self._append_to_memory(entry, persist=False)

    async def await_store_ready(self):
        """Wait for startup hydration, or run it now if it was not scheduled."""
        if self._store_load_task is not None:
            await self._store_load_task
            return
        await self.hydrate_from_store()

    def _wrap_payload(self, payload: SupportedPayload) -> Optional[HistoryEntry]:
        if isinstance(payload, ToolUsePayload) and not payload.model.tool_calls:
            return None
        raw_tokens = payload_token_count(payload, self.tokenizer_model)
        if raw_tokens == 0 and isinstance(payload, ToolUsePayload):
            return None
        if getattr(payload, "finished", True) and not getattr(payload, "sealed", False):
            if hasattr(payload, "finish"):
                payload.finish()
        ts = float(payload.model.timestamp)
        return HistoryEntry(
            payload=payload,
            raw_token_count=raw_tokens,
            timestamp=ts,
            entry_id=new_entry_id(),
        )

    def _effective_active_model(self) -> Optional[str]:
        if self._active_model_getter is not None:
            return self._active_model_getter()
        return None

    def _effective_context_limit(self) -> int:
        if self._context_limit_getter is not None:
            override = self._context_limit_getter()
            if override is not None:
                return int(override)
        return int(self.context_token_limit)

    def _effective_history_limit(self) -> int:
        ctx = self._effective_context_limit()
        return max(int(self.history_token_limit), ctx * 2) if self._context_limit_getter is not None else int(self.history_token_limit)

    def export_records(self) -> List[dict[str, Any]]:
        """Serialize the ledger (with tokens and usage) for Flow cache storage.

        The window's state travels with it: the first entry in the window carries
        ``window_start``, and an entry the window shows differently carries its
        ``view``, so a ledger loaded from these records sends the same bytes.
        """
        exported: List[dict[str, Any]] = []
        if self._note is not None:
            note = payload_to_dict(
                self._note.payload,
                entry_id=self._note.entry_id,
                raw_token_count=self._note.raw_token_count,
            )
            note["note"] = True
            exported.append(note)
        # The floor's own entry may have left at the move: the newest before it
        # marks the same place.
        floor_seq = max(
            (entry.seq for entry in self.history if entry.seq <= self._anchor_floor_seq),
            default=None,
        )
        for entry in self.history:
            record = payload_to_record(
                entry.entry_id,
                entry.payload,
                entry.raw_token_count,
                entry.summarized,
                metadata=entry.metadata,
            )
            if record is None:
                continue
            item = {
                "entry_id": record.entry_id,
                "timestamp": record.timestamp,
                "payload_type": record.payload_type,
                "payload_data": record.payload_data,
                "raw_token_count": record.raw_token_count,
                "summarized": record.summarized,
                "metadata": dict(record.metadata or {}),
            }
            if entry.seq == self._window_start_seq:
                item["window_start"] = True
            if entry.seq == floor_seq:
                item["anchor_floor"] = True
            if entry.view is not None:
                item["view"] = payload_to_dict(
                    entry.view, entry_id=entry.entry_id, raw_token_count=entry.view_tokens
                )
            exported.append(item)
        return exported

    def validate_tool_pairs(self) -> None:
        """Assert every assistant tool call in memory has a matching result and no orphans (G12)."""
        validate_tool_pairs(list(self.history))

    def _effective_tier_intervals(self) -> List[TierInterval]:
        ctx = self._effective_context_limit()
        if ctx != self.context_token_limit:
            return normalize_projection_tiers(self.projection_tiers, ctx)
        return self._tier_intervals

    def load_records(self, records: List[dict[str, Any]]) -> dict[str, int]:
        """Replace in-memory history from cached record dicts, never hydrating tokens as 0."""
        self.history = deque()
        self.history_token_count = 0
        self._next_seq = 0
        self._window_start_seq = 0
        self._turn = 0
        self._pending_append_records.clear()
        self._pending_delete_ids.clear()
        self._last_summary_candidate_entry_ids.clear()

        entries: List[HistoryEntry] = []
        window_start_id: Optional[str] = None
        anchor_floor_id: Optional[str] = None
        views: dict[str, tuple[Any, int]] = {}
        self._note = None
        self._anchor_floor_seq = 0
        for raw in records or []:
            if isinstance(raw, dict) and raw.get("note"):
                note = dict_to_payload(raw)
                self._note = HistoryEntry(
                    payload=note,
                    raw_token_count=int(raw.get("raw_token_count") or payload_token_count(note, self.tokenizer_model)),
                    timestamp=float(raw.get("timestamp") or 0.0),
                    entry_id=str(raw.get("entry_id") or new_entry_id()),
                )
                continue
            if isinstance(raw, dict):
                if raw.get("anchor_floor"):
                    anchor_floor_id = str(raw.get("entry_id") or "")
                if raw.get("window_start"):
                    window_start_id = str(raw.get("entry_id") or "")
                if raw.get("view"):
                    view = dict_to_payload(raw["view"])
                    views[str(raw.get("entry_id") or "")] = (
                        view,
                        int(raw["view"].get("raw_token_count") or payload_token_count(view, self.tokenizer_model)),
                    )
            if isinstance(raw, HistoryRecord):
                record = raw
            elif isinstance(raw, dict):
                record = HistoryRecord(
                    entry_id=str(raw.get("entry_id") or new_entry_id()),
                    timestamp=float(raw.get("timestamp") or 0.0),
                    payload_type=str(raw.get("payload_type") or ""),
                    payload_data=dict(raw.get("payload_data") or {}),
                    raw_token_count=int(raw.get("raw_token_count") or 0),
                    summarized=bool(raw.get("summarized", False)),
                    metadata=dict(raw.get("metadata") or {}),
                )
            else:
                continue
            payload = record_to_payload(record)
            if payload is None:
                continue
            payload_tokens = getattr(getattr(payload, "model", None), "tokens", None)
            if isinstance(payload_tokens, int) and payload_tokens > 0:
                raw_tokens = payload_tokens
            elif record.raw_token_count > 0:
                raw_tokens = record.raw_token_count
                if hasattr(payload.model, "tokens"):
                    payload.model.tokens = raw_tokens
                    if hasattr(payload.model, "tokens_source") and payload.model.tokens_source is None:
                        payload.model.tokens_source = "estimated"
            else:
                raw_tokens = payload_token_count(payload, self.tokenizer_model)
            entries.append(
                HistoryEntry(
                    payload=payload,
                    raw_token_count=raw_tokens,
                    timestamp=record.timestamp,
                    entry_id=record.entry_id,
                    summarized=record.summarized,
                    metadata=record.metadata,
                )
            )

        entries, repair_stats = repair_tool_pairs(entries, tokenizer_model=self.tokenizer_model)
        if repair_stats["synthesized_results"] or repair_stats["dropped_orphans"]:
            if self.logger:
                self.logger.warning(
                    "Repaired loaded history tool pairs: synthesized_results={} dropped_orphans={}",
                    repair_stats["synthesized_results"],
                    repair_stats["dropped_orphans"],
                )
        self._loading = True
        try:
            for entry in entries:
                self._append_to_memory(entry, persist=False)
        finally:
            self._loading = False
        for entry in self.history:
            if entry.entry_id in views:
                entry.view, entry.view_tokens = views[entry.entry_id]
        start = next((entry for entry in self.history if entry.entry_id == window_start_id), None)
        floor = next((entry for entry in self.history if entry.entry_id == anchor_floor_id), None)
        if floor is not None:
            self._anchor_floor_seq = floor.seq
        if start is not None:
            self._window_start_seq = start.seq
        elif self.history:
            # Records from before the window was exported: cut it once, as a new turn would.
            self._move_window_start()
        self.param.trigger("history")
        return repair_stats

    def _append_to_memory(self, entry: HistoryEntry, persist: bool = True):
        if (
            getattr(entry.payload, "finished", True)
            and not getattr(entry.payload, "sealed", False)
            and hasattr(entry.payload, "finish")
        ):
            entry.payload.finish()
        history_limit = self._effective_history_limit()
        if entry.raw_token_count > history_limit:
            if self.logger:
                self.logger.warning(
                    "History entry token count ({}) exceeds history_token_limit ({}); keeping entry.",
                    entry.raw_token_count,
                    history_limit,
                )

        starts_turn = _is_user_message(entry.payload)
        if starts_turn:
            self._start_turn()
        entry.turn = self._turn

        deleted_entries: List[HistoryEntry] = []
        while self.history and self.history_token_count + entry.raw_token_count > history_limit:
            popped = self.history.popleft()
            self.history_token_count -= popped.raw_token_count
            deleted_entries.append(popped)

        self._next_seq += 1
        entry.seq = self._next_seq
        self.history.append(entry)
        self.history_token_count += entry.raw_token_count
        if starts_turn and not self._loading:
            self._move_window_start()

        if persist and self._history_store is not None and not self._managed_by_flow:
            for deleted in deleted_entries:
                self._pending_delete_ids.append(deleted.entry_id)
            record = payload_to_record(
                entry.entry_id,
                entry.payload,
                entry.raw_token_count,
                entry.summarized,
                metadata=entry.metadata,
            )
            if record is not None:
                self._pending_append_records.append(record)
            self._track_sync_task(self._schedule_task(self._sync_store()))

    def _track_sync_task(self, task: Any) -> None:
        if isinstance(task, asyncio.Task):
            self._sync_tasks.add(task)
            task.add_done_callback(self._sync_tasks.discard)

    def _drain_pending_store_ops(self) -> tuple[List[str], List[HistoryRecord]]:
        delete_ids = self._pending_delete_ids.copy()
        append_records = self._pending_append_records.copy()
        self._pending_delete_ids.clear()
        self._pending_append_records.clear()
        return delete_ids, append_records

    async def _apply_store_ops(self, delete_ids: List[str], append_records: List[HistoryRecord]) -> None:
        if not self._history_store:
            return
        if append_records:
            await self._history_store.append_records(append_records)
        if delete_ids:
            await self._history_store.delete_records(delete_ids)

    async def flush_store(self):
        """Await all in-flight sync tasks and apply any remaining pending store writes."""
        while True:
            pending = [t for t in list(self._sync_tasks) if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
        delete_ids, append_records = self._drain_pending_store_ops()
        await self._apply_store_ops(delete_ids, append_records)

    async def _sync_store(self):
        if not self._history_store:
            return
        delete_ids, append_records = self._drain_pending_store_ops()
        if not delete_ids and not append_records:
            return

        try:
            await self._apply_store_ops(delete_ids, append_records)
        except Exception as e:
            if self.logger:
                self.logger.error(f"Error syncing history store: {e}")

    def update_history(self, entry: HistoryEntry):
        self._append_to_memory(entry, persist=True)

    def load_entries(self, entries: List[SupportedPayload]):
        for payload in entries:
            wrapped = self._wrap_payload(payload)
            if wrapped is not None:
                self.update_history(wrapped)
        self.param.trigger("history")

    def _start_turn(self):
        """A user message starts a turn; nothing earlier changes until the window moves."""
        self._turn += 1

    def load_message(self, message: MessagePayload):
        self.load_entries([message])

    def load_tool_use(self, tool_use: ToolUsePayload):
        self.load_entries([tool_use])

    def mark_summary_candidates_summarized(self, entry_ids: List[str]):
        """Mark raw ledger entries covered by an accepted summary artifact."""
        id_set = set(entry_ids)
        for entry in self.history:
            if entry.entry_id in id_set:
                entry.summarized = True
        if self._history_store is not None and entry_ids:
            self._track_sync_task(self._schedule_task(self._mark_summarized_async(entry_ids)))

    async def _mark_summarized_async(self, entry_ids: List[str]):
        if self._history_store is None:
            return
        try:
            await self._history_store.mark_summarized(entry_ids)
        except Exception as e:
            if self.logger:
                self.logger.error(f"Error marking summarized records: {e}")

    def _entries_newest_first(self) -> List[HistoryEntry]:
        return list(reversed(self.history))

    def _project_entry(
        self,
        entry: HistoryEntry,
        token_distance: int,
        entry_index: int,
        remaining_budget: Optional[int],
    ) -> tuple[Any, int]:
        if self.trim_to_fraction is not None:
            # A fixed-start window shows each entry as it was fixed at the last move.
            if entry.view is not None:
                return entry.view, entry.view_tokens
            return entry.payload, entry.raw_token_count
        # A sliding window moves at every request, so earlier turns are shown as
        # their tier and without reasoning each time.
        interval = resolve_tier_interval(token_distance, self._effective_tier_intervals())
        ctx = ProjectionContext(
            tier_start=interval.start,
            tier_end=interval.end,
            token_distance_from_newest=token_distance,
            entry_index=entry_index,
            tokenizer_model=self.tokenizer_model,
            remaining_context_budget=remaining_budget,
        )
        projected = project_payload(entry.payload, interval, ctx)
        if entry.turn < self._turn and isinstance(projected, MessagePayload) and projected.model.reasoning:
            projected = projected.without_reasoning()
        # Unchanged by its tier, the payload was counted when it entered the ledger.
        if projected is entry.payload:
            return projected, entry.raw_token_count
        return projected, payload_token_count(projected, self.tokenizer_model)

    def _select_context_entries(self) -> List[tuple[HistoryEntry, Any]]:
        context_limit = self._effective_context_limit()
        if not self.history or context_limit <= 0:
            return []
        if self.trim_to_fraction is not None:
            return self._select_fixed_start_window()

        selected: List[tuple[HistoryEntry, Any]] = []
        cumulative_distance = 0
        projected_total = 0

        for entry_index, entry in enumerate(self._entries_newest_first()):
            if entry.seq < self._window_start_seq:
                break
            distance = cumulative_distance
            remaining = context_limit - projected_total
            projected, projected_tokens = self._project_entry(
                entry, distance, entry_index, remaining
            )

            if selected and projected_total + projected_tokens > context_limit:
                break
            if not selected and projected_tokens > context_limit:
                selected.append((entry, projected))
                break

            selected.append((entry, projected))
            projected_total += projected_tokens
            cumulative_distance += entry.raw_token_count

        selected.reverse()
        return selected

    def _project_newest_first(self, entries: List[HistoryEntry]) -> List[tuple[HistoryEntry, Any, int]]:
        """(entry, projection, projected tokens) for ``entries``, newest first."""
        context_limit = self._effective_context_limit()
        projected_entries = []
        cumulative_distance = 0
        projected_total = 0
        for entry_index, entry in enumerate(reversed(entries)):
            remaining = context_limit - projected_total
            projected, projected_tokens = self._project_entry(
                entry, cumulative_distance, entry_index, remaining
            )
            projected_entries.append((entry, projected, projected_tokens))
            projected_total += projected_tokens
            cumulative_distance += entry.raw_token_count
        return projected_entries

    def _window_prompt_size(self, projected_newest_first: List[tuple[HistoryEntry, Any, int]]) -> int:
        """Window prompt size by the G7 anchor rule (last real usage + delta since).

        Only a reply sent after the window last moved anchors; before that, and
        without one, the size is the sum of the shown entries and the note.
        """
        chronological = list(reversed(projected_newest_first))
        fresh = next(
            (index for index, (entry, _, _) in enumerate(chronological) if entry.seq > self._anchor_floor_seq),
            None,
        )
        if fresh is not None:
            size, mode = prompt_size(
                [proj for _, proj, _ in chronological[fresh:]],
                model=self._effective_active_model(),
                tokenizer_model=self.tokenizer_model,
            )
            if mode == "anchored":
                return max(0, size - self.outside_tokens)
        note_tokens = self._note.raw_token_count if self._note is not None else 0
        return note_tokens + sum(tokens for _, _, tokens in projected_newest_first)

    def _select_fixed_start_window(self) -> List[tuple[HistoryEntry, Any]]:
        """Everything from the window's fixed start; a tighter per-run limit slices without mutating it."""
        window = [entry for entry in self.history if entry.seq >= self._window_start_seq]
        projected = self._project_newest_first(window)
        context_limit = self._effective_context_limit()
        current_size = self._window_prompt_size(projected)
        if context_limit < self.context_token_limit and current_size > context_limit:
            raw_total = sum(t for _, _, t in projected)
            scale = (current_size / raw_total) if (current_size > raw_total and raw_total > 0) else 1.0
            kept = 0
            total = 0.0
            for _, _, tokens in projected:
                eff = tokens * scale
                if kept and total + eff > context_limit:
                    break
                kept += 1
                total += eff
            start = len(window) - kept
            user_start = next(
                (i for i in range(start, len(window)) if _is_user_message(window[i].payload)),
                None,
            )
            if user_start is None:
                # Never slice mid-turn onto a tool result or notice whose call was dropped.
                user_start = next(
                    (i for i in range(start - 1, -1, -1) if _is_user_message(window[i].payload)),
                    None,
                )
            if user_start is not None:
                start = user_start
            window = window[start:]
            projected = self._project_newest_first(window)
        return [(entry, proj) for entry, proj, _ in reversed(projected)]

    def _move_window_start(self):
        """
        At a turn's start, cut a window that has outgrown the base limit (using G7 anchor).

        The fallback when the host wrote no checkpoint: the window is cut to
        ``trim_to_fraction`` and what falls out is simply dropped. Per-run
        ``RunShape.history_tokens`` tighter than ``context_token_limit`` is applied
        read-only in ``_select_fixed_start_window`` so it never permanently drops
        history for later runs.
        """
        if self.trim_to_fraction is None or self.context_token_limit <= 0:
            return
        seq = self._cut_seq(self.trim_to_fraction)
        if seq is not None:
            self._set_window_start(seq)

    def _current_window_size(self) -> int:
        window = [entry for entry in self.history if entry.seq >= self._window_start_seq]
        return self._window_prompt_size(self._project_newest_first(window))

    def _cut_seq(self, fraction: float, *, when_over: float = 1.0, force: bool = False) -> Optional[int]:
        """Where the window would start if cut to ``fraction`` of its limit, opening on a
        user message; None while it is within ``when_over`` of its limit (unless
        ``force``) or cannot shrink."""
        window = [entry for entry in self.history if entry.seq >= self._window_start_seq]
        newest_first = self._project_newest_first(window)
        current_size = self._window_prompt_size(newest_first)
        if current_size <= self.context_token_limit * when_over and not force:
            return None

        target = self.context_token_limit * fraction
        raw_total = sum(tokens for _, _, tokens in newest_first)
        if raw_total == 0:
            # Anchored overflow with zero raw estimate: advance past at least one turn.
            next_user = next(
                (i for i in range(1, len(window)) if _is_user_message(window[i].payload)),
                None,
            )
            return window[next_user].seq if next_user is not None else None
        scale = (current_size / raw_total) if current_size > raw_total else 1.0
        kept = 0
        total = float(self._note.raw_token_count) if self._note is not None else 0.0
        for _, _, tokens in newest_first:
            eff = tokens * scale
            if kept and total + eff > target:
                break
            kept += 1
            total += eff
        start = len(window) - kept
        user_start = next(
            (index for index in range(start, len(window)) if _is_user_message(window[index].payload)),
            None,
        )
        if user_start is None:
            # None after the cut: open on the last one before it, if the window still fits.
            for index in range(start - 1, -1, -1):
                if _is_user_message(window[index].payload):
                    tokens_from_there = sum(t * scale for _, _, t in newest_first[: len(window) - index])
                    if tokens_from_there <= self.context_token_limit:
                        user_start = index
                    break
        if user_start is None:
            # A window opens on a user message or not at all: a turn bigger than the
            # limit is cut when the next user message starts a turn.
            return None
        seq = window[user_start].seq
        return seq if seq != self._window_start_seq else None

    def plan_checkpoint(
        self, fraction: float = 0.4, *, when_over: float = 1.0, force: bool = False
    ) -> Optional[CheckpointPlan]:
        """Where a checkpoint would cut the window to ``fraction`` of its limit.

        None while the window is within ``when_over`` of its limit (unless
        ``force``): a host that checkpoints between turns asks with, say, 0.8, so
        the next turn never reaches the plain cut. The host writes a note covering
        what the cut leaves out, then calls :meth:`apply_checkpoint`.
        """
        if self.trim_to_fraction is None or self.context_token_limit <= 0:
            return None
        seq = self._cut_seq(fraction, when_over=when_over, force=force)
        if seq is None:
            return None
        window = [entry for entry in self.history if entry.seq >= self._window_start_seq]
        dropped = [entry for entry in window if entry.seq < seq]
        kept = [entry for entry in window if entry.seq >= seq]
        return CheckpointPlan(
            made_at=self._ledger_mark(),
            start_seq=seq,
            dropped_entries=len(dropped),
            dropped_tokens=sum(entry.raw_token_count for entry in dropped),
            kept_turns=sum(1 for entry in kept if _is_user_message(entry.payload)),
        )

    def _ledger_mark(self) -> tuple[int, int, int]:
        """Changes whenever an entry is added or leaves, or the window moves."""
        return (self._next_seq, len(self.history), self._window_start_seq)

    def apply_checkpoint(self, note: str | MessagePayload, plan: CheckpointPlan) -> None:
        """Start the window at ``plan`` with ``note`` before it, replacing any earlier note.

        The note is a system message in the ``note`` band: it sums up everything
        before the window, so what the cut leaves out is not lost.
        """
        payload = note if isinstance(note, MessagePayload) else MessagePayload(
            role="system", content=str(note), band="note"
        )
        if payload.model.band != "note":
            raise ValueError("A checkpoint note is a message in the 'note' band")
        if plan.made_at != self._ledger_mark():
            raise StaleCheckpoint("The history changed since this checkpoint was planned")
        payload.finish()
        self._note = HistoryEntry(
            payload=payload,
            raw_token_count=payload_token_count(payload, self.tokenizer_model),
            timestamp=float(payload.model.timestamp),
            entry_id=new_entry_id(),
            turn=self._turn,
        )
        # Every turn already in the ledger is earlier than the one about to start.
        self._set_window_start(plan.start_seq, current_turn=self._turn + 1)
        self.param.trigger("history")

    def _set_window_start(self, seq: int, *, current_turn: Optional[int] = None) -> None:
        """Move the window's first entry: the one moment earlier turns may change.

        Window-lifetime messages of earlier turns leave, and each earlier entry
        still in the window is fixed as the model will see it until the next
        move: its projection tier, without reasoning, images and documents as
        their text lines.
        """
        current = self._turn if current_turn is None else current_turn
        moved = seq != self._window_start_seq
        self._window_start_seq = seq
        if not moved:
            return
        # A reply from before the move measured the old window; it no longer anchors.
        self._anchor_floor_seq = self._next_seq
        leaving = [
            entry for entry in self.history
            if entry.turn < current and _lives_for_window(entry.payload)
        ]
        if leaving:
            ids = {id(entry) for entry in leaving}
            self.history = deque(entry for entry in self.history if id(entry) not in ids)
            self.history_token_count = sum(entry.raw_token_count for entry in self.history)
            if self._history_store is not None and not self._managed_by_flow:
                self._pending_delete_ids.extend(entry.entry_id for entry in leaving)
        self._freeze_views(current)

    def _freeze_views(self, current_turn: int) -> None:
        intervals = self._effective_tier_intervals()
        distance = 0
        for entry in reversed(self.history):
            if entry.seq < self._window_start_seq:
                break
            if entry.turn >= current_turn:
                distance += entry.raw_token_count
                continue
            interval = resolve_tier_interval(distance, intervals)
            context = ProjectionContext(
                tier_start=interval.start,
                tier_end=interval.end,
                token_distance_from_newest=distance,
                entry_index=0,
                tokenizer_model=self.tokenizer_model,
            )
            view = project_payload(entry.payload, interval, context)
            if isinstance(view, MessagePayload) and view.model.reasoning:
                view = view.without_reasoning()
            if isinstance(view, MessagePayload) and has_media(view.model.parts):
                # Images and documents stay until a move, then their text lines stand in.
                view = view.with_parts(None)
            if view is entry.payload:
                entry.view, entry.view_tokens = None, 0
            else:
                entry.view = view
                entry.view_tokens = payload_token_count(view, self.tokenizer_model)
            distance += entry.raw_token_count

    def tighten_window(self, fraction: float = 0.5) -> bool:
        """Advance the window start to roughly ``fraction`` of its current turns, opening on a user message.

        Used on round-0 ``ContextTooLongError`` before any output (2i). Returns True
        when at least one earlier turn was dropped, False when only the current turn
        remains and the window cannot shrink further.
        """
        window = [entry for entry in self.history if entry.seq >= self._window_start_seq]
        user_indices = [
            idx for idx, entry in enumerate(window) if _is_user_message(entry.payload)
        ]
        if len(user_indices) <= 1:
            return False
        drop_turns = max(1, int(len(user_indices) * (1.0 - max(0.0, min(0.95, fraction)))))
        target_turn_idx = min(drop_turns, len(user_indices) - 1)
        new_start_seq = window[user_indices[target_turn_idx]].seq
        if new_start_seq <= self._window_start_seq:
            return False
        self._set_window_start(new_start_seq)
        return True

    def drop_trailing_turn_notices(self) -> None:
        """Remove trailing turn-lifetime notices before re-emitting a retried round-0 notice."""
        removed = False
        while self.history and _lives_for_window(self.history[-1].payload):
            popped = self.history.pop()
            self.history_token_count = max(0, self.history_token_count - popped.raw_token_count)
            removed = True
        if removed:
            self.param.trigger("history")

    def get_context_payloads(self) -> List[Any]:
        window = [projected for _, projected in self._select_context_entries()]
        if self._note is not None and self.trim_to_fraction is not None:
            return [self._note.payload, *window]
        return window

    @property
    def note(self) -> Optional[MessagePayload]:
        """The checkpoint note shown before the window, if one was written."""
        return self._note.payload if self._note is not None else None

    def _collect_summary_candidates(self) -> tuple[List[Any], List[str]]:
        if not self.history or self.summary_token_threshold <= 0:
            return [], []

        entries_chronological = list(self.history)
        cumulative_from_newest = 0
        distances: List[int] = [0] * len(entries_chronological)

        for i in range(len(entries_chronological) - 1, -1, -1):
            distances[i] = cumulative_from_newest
            cumulative_from_newest += entries_chronological[i].raw_token_count

        candidates: List[Any] = []
        candidate_entry_ids: List[str] = []
        for entry, distance in zip(entries_chronological, distances):
            if _lives_for_window(entry.payload):
                continue
            if distance >= self.summary_token_threshold and not entry.summarized:
                candidates.append(entry.payload)
                candidate_entry_ids.append(entry.entry_id)
        return candidates, candidate_entry_ids

    def get_summary_candidate_payloads(self) -> List[Any]:
        """Return raw candidate payloads (legacy helper). Prefer :meth:`get_summary_request`."""
        candidates, candidate_entry_ids = self._collect_summary_candidates()
        if candidates:
            self._last_summary_candidate_entry_ids = candidate_entry_ids
        return candidates

    def get_summary_request(self) -> Optional[StructuredPayload]:
        """Build a summarization request for eligible unsummarized ledger spans."""
        candidates, candidate_entry_ids = self._collect_summary_candidates()
        if not candidates:
            return None
        self._last_summary_candidate_entry_ids = candidate_entry_ids
        return build_summary_request(
            source_payloads=candidates,
            source_entry_ids=candidate_entry_ids,
        )

    def accept_summary_artifact(self, artifact: Any):
        import time

        entry_ids_to_mark: List[str] = []

        if is_summary_artifact(artifact):
            data = artifact.model.data or {}
            wrapped = HistoryEntry(
                payload=artifact,
                raw_token_count=max(1, payload_token_count(artifact, self.tokenizer_model)),
                timestamp=float(data.get("timestamp") or time.time()),
                entry_id=new_entry_id(),
            )
            entry_ids_to_mark = summary_artifact_entry_ids(artifact)
        elif self._is_supported_payload(artifact):
            wrapped = self._wrap_payload(artifact)
            if self._last_summary_candidate_entry_ids:
                entry_ids_to_mark = list(self._last_summary_candidate_entry_ids)
                self._last_summary_candidate_entry_ids = []
        elif hasattr(artifact, "model"):
            ts = getattr(artifact.model, "timestamp", None) or time.time()
            wrapped = HistoryEntry(
                payload=artifact,
                raw_token_count=max(1, payload_token_count(artifact, self.tokenizer_model)),
                timestamp=float(ts),
                entry_id=new_entry_id(),
            )
        else:
            wrapped = None

        if wrapped is not None:
            self.update_history(wrapped)
        if entry_ids_to_mark:
            self.mark_summary_candidates_summarized(entry_ids_to_mark)
        self.param.trigger("history")

    @staticmethod
    def _is_supported_payload(payload: Any) -> bool:
        return isinstance(payload, (MessagePayload, ToolUsePayload))

    def get_context_entries_for_view(self) -> List[HistoryEntry]:
        return [entry for entry, _ in self._select_context_entries()]


def _is_user_message(payload: Any) -> bool:
    return isinstance(payload, MessagePayload) and payload.model.role == "user"


def _lives_for_window(payload: Any) -> bool:
    return isinstance(payload, MessagePayload) and payload.model.lifetime == "window"
