"""Phase 0 tests: complete non-overlapping backend usage, early stops, and slow/stalled limits."""

from __future__ import annotations

import asyncio

import pytest

from pyllments.elements.llm_chat import AnthropicChatModel, OpenAIChatModel
from pyllments.elements.llm_chat.http_chat_model import ProviderError
from pyllments.payloads.message import MessagePayload


@pytest.mark.asyncio
async def test_anthropic_maps_ttl_split_and_server_tool_use(monkeypatch):
    response = {
        "content": [{"type": "text", "text": "Found it."}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 50,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 150,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 100,
                "ephemeral_1h_input_tokens": 50,
            },
            "output_tokens": 12,
            "server_tool_use": {"web_search_requests": 2},
        },
    }

    async def fake_post(self, url, headers, body, *, stream):
        return response

    monkeypatch.setattr(AnthropicChatModel, "_http_post", fake_post)
    reply = AnthropicChatModel(api_key="sk-ant-test", output_mode="atomic").generate_response(
        [MessagePayload(role="user", content="Search")]
    )
    await reply.model.aget_message()

    usage = reply.model.usage
    assert usage is not None
    assert usage.uncached_input_tokens == 50
    assert usage.cached_input_tokens == 800
    assert usage.cache_write_5m_tokens == 100
    assert usage.cache_write_1h_tokens == 50
    assert usage.cache_write_tokens == 150
    assert usage.input_tokens == 1000
    assert usage.output_tokens == 12
    assert usage.reported is True
    by_class = {line.cls: line for line in usage.lines}
    assert by_class["server_tool:web_search_requests"].quantity == 2
    assert by_class["cache_write_5m"].item == "anthropic/claude-haiku-5-5"


@pytest.mark.asyncio
async def test_anthropic_stopped_stream_keeps_message_start_input_and_estimates_output(monkeypatch):
    async def fake_post(self, url, headers, body, *, stream):
        async def gen():
            yield {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 30,
                        "cache_read_input_tokens": 400,
                        "cache_creation_input_tokens": 70,
                        "output_tokens": 1,  # placeholder from Anthropic
                    }
                },
            }
            yield {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
            yield {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello world from "}}
            yield {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "a cancelled stream"}}
            await asyncio.sleep(5)

        return gen()

    monkeypatch.setattr(AnthropicChatModel, "_http_post", fake_post)
    reply = AnthropicChatModel(api_key="sk-ant-test").generate_response(
        [MessagePayload(role="user", content="Hi")]
    )

    events = []
    async for event in reply.model.aiter_events():
        events.append(event)
        if event.type == "token":
            reply.model.cancel()

    assert events[-1].type == "cancelled"
    usage = events[-1].usage
    assert usage is not None
    # Exact input/cache from message_start are preserved as reported.
    assert usage.uncached_input_tokens == 30
    assert usage.cached_input_tokens == 400
    assert usage.cache_write_5m_tokens == 70
    assert usage.input_tokens == 500
    # Output was estimated from received chunks, not the placeholder 1.
    out_line = next(line for line in usage.lines if line.cls == "output")
    assert out_line.source == "estimated"
    assert out_line.quantity > 0
    assert usage.estimated is True
    assert all(
        line.source == "reported"
        for line in usage.lines
        if line.cls != "output"
    )
    assert reply.model.tokens_source == "estimated"


@pytest.mark.asyncio
async def test_anthropic_error_before_message_start_has_no_usage(monkeypatch):
    async def fake_post(self, url, headers, body, *, stream):
        raise ValueError("Anthropic request failed (503): overloaded")

    monkeypatch.setattr(AnthropicChatModel, "_http_post", fake_post)
    reply = AnthropicChatModel(api_key="sk-ant-test", transport_retries=0).generate_response(
        [MessagePayload(role="user", content="Hi")]
    )
    events = []
    with pytest.raises(ValueError, match="503"):
        async for event in reply.model.aiter_events():
            events.append(event)

    assert events[-1].type == "error"
    assert events[-1].usage is None
    assert reply.model.usage is None


@pytest.mark.asyncio
async def test_openai_maps_non_overlapping_input_and_reasoning_detail(monkeypatch):
    response = {
        "status": "completed",
        "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done."}]}
        ],
        "usage": {
            "input_tokens": 500,
            "input_tokens_details": {"cached_tokens": 350},
            "output_tokens": 45,
            "output_tokens_details": {"reasoning_tokens": 30},
        },
    }

    async def fake_post(self, url, headers, body, *, stream):
        return response

    monkeypatch.setattr(OpenAIChatModel, "_http_post", fake_post)
    reply = OpenAIChatModel(api_key="sk-test", output_mode="atomic").generate_response(
        [MessagePayload(role="user", content="Think")]
    )
    await reply.model.aget_message()

    usage = reply.model.usage
    assert usage is not None
    assert usage.uncached_input_tokens == 150
    assert usage.cached_input_tokens == 350
    assert usage.input_tokens == 500
    assert usage.output_tokens == 45
    assert usage.reasoning_tokens == 30
    assert [line.cls for line in usage.lines] == ["input", "cache_read", "output"]
    assert reply.model.tokens == 45
    assert reply.model.tokens_source == "reported"


