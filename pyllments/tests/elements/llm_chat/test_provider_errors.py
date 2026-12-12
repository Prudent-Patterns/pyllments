"""Provider failures are classified by status and error type, never by searching the text."""

import pytest

from pyllments.elements.llm_chat.http_chat_model import (
    ContextTooLongError,
    HttpChatModel,
    ProviderError,
    error_kind,
    is_transient,
    provider_error,
)
from pyllments.runtime.run import classify_error_reason


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (429, {"error": {"type": "rate_limit_error"}}, "rate_limited"),
        (529, {"type": "error", "error": {"type": "overloaded_error"}}, "overloaded"),
        (503, "upstream unavailable", "overloaded"),
        (500, {"error": {"type": "api_error"}}, "server"),
        (504, "", "timeout"),
        (401, {"error": {"type": "authentication_error"}}, "auth"),
        (400, {"error": {"type": "invalid_request_error", "message": "prompt is too long: 9 > 8"}}, "context_too_long"),
        # A bad request whose text happens to contain a transient-sounding number stays a bad request.
        (400, {"error": {"type": "invalid_request_error", "message": "image 429x500 is invalid"}}, "bad_request"),
        (None, {"type": "error", "error": {"type": "overloaded_error"}}, "overloaded"),
    ],
)
def test_errors_are_classified_by_status_and_type(status, body, kind):
    assert error_kind(body, status) == kind


def test_only_retryable_failures_before_output_are_retried():
    busy = provider_error("Chat request failed", {"error": {"type": "overloaded_error"}}, 529)
    assert busy.retryable and is_transient(busy)
    mid_stream = provider_error("Chat request failed", {"error": {"type": "overloaded_error"}}, phase="stream")
    assert mid_stream.retryable and not is_transient(mid_stream)
    bad = provider_error("Chat request failed", {"error": {"message": "status 500 mentioned"}}, 400)
    assert not bad.retryable and not is_transient(bad)
    assert not is_transient(ContextTooLongError("prompt is too long"))
    assert is_transient(ConnectionResetError("reset"))
    assert not is_transient(ValueError("500"))


def test_context_too_long_is_a_provider_error_and_a_value_error():
    error = provider_error("Chat request failed", {"error": {"message": "prompt is too long"}}, 400)
    assert isinstance(error, ContextTooLongError)
    assert isinstance(error, ValueError)
    assert error.kind == "context_too_long"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ContextTooLongError("prompt is too long"), "context_too_long"),
        (ProviderError("stalled", kind="stalled", phase="stream"), "stream_stalled"),
        (ProviderError("busy", kind="overloaded"), "provider_error"),
        (TimeoutError("run deadline"), "deadline_exceeded"),
        (RuntimeError("bug"), "execution_error"),
        ("tool_round_budget_exhausted: kept calling", "tool_rounds_exhausted"),
    ],
)
def test_run_reasons_follow_the_error_type(error, reason):
    assert classify_error_reason(error) == reason


async def test_a_stalled_stream_is_a_stream_phase_provider_error():
    model = HttpChatModel()

    async def silent():
        import asyncio

        await asyncio.sleep(1)
        yield {}

    with pytest.raises(ProviderError) as caught:
        async for _ in model._iter_with_idle_timeout(silent(), stream_idle_timeout=0.01):
            pass
    assert caught.value.kind == "stalled"
    assert caught.value.phase == "stream"
    assert not is_transient(caught.value)


async def test_a_line_dropped_mid_stream_on_workers_is_a_retryable_network_error():
    from types import SimpleNamespace

    class Reader:
        async def read(self):
            raise RuntimeError("TypeError: Network connection lost.")

    response = SimpleNamespace(body=SimpleNamespace(getReader=Reader))
    with pytest.raises(ProviderError) as caught:
        async for _ in HttpChatModel()._iter_response_lines(response):
            pass
    assert (caught.value.kind, caught.value.phase) == ("network", "stream")
    assert caught.value.retryable and not is_transient(caught.value)


async def test_transport_retries_a_busy_provider_then_gives_up_on_a_bad_request():
    model = HttpChatModel(transport_retries=2, retry_backoff=0)
    calls = []

    async def busy_then_ok():
        calls.append(1)
        if len(calls) < 3:
            raise provider_error("Chat request failed", "", 529)
        return "ok"

    assert await model._with_transport_retries(busy_then_ok) == "ok"
    assert len(calls) == 3

    bad_calls = []

    async def bad():
        bad_calls.append(1)
        raise provider_error("Chat request failed", {"error": {"type": "invalid_request_error"}}, 400)

    with pytest.raises(ProviderError):
        await model._with_transport_retries(bad)
    assert len(bad_calls) == 1
