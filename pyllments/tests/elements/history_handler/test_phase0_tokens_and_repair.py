"""Phase 0 tests: tokens on payloads, persistence round-trips, never-0 rebuilds, pair repair, and G7 anchor."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from pyllments.elements.history_handler.history_handler_model import HistoryHandlerModel
from pyllments.elements.history_handler.history_projection import (
    HistoryEntry,
    check_tool_pairs,
    prompt_size,
    repair_tool_pairs,
)
from pyllments.elements.history_handler.history_store import (
    HistoryRecord,
    SQLiteHistoryStore,
    new_entry_id,
    payload_to_record,
    record_to_payload,
)
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.payloads.message.usage import usage_from_counts


def test_finished_payloads_carry_tokens_and_source():
    user = MessagePayload(role="user", content="How is my lab trend looking?")
    assert user.model.tokens is not None and user.model.tokens > 0
    assert user.model.tokens_source == "estimated"

    reply_usage = usage_from_counts(
        item="anthropic/claude-haiku-5-5",
        uncached_input=20,
        cache_read=80,
        output=19,
    )
    reply = MessagePayload(
        role="assistant",
        content="Looking steady.",
        usage=reply_usage,
        model_name="anthropic/claude-haiku-5-5",
    )
    assert reply.model.tokens == 19
    assert reply.model.tokens_source == "reported"

    tool = ToolUsePayload(executor_element_name="tools")
    idx = tool.model.add_proposed_call(model_tool_name="lookup", parameters={"q": "a"}, tool_call_id="c1")
    assert tool.model.tokens is None  # not finished yet
    tool.model.attach_result(idx, {"content": [{"type": "text", "text": "prednisone 5mg daily"}]})
    assert tool.finished is True
    assert tool.model.tokens is not None and tool.model.tokens > 0
    assert tool.model.tokens_source == "estimated"

    structured = StructuredPayload(data={"type": "summary", "content": "Patient takes prednisone."})
    assert structured.model.tokens is not None and structured.model.tokens > 0
    assert structured.model.tokens_source == "estimated"


@pytest.mark.asyncio
async def test_store_roundtrip_preserves_tokens_usage_and_model_name():
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteHistoryStore(db_path=str(Path(tmp) / "hist.db"))
        usage = usage_from_counts(
            item="anthropic/claude-haiku-5-5",
            uncached_input=10,
            cache_read=200,
            cache_write_5m=30,
            output=14,
        )
        reply = MessagePayload(
            role="assistant",
            content="All good.",
            usage=usage,
            model_name="anthropic/claude-haiku-5-5",
            timestamp=2.0,
        )
        user = MessagePayload(role="user", content="Status?", timestamp=1.0)
        await store.append_records([
            payload_to_record(new_entry_id(), user, user.model.tokens),
            payload_to_record(new_entry_id(), reply, reply.model.tokens),
        ])

        loaded = await store.load_records()
        restored_reply = record_to_payload(loaded[1])
        assert isinstance(restored_reply, MessagePayload)
        assert restored_reply.model.tokens == 14
        assert restored_reply.model.tokens_source == "reported"
        assert restored_reply.model.usage == usage
        assert restored_reply.model.model_name == "anthropic/claude-haiku-5-5"


@pytest.mark.asyncio
async def test_hydrate_estimates_legacy_zero_token_records_never_zero():
    class _ZeroStore:
        async def load_records(self):
            return [
                HistoryRecord(
                    entry_id="e1",
                    timestamp=1.0,
                    payload_type="MessagePayload",
                    payload_data={"role": "user", "content": "Rebuilt from Supabase", "mode": "atomic", "timestamp": 1.0},
                    raw_token_count=0,
                ),
            ]

        async def append_records(self, records): ...
        async def delete_records(self, entry_ids): ...
        async def mark_summarized(self, entry_ids): ...

    model = HistoryHandlerModel(history_store=_ZeroStore(), history_token_limit=10000, context_token_limit=10000)
    await model.await_store_ready()

    assert len(model.history) == 1
    assert model.history[0].raw_token_count > 0
    assert model.history[0].payload.model.tokens == model.history[0].raw_token_count
    assert model.history[0].payload.model.tokens_source == "estimated"
    assert model.history_token_count > 0


def test_oversized_single_entry_is_kept_without_raising():
    model = HistoryHandlerModel(history_token_limit=5, context_token_limit=5)
    big = MessagePayload(role="user", content="word " * 100)
    assert big.model.tokens > 5
    model.load_entries([big])
    assert len(model.history) == 1
    assert model.history[0].payload is big


@pytest.mark.asyncio
async def test_hydrate_repairs_unpaired_calls_and_drops_orphan_results():
    broken_assistant = MessagePayload(
        role="assistant",
        content="",
        timestamp=2.0,
        tool_calls=[
            {"id": "call_missing", "type": "function", "function": {"name": "search", "arguments": "{}"}},
        ],
    )
    orphan_tool = ToolUsePayload(timestamp=3.0)
    idx = orphan_tool.model.add_proposed_call(model_tool_name="ghost", parameters={}, tool_call_id="call_orphan")
    orphan_tool.model.attach_result(idx, {"content": [{"type": "text", "text": "stale"}]})

    orphan_msg = MessagePayload(role="tool", content="ghost msg", tool_call_id="call_orphan_2", timestamp=4.0)
    followup = MessagePayload(role="user", content="Are you there?", timestamp=5.0)

    class _BrokenStore:
        async def load_records(self):
            return [
                payload_to_record("r1", MessagePayload(role="user", content="Hi", timestamp=1.0), 1),
                payload_to_record("r2", broken_assistant, 5),
                payload_to_record("r3", orphan_tool, 5),
                payload_to_record("r4", orphan_msg, 3),
                payload_to_record("r5", followup, 4),
            ]

        async def append_records(self, records): ...
        async def delete_records(self, entry_ids): ...
        async def mark_summarized(self, entry_ids): ...

    model = HistoryHandlerModel(history_store=_BrokenStore(), history_token_limit=10000, context_token_limit=10000)
    await model.await_store_ready()

    entries = list(model.history)
    # After hydration repair, the history has zero remaining pair faults.
    assert check_tool_pairs(entries) == {"synthesized_results": 0, "dropped_orphans": 0}
    assert isinstance(entries[1].payload, MessagePayload)
    assert isinstance(entries[2].payload, ToolUsePayload)
    assert entries[2].payload.model.tool_calls[0]["tool_call_id"] == "call_missing"
    assert entries[2].payload.model.tool_calls[0]["status"] == "failed"
    assert "did not complete" in entries[2].payload.model.tool_calls[0]["error"]["message"]
    assert entries[3].payload.model.content == "Are you there?"


def test_repair_tool_pairs_reports_exact_counts():
    assistant = MessagePayload(
        role="assistant",
        content="",
        timestamp=1.0,
        tool_calls=[{"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}}],
    )
    orphan = MessagePayload(role="tool", content="orphan", tool_call_id="c_unknown", timestamp=2.0)
    entries = [
        HistoryEntry(payload=assistant, raw_token_count=4, timestamp=1.0, entry_id="1"),
        HistoryEntry(payload=orphan, raw_token_count=2, timestamp=2.0, entry_id="2"),
    ]
    repaired, stats = repair_tool_pairs(entries)
    assert stats == {"synthesized_results": 1, "dropped_orphans": 1}
    assert len(repaired) == 2
    assert check_tool_pairs(repaired) == {"synthesized_results": 0, "dropped_orphans": 0}


def test_prompt_size_anchors_on_last_reported_reply_for_same_model():
    u1 = MessagePayload(role="user", content="Question one")
    a1 = MessagePayload(
        role="assistant",
        content="Answer one",
        usage=usage_from_counts(item="anthropic/claude-haiku-5-5", uncached_input=100, cache_read=400, output=50),
        model_name="anthropic/claude-haiku-5-5",
    )
    u2 = MessagePayload(role="user", content="Follow up question")

    size, mode = prompt_size([u1, a1, u2], model="anthropic/claude-haiku-5-5")
    assert mode == "anchored"
    assert size == 500 + 50 + u2.model.tokens

    # Model switch invalidates the anchor and falls back to sum of payload tokens.
    switched_size, switched_mode = prompt_size([u1, a1, u2], model="openai/gpt-5.5")
    assert switched_mode == "estimated"
    assert switched_size == u1.model.tokens + a1.model.tokens + u2.model.tokens
