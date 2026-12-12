"""Tests for HistoryStore persistence."""

import asyncio
import tempfile
from pathlib import Path

from pyllments.elements.history_handler.history_handler_model import HistoryHandlerModel
from pyllments.elements.history_handler.history_store import (
    SQLiteHistoryStore,
    payload_to_record,
    record_to_payload,
    new_entry_id,
)
from pyllments.payloads import MessagePayload, ToolUsePayload


def test_sqlite_roundtrip_message_and_tool():
    with tempfile.TemporaryDirectory() as tmp:
        async def _run():
            db_path = str(Path(tmp) / "test.db")
            store = SQLiteHistoryStore(db_path=db_path)

            msg = MessagePayload(role="user", content="hello", timestamp=1.0)
            tool = ToolUsePayload(
                executor_element_name="main_tools",
                timestamp=2.0,
            )
            tool.model.add_tool_call(
                adapter_name="mcp",
                provider_name="m",
                tool_name="fn",
                model_tool_name="m_fn",
            )
            index = 0
            tool.model.attach_result(
                index,
                {"content": [{"type": "text", "text": "ok"}], "raw": None, "metadata": {}},
            )
            records = [
                payload_to_record(new_entry_id(), msg, 5),
                payload_to_record(new_entry_id(), tool, 10),
            ]
            records = [r for r in records if r is not None]
            await store.append_records(records)

            loaded = await store.load_records()
            assert len(loaded) == 2
            payloads = [record_to_payload(r) for r in loaded]
            assert isinstance(payloads[0], MessagePayload)
            assert payloads[0].model.content == "hello"
            assert isinstance(payloads[1], ToolUsePayload)
            assert payloads[1].model.executor_element_name == "main_tools"

        asyncio.run(_run())


def test_model_persist_reload():
    with tempfile.TemporaryDirectory() as tmp:
        async def _run():
            db_path = str(Path(tmp) / "hist.db")
            model = HistoryHandlerModel(
                persist=True,
                db_path=db_path,
                history_token_limit=10000,
                context_token_limit=10000,
                tokenizer_model="gpt-4o",
            )
            await model.await_store_ready()
            model.load_entries([MessagePayload(role="user", content="persisted", timestamp=1.0)])
            await model.flush_store()

            model2 = HistoryHandlerModel(
                persist=True,
                db_path=db_path,
                history_token_limit=10000,
                context_token_limit=10000,
                tokenizer_model="gpt-4o",
            )
            await model2.await_store_ready()
            assert len(model2.history) == 1
            assert model2.history[0].payload.model.content == "persisted"

        asyncio.run(_run())


def test_eviction_deletes_from_store():
    with tempfile.TemporaryDirectory() as tmp:
        async def _run():
            db_path = str(Path(tmp) / "evict.db")
            store = SQLiteHistoryStore(db_path=db_path)
            model = HistoryHandlerModel(
                persist=True,
                history_store=store,
                history_token_limit=10000,
                context_token_limit=10000,
                tokenizer_model="gpt-4o",
            )
            await model.await_store_ready()
            model.load_entries(
                [MessagePayload(role="user", content="alpha " * 20, timestamp=1.0)]
            )
            model.history_token_limit = model.history[0].raw_token_count + 1
            model.load_entries(
                [
                    MessagePayload(
                        role="user",
                        content="beta beta",
                        timestamp=2.0,
                    )
                ]
            )
            await model.flush_store()

            remaining = await store.load_records()
            assert len(remaining) == 1
            assert remaining[0].timestamp == 2.0

        asyncio.run(_run())


def test_tool_fields_survive_the_store():
    assistant = MessagePayload(
        role="assistant",
        content="",
        timestamp=1.0,
        tool_calls=[{"id": "call_1", "type": "function",
                     "function": {"name": "functions_lookup", "arguments": "{}"}}],
    )
    answer = MessagePayload(role="tool", content="found", timestamp=2.0,
                            tool_call_id="call_1", tool_name="functions_lookup")
    restored = [record_to_payload(payload_to_record(new_entry_id(), p, 3)) for p in (assistant, answer)]
    assert restored[0].model.tool_calls[0]["id"] == "call_1"
    assert restored[1].model.tool_call_id == "call_1"
    assert restored[1].model.tool_name == "functions_lookup"
    assert restored[1].model.role == "tool"
