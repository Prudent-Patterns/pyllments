"""
Token-tiered payload projection for HistoryHandler.

History stores raw payloads; context emission applies numeric tier boundaries and
per-payload-type projector callables without mutating stored originals.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Type, Union

from pyllments.common.tokenizers import get_token_len
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.payloads.structured.summary_contract import (
    SUMMARY_ARTIFACT_TYPE,
    summary_artifact_content,
)

# Payload -> projected payload
Projector = Callable[[Any, "ProjectionContext"], Any]

# Tier boundary -> {payload_type: projector}
TierProjectors = Dict[Type, Projector]
ProjectionTiers = Dict[int, TierProjectors]


@dataclass
class HistoryEntry:
    """Internal ledger record; not a public framework payload."""

    payload: Any
    raw_token_count: int
    timestamp: float
    entry_id: str = ""
    summarized: bool = False
    metadata: dict = field(default_factory=dict)
    # The turn it arrived in; a user message starts the next one.
    turn: int = 0
    # Arrival order, assigned by the ledger; the window's fixed start points at one.
    seq: int = 0
    # How the model sees this entry, fixed when the window last moved (its tier,
    # without reasoning); None shows the payload as it arrived.
    view: Any = None
    view_tokens: int = 0


@dataclass
class ProjectionContext:
    """Context passed to tier projectors when building context output."""

    tier_start: int
    tier_end: Optional[int]
    token_distance_from_newest: int
    entry_index: int
    tokenizer_model: str
    remaining_context_budget: Optional[int] = None


@dataclass
class TierInterval:
    """Normalized numeric tier: [start, end) token distance from newest history edge."""

    start: int
    end: Optional[int]
    projectors: TierProjectors = field(default_factory=dict)


def normalize_projection_tiers(
    projection_tiers: Optional[ProjectionTiers],
    context_token_limit: int,
) -> List[TierInterval]:
    """
    Validate and normalize a numeric tier dictionary into sorted intervals.

    Keys are token-distance lower bounds from the newest edge; the first key must be 0.
    """
    if not projection_tiers:
        projection_tiers = default_projection_tiers(context_token_limit)

    if 0 not in projection_tiers:
        raise ValueError("projection_tiers must include key 0 (newest tier).")

    starts = sorted(projection_tiers.keys())
    if any(k < 0 for k in starts):
        raise ValueError("projection_tiers keys must be non-negative integers.")

    intervals: List[TierInterval] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else None
        projectors = projection_tiers.get(start) or {}
        intervals.append(TierInterval(start=start, end=end, projectors=projectors))
    return intervals


def default_projection_tiers(context_token_limit: int) -> ProjectionTiers:
    """Well-chosen defaults: tool responses degrade by age; messages stay unchanged."""
    mid = max(1, int(context_token_limit * 0.50))
    far = max(mid + 1, int(context_token_limit * 0.80))
    return {
        0: {ToolUsePayload: keep_full},
        mid: {ToolUsePayload: abridge_tool_use},
        far: {ToolUsePayload: stub_tool_use},
    }


def resolve_tier_interval(
    token_distance_from_newest: int,
    intervals: List[TierInterval],
) -> TierInterval:
    """Return the tier interval for a given distance from the newest history edge."""
    chosen = intervals[0]
    for interval in intervals:
        if token_distance_from_newest >= interval.start:
            chosen = interval
        else:
            break
    return chosen


def project_payload(
    payload: Any,
    interval: TierInterval,
    context: ProjectionContext,
) -> Any:
    """Apply the projector for this payload type, or identity if none registered."""
    projector = interval.projectors.get(type(payload))
    if projector is None:
        return payload
    return projector(payload, context)


def _reasoning_text(reasoning: Any) -> str:
    if not isinstance(reasoning, dict):
        return ""
    if reasoning.get("provider") == "anthropic":
        return "\n".join(
            str(block.get("thinking") or "")
            for block in reasoning.get("content") or []
            if isinstance(block, dict) and block.get("type") == "thinking" and block.get("thinking")
        )
    return ""


def _estimate_payload_tokens(payload: Any, tokenizer_model: str = "gpt-4o") -> int:
    """Estimate tokens for what the model reads of a payload."""
    if isinstance(payload, MessagePayload):
        parts: list[str] = []
        if payload.model.content:
            parts.append(payload.model.content)
        if payload.model.tool_calls:
            parts.append(json.dumps(payload.model.tool_calls))
        thinking = _reasoning_text(payload.model.reasoning)
        if thinking:
            parts.append(thinking)
        return get_token_len("\n".join(parts), tokenizer_model) if parts else 0
    if isinstance(payload, ToolUsePayload):
        if not payload.model.tool_calls:
            return 0
        text = "\n".join(message.model.content or "" for message in payload.to_messages())
        return get_token_len(text, tokenizer_model)
    if isinstance(payload, StructuredPayload):
        data = payload.model.data or {}
        if data.get("type") == SUMMARY_ARTIFACT_TYPE:
            return get_token_len(summary_artifact_content(payload), tokenizer_model)
        return get_token_len(str(data), tokenizer_model)
    content = getattr(getattr(payload, "model", None), "content", None)
    if isinstance(content, str):
        return get_token_len(content, tokenizer_model)
    return get_token_len(str(payload), tokenizer_model)


def payload_token_count(payload: Any, tokenizer_model: str = "gpt-4o") -> int:
    """Token size of ``payload``, reading ``payload.model.tokens`` when already populated."""
    model = getattr(payload, "model", None)
    stored = getattr(model, "tokens", None) if model is not None else None
    if isinstance(stored, int) and stored > 0:
        return stored
    estimated = _estimate_payload_tokens(payload, tokenizer_model)
    if (
        model is not None
        and not getattr(model, "is_sealed", False)
        and hasattr(model, "tokens")
        and stored is None
        and estimated >= 0
    ):
        if getattr(payload, "finished", True):
            model.tokens = estimated
            if hasattr(model, "tokens_source") and model.tokens_source is None:
                model.tokens_source = "estimated"
    return estimated


def prompt_size(
    payloads: List[Any],
    *,
    model: Optional[str] = None,
    tokenizer_model: str = "gpt-4o",
) -> Tuple[int, str]:
    """
    Estimate the token size of ``payloads`` using the G7 anchor rule.

    If the last assistant reply carries reported provider usage (and matches
    ``model`` when provided), returns ``(last_input + last_output + delta_since, "anchored")``;
    otherwise returns ``(sum(payload_token_count), "estimated")``.
    """
    anchor_index: Optional[int] = None
    anchor_total = 0
    for idx in range(len(payloads) - 1, -1, -1):
        payload = payloads[idx]
        if not isinstance(payload, MessagePayload) or payload.model.role != "assistant":
            continue
        usage = payload.model.usage
        if usage is None or usage.input_tokens <= 0 or usage.estimated:
            continue
        reply_model = payload.model.model_name or usage.item or None
        if model is not None and reply_model != model:
            continue
        anchor_index = idx
        anchor_total = usage.input_tokens + usage.output_tokens
        break

    if anchor_index is not None:
        delta = sum(
            payload_token_count(p, tokenizer_model) for p in payloads[anchor_index + 1 :]
        )
        return anchor_total + delta, "anchored"

    return sum(payload_token_count(p, tokenizer_model) for p in payloads), "estimated"


def check_tool_pairs(entries: List[HistoryEntry]) -> dict[str, int]:
    """Count unpaired assistant tool calls and orphaned tool results without mutating."""
    _, stats = repair_tool_pairs(entries)
    return stats


def validate_tool_pairs(entries: List[HistoryEntry]) -> None:
    """Assert every assistant tool call has a matching result and no orphan results exist (G12)."""
    stats = check_tool_pairs(entries)
    if stats["synthesized_results"] or stats["dropped_orphans"]:
        raise ValueError(
            "Invalid history tool pairs: "
            f"unpaired_calls={stats['synthesized_results']}, "
            f"orphaned_results={stats['dropped_orphans']}"
        )


def repair_tool_pairs(
    entries: List[HistoryEntry],
    *,
    tokenizer_model: str = "gpt-4o",
) -> Tuple[List[HistoryEntry], dict[str, int]]:
    """
    Ensure every assistant tool_call_id has a matching tool result and drop orphans.

    Runs once when history is loaded from a store. Unanswered calls get a
    synthetic failed ToolUsePayload ("Tool call did not complete."); orphaned
    tool results with no open call are dropped.
    """
    from pyllments.elements.history_handler.history_store import new_entry_id

    repaired: List[HistoryEntry] = []
    pending_calls: Dict[str, dict[str, Any]] = {}
    pending_timestamp: float = 0.0
    synthesized = 0
    dropped_orphans = 0

    def _flush_pending() -> None:
        nonlocal synthesized
        if not pending_calls:
            return
        synth = ToolUsePayload(timestamp=pending_timestamp)
        for call_id, call in pending_calls.items():
            fn = call.get("function") or {}
            name = str(fn.get("name") or "tool")
            idx = synth.model.add_proposed_call(
                model_tool_name=name,
                parameters={},
                tool_call_id=call_id,
            )
            synth.model.attach_error(
                idx,
                {
                    "type": "InterruptedToolCall",
                    "message": "Tool call did not complete.",
                    "retryable": False,
                    "details": {},
                },
            )
        synthesized += len(pending_calls)
        pending_calls.clear()
        repaired.append(
            HistoryEntry(
                payload=synth,
                raw_token_count=max(1, payload_token_count(synth, tokenizer_model)),
                timestamp=pending_timestamp,
                entry_id=new_entry_id(),
            )
        )

    for entry in entries:
        payload = entry.payload
        if isinstance(payload, ToolUsePayload):
            records = list(payload.model.tool_calls or [])
            has_ids = any(rec.get("tool_call_id") for rec in records)
            if not has_ids:
                _flush_pending()
                repaired.append(entry)
                continue
            kept_records = []
            for rec in records:
                call_id = rec.get("tool_call_id")
                if call_id and call_id in pending_calls:
                    pending_calls.pop(call_id)
                    kept_records.append(rec)
                elif call_id:
                    dropped_orphans += 1
                else:
                    kept_records.append(rec)
            if not kept_records:
                continue
            if len(kept_records) != len(records):
                trimmed = ToolUsePayload(
                    flow_id=payload.model.flow_id,
                    flow_version=payload.model.flow_version,
                    executor_element_name=payload.model.executor_element_name,
                    status=payload.model.status,
                    tool_calls=kept_records,
                    metadata=dict(payload.model.metadata or {}),
                    timestamp=payload.model.timestamp,
                    updated_at=payload.model.updated_at,
                )
                repaired.append(
                    HistoryEntry(
                        payload=trimmed,
                        raw_token_count=max(1, payload_token_count(trimmed, tokenizer_model)),
                        timestamp=entry.timestamp,
                        entry_id=entry.entry_id,
                        summarized=entry.summarized,
                        metadata=dict(entry.metadata),
                    )
                )
            else:
                repaired.append(entry)
            continue

        if isinstance(payload, MessagePayload) and payload.model.role == "tool":
            call_id = payload.model.tool_call_id
            if call_id:
                if call_id in pending_calls:
                    pending_calls.pop(call_id)
                    repaired.append(entry)
                else:
                    dropped_orphans += 1
                continue

        _flush_pending()
        repaired.append(entry)
        if (
            isinstance(payload, MessagePayload)
            and payload.model.role == "assistant"
            and payload.model.tool_calls
        ):
            pending_timestamp = entry.timestamp
            for call in payload.model.tool_calls:
                if isinstance(call, dict) and call.get("id"):
                    pending_calls[str(call["id"])] = call

    _flush_pending()
    return repaired, {
        "synthesized_results": synthesized,
        "dropped_orphans": dropped_orphans,
    }


def keep_full(payload: Any, context: ProjectionContext) -> Any:
    return payload


def abridge_tool_use(
    payload: ToolUsePayload,
    context: ProjectionContext,
    max_text_chars: int = 500,
) -> ToolUsePayload:
    """Return a copy with truncated tool result text."""
    new_tool_calls: list[dict[str, Any]] = []
    for record in payload.model.tool_calls:
        new_record = dict(record)
        result = new_record.get("result")
        if result and result.get("content"):
            new_content = []
            for item in result["content"]:
                text = item.get("text", "")
                if len(text) > max_text_chars:
                    text = text[:max_text_chars] + "... [truncated]"
                new_content.append({**item, "text": text})
            new_record["result"] = {**result, "content": new_content}
        new_tool_calls.append(new_record)
    return ToolUsePayload(
        tool_calls=new_tool_calls,
        timestamp=payload.model.timestamp,
        status=payload.model.status,
    )


def stub_tool_use(
    payload: ToolUsePayload,
    context: ProjectionContext,
) -> ToolUsePayload:
    """Return a minimal copy preserving tool identity and high-level outcome."""
    stub_calls: list[dict[str, Any]] = []
    for record in payload.model.tool_calls:
        tool_name = record.get("model_tool_name", record.get("tool_name", "tool"))
        status = record.get("status", "completed")
        outcome = status if status in {"failed", "denied"} else "completed"
        stub_calls.append(
            {
                **record,
                "parameters": None,
                "result": {
                    "content": [
                        {"type": "text", "text": f"Tool {tool_name} {outcome}."}
                    ],
                    "raw": None,
                    "metadata": {},
                },
            }
        )
    return ToolUsePayload(
        tool_calls=stub_calls,
        timestamp=payload.model.timestamp,
        status=payload.model.status,
    )
