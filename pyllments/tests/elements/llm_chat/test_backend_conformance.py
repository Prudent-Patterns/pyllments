"""Backend conformance suite (G6): usage non-overlap, effort mapping, context_too_long, retries, timeouts."""

from __future__ import annotations

import asyncio

import pytest

from pyllments.elements.llm_chat.anthropic_chat_model import (
    AnthropicChatModel,
    _usage as anthropic_usage,
)
from pyllments.elements.llm_chat.http_chat_model import (
    ContextTooLongError,
    is_context_too_long,
    ProviderError,
    is_transient,
    provider_error,
)
from pyllments.elements.llm_chat.llm_chat_element import apply_effort_arg
from pyllments.elements.llm_chat.openai_chat_model import (
    OpenAIChatModel,
    _usage as openai_usage,
)
from pyllments.payloads import MessagePayload


def test_usage_non_overlap_conformance():
    # Anthropic: input_tokens excludes cache_read and cache_creation.
    anth = anthropic_usage(
        {
            "input_tokens": 120,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 250,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 200,
                "ephemeral_1h_input_tokens": 50,
            },
            "output_tokens": 90,
        },
        item="anthropic/claude-haiku-5-5",
    )
    assert anth is not None
    anth_by_cls = {line.cls: line.quantity for line in anth.lines}
    assert anth_by_cls == {
        "input": 120,
        "cache_read": 800,
        "cache_write_5m": 200,
        "cache_write_1h": 50,
        "output": 90,
    }
    assert anth.uncached_input_tokens == 120
    assert anth.cached_input_tokens == 800
    assert anth.cache_write_5m_tokens == 200
    assert anth.cache_write_1h_tokens == 50
    assert anth.cache_write_tokens == 250
    assert anth.input_tokens == 120 + 800 + 200 + 50
    assert anth.output_tokens == 90

    # OpenAI: input_tokens includes cached_tokens; reasoning_tokens sits inside output_tokens.
    oai = openai_usage(
        {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 600},
            "output_tokens": 150,
            "output_tokens_details": {"reasoning_tokens": 80},
        },
        item="openai/gpt-6-luna",
    )
    assert oai is not None
    oai_by_cls = {line.cls: line.quantity for line in oai.lines}
    assert oai_by_cls["input"] == 400
    assert oai_by_cls["cache_read"] == 600
    assert oai_by_cls["output"] == 150
    assert oai.uncached_input_tokens == 400
    assert oai.cached_input_tokens == 600
    assert oai.input_tokens == 1000
    assert oai.output_tokens == 150
    assert oai.reasoning_tokens == 80


def test_effort_mapping_conformance():
    anth_args = apply_effort_arg("anthropic", "anthropic/claude-sonnet-5-5", "medium", {"max_tokens": 4000})
    assert anth_args == {"max_tokens": 4000, "output_config": {"effort": "medium"}}

    oai_args = apply_effort_arg("openai", "openai/gpt-6-luna", "high", {"max_tokens": 4000})
    assert oai_args == {"max_tokens": 4000, "reasoning": {"effort": "high"}}


def test_context_too_long_classification_and_no_retry():
    assert is_context_too_long({"error": {"message": "prompt is too long: 210000 tokens > 200000 maximum"}}, 400)
    assert is_context_too_long({"error": {"code": "context_length_exceeded"}}, 400)
    assert not is_context_too_long({"error": {"message": "prompt is too long"}}, 500)

    anth = AnthropicChatModel(api_key="test-key", model_name="claude-haiku-5-5")
    with pytest.raises(ContextTooLongError):
        anth._raise_http_error("prompt is too long: 250000 tokens > 200000", 400)

    oai = OpenAIChatModel(api_key="test-key", model_name="gpt-6-luna")
    with pytest.raises(ContextTooLongError):
        oai._raise_http_error({"error": {"code": "context_length_exceeded"}}, 400)

    assert not is_transient(ContextTooLongError("prompt is too long"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_model",
    [
        lambda: AnthropicChatModel(
            api_key="test-key",
            model_name="claude-haiku-5-5",
            output_mode="stream",
            transport_retries=2,
            retry_backoff=0.001,
            stream_idle_timeout=0.05,
        ),
        lambda: OpenAIChatModel(
            api_key="test-key",
            model_name="gpt-6-luna",
            output_mode="stream",
            transport_retries=2,
            retry_backoff=0.001,
            stream_idle_timeout=0.05,
        ),
    ],
)
async def test_retry_before_first_byte_and_no_retry_on_stall(make_model):
    # 1. ContextTooLongError never retries.
    model = make_model()
    attempts = 0

    async def fail_ctx(*_a, **_kw):
        nonlocal attempts
        attempts += 1
        model._raise_http_error("context_length_exceeded: maximum context length", 400)

    model._stdlib_http_post = fail_ctx
    with pytest.raises(ContextTooLongError):
        await model._http_post("https://example.test", {}, {}, stream=False)
    assert attempts == 1

    # 2. Transient 503 before first byte retries and succeeds on attempt 2.
    model2 = make_model()
    attempts2 = 0

    async def flaky(*_a, **_kw):
        nonlocal attempts2
        attempts2 += 1
        if attempts2 == 1:
            raise provider_error("Chat request failed", "overloaded", 503)
        return {"ok": True}

    model2._stdlib_http_post = flaky
    res = await model2._http_post("https://example.test", {}, {}, stream=False)
    assert res == {"ok": True}
    assert attempts2 == 2

    # 3. Stalled mid-stream raises TimeoutError and never retries.
    model3 = make_model()
    post_calls = 0

    async def stalled_stream(*_a, **_kw):
        nonlocal post_calls
        post_calls += 1

        async def events():
            yield {"type": "ping"}
            await asyncio.sleep(5)

        return events()

    model3._http_post = stalled_stream
    reply = model3.generate_response([MessagePayload(role="user", content="hi")])
    with pytest.raises(ProviderError, match="stalled"):
        async for _ in reply.model.aiter_events():
            pass
    assert post_calls == 1