@pytest.mark.asyncio
async def test_openai_stopped_stream_estimates_input_and_output(monkeypatch):
    async def fake_post(self, url, headers, body, *, stream):
        async def gen():
            yield {"type": "response.output_text.delta", "delta": "Partial answer text"}
            yield {"type": "response.output_text.delta", "delta": " more text"}
            await asyncio.sleep(5)

        return gen()

    monkeypatch.setattr(OpenAIChatModel, "_http_post", fake_post)
    prompt = [MessagePayload(role="user", content="Tell me a long story about medicine")]
    reply = OpenAIChatModel(api_key="sk-test").generate_response(prompt)

    events = []
    async for event in reply.model.aiter_events():
        events.append(event)
        if event.type == "token":
            reply.model.cancel()

    assert events[-1].type == "cancelled"
    usage = events[-1].usage
    assert usage is not None
    assert usage.estimated is True
    assert usage.input_tokens == prompt[0].model.tokens
    assert usage.output_tokens > 0
    assert all(line.source == "estimated" for line in usage.lines)


@pytest.mark.asyncio
async def test_first_byte_timeout_is_retried_and_succeeds(monkeypatch):
    attempts = 0

    async def fake_stdlib(self, url, headers, body, stream):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.sleep(0.2)
        return {
            "content": [{"type": "text", "text": "Recovered."}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }

    # Wrap _stdlib_http_post via _await_with_timeout semantics on the slow limit.
    model = AnthropicChatModel(
        api_key="sk-ant-test",
        output_mode="atomic",
        first_byte_timeout=0.05,
        transport_retries=1,
        retry_backoff=0.01,
    )

    async def timed_stdlib(self, url, headers, body, stream):
        return await self._await_with_timeout(
            fake_stdlib(self, url, headers, body, stream),
            self.first_byte_timeout,
            "first-byte timeout",
        )

    monkeypatch.setattr(AnthropicChatModel, "_stdlib_http_post", timed_stdlib)
    reply = model.generate_response([MessagePayload(role="user", content="Hi")])
    assert await reply.model.aget_message() == "Recovered."
    assert attempts == 2


@pytest.mark.asyncio
async def test_stream_idle_timeout_fails_without_retrying(monkeypatch):
    post_calls = 0

    async def fake_post(self, url, headers, body, *, stream):
        nonlocal post_calls
        post_calls += 1

        async def gen():
            yield {"type": "message_start", "message": {"usage": {"input_tokens": 20, "output_tokens": 1}}}
            yield {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
            yield {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Half"}}
            await asyncio.sleep(0.5)
            yield {"type": "message_stop"}

        return gen()

    monkeypatch.setattr(AnthropicChatModel, "_http_post", fake_post)
    model = AnthropicChatModel(
        api_key="sk-ant-test",
        stream_idle_timeout=0.05,
        transport_retries=2,
    )
    reply = model.generate_response([MessagePayload(role="user", content="Hi")])

    events = []
    with pytest.raises(ProviderError, match="stream stalled"):
        async for event in reply.model.aiter_events():
            events.append(event)

    # Stalled mid-stream: never retried, and message_start input + estimated output survive on the error event.
    assert post_calls == 1
    assert events[-1].type == "error"
    assert events[-1].usage is not None
    assert events[-1].usage.uncached_input_tokens == 20
    assert events[-1].usage.output_tokens > 0
