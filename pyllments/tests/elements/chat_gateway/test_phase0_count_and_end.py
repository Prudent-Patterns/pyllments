"""Phase 0 tests: usage on turn events, no hangs, tool timeouts, and turn-after-cancel."""

from __future__ import annotations

import asyncio

import pytest

from pyllments.elements import (
    ChatGatewayElement,
    ContextBuilderElement,
    HistoryHandlerElement,
    LLMChatElement,
    ToolUseElement,
)
from pyllments.elements.tool_use.tool_invocation_context import ToolInvocationContext


def lookup(name: str) -> str:
    """Find a record by name."""
    return f"{name}: found"


def _wire_graph(
    script,
    *,
    functions=None,
    output_mode: str = "stream",
    tool_timeout: float | None = 30.0,
    max_tool_rounds: int = 6,
):
    tools = ToolUseElement(
        name="tools",
        functions=functions or [lookup],
        prefix_names=False,
        tool_timeout=tool_timeout,
    )
    llm = LLMChatElement(backend="mock", output_mode=output_mode, script=script)
    history = HistoryHandlerElement(
        context_token_limit=8000,
        summary_token_threshold=0,
        projection_tiers={0: {}},
        tokenizer_model="gpt-4o",
    )
    gateway = ChatGatewayElement(max_tool_rounds=max_tool_rounds)
    gateway.ports.message_output > history.ports.payload_emit_input
    gateway.ports.tool_result_output > history.ports.payload_emit_input
    llm.ports.message_output > gateway.ports.assistant_message_input
    gateway.ports.assistant_message_output > history.ports.payload_input
    gateway.ports.turn_notice_output > history.ports.payload_input
    ContextBuilderElement(
        input_map={
            "system_constant": {"role": "system", "message": "Be brief."},
            "history": {"ports": [history.ports.context_output]},
            "turn_notice": {"ports": [gateway.ports.turn_notice_output]},
        },
        trigger_map={"turn_notice": ["system_constant", "history", "turn_notice"]},
        outgoing_input_ports=[llm.ports.messages_emit_input],
    )
    tools.ports.tools_output > llm.ports.tools_input
    llm.ports.tool_use_output > tools.ports.tool_use_input
    tools.ports.tool_use_output > gateway.ports.tool_use_input
    gateway.ports.approved_tool_use_output > tools.ports.approved_tool_use_input
    tools.ports.tool_result_output > gateway.ports.tool_result_input
    return gateway, llm, tools, history


@pytest.mark.parametrize("output_mode", ["stream", "atomic"])
@pytest.mark.asyncio
async def test_turn_events_carry_per_round_and_total_usage(output_mode):
    script = [
        {
            "content": "",
            "tool_calls": [{"name": "lookup", "arguments": {"name": "prednisone"}}],
            "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 15},
        },
        {
            "content": "Prednisone is listed.",
            "usage": {"input_tokens": 140, "cached_input_tokens": 100, "output_tokens": 10},
        },
    ]
    gateway, _llm, tools, _history = _wire_graph(script, output_mode=output_mode)
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    turn = await gateway.submit_message_async("Check prednisone")
    events = [event async for event in turn.stream()]

    tool_complete = next(e for e in events if e.type == "tool_calls_complete")
    assert tool_complete.round_index == 0
    assert tool_complete.usage is not None
    assert tool_complete.usage.input_tokens == 100
    assert tool_complete.usage.output_tokens == 15

    done = events[-1]
    assert done.type == "done"
    assert done.round_index == 1
    assert done.usage is not None
    assert done.usage.input_tokens == 140
    assert done.usage.output_tokens == 10
    assert done.turn_usage is not None
    assert done.turn_usage.request_count == 2
    assert len(done.turn_usage.rounds) == 2
    assert done.turn_usage.total.input_tokens == 240
    assert done.turn_usage.total.cached_input_tokens == 140
    assert done.turn_usage.total.output_tokens == 25


@pytest.mark.asyncio
async def test_pre_stream_exception_in_emit_fails_turn_instead_of_hanging(monkeypatch):
    gateway, llm, tools, _history = _wire_graph(["never reached"], output_mode="stream")
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    def boom(_payloads):
        raise ValueError("Missing API key before request")

    monkeypatch.setattr(llm.model, "generate_response", boom)

    turn = gateway.submit_message("Hello")
    events = await asyncio.wait_for(
        _collect_events(turn),
        timeout=2.0,
    )
    assert events[-1].type == "error"
    assert "Missing API key" in (events[-1].error or "")


@pytest.mark.asyncio
async def test_round_one_exception_in_tool_round_fails_turn_instead_of_hanging(monkeypatch):
    script = [
        {"content": "", "tool_calls": [{"name": "lookup", "arguments": {"name": "a"}}]},
        "never reached",
    ]
    gateway, llm, tools, _history = _wire_graph(script, output_mode="stream")
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    real_generate = llm.model.generate_response
    call_count = 0

    def fail_on_second(payloads):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("round-2 request build boom")
        return real_generate(payloads)

    monkeypatch.setattr(llm.model, "generate_response", fail_on_second)

    turn = await gateway.submit_message_async("Look up a")
    events = await asyncio.wait_for(_collect_events(turn), timeout=2.0)
    assert events[-1].type == "error"
    assert "round-2 request build boom" in (events[-1].error or "")


@pytest.mark.asyncio
async def test_truncated_tool_arguments_become_failed_record_and_turn_continues():
    script = [
        {
            "content": "",
            "tool_calls": [{"name": "lookup", "arguments": '{"name": "cut_off'}],
        },
        "Let me retry with shorter arguments.",
    ]
    gateway, llm, tools, _history = _wire_graph(script, output_mode="stream")
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    turn = await gateway.submit_message_async("Look up something long")
    events = await asyncio.wait_for(_collect_events(turn), timeout=2.0)

    results = next(e for e in events if e.type == "tool_results")
    assert results.tool_results is not None
    assert results.tool_results[0]["status"] == "failed"
    assert results.tool_results[0]["error"]["type"] == "InvalidToolArguments"
    assert events[-1].type == "done"
    assert len(llm.model.requests) == 2
    assert "cut off or invalid JSON" in llm.model.requests[1][-2]["content"]


@pytest.mark.asyncio
async def test_hung_tool_times_out_as_data_and_turn_continues():
    async def slow_tool(q: str, context: ToolInvocationContext) -> str:
        await asyncio.sleep(5)
        return q

    def fast_tool(q: str) -> str:
        return f"fast:{q}"

    script = [
        {
            "content": "",
            "tool_calls": [
                {"name": "slow_tool", "arguments": {"q": "hang"}},
                {"name": "fast_tool", "arguments": {"q": "ok"}},
            ],
        },
        "Fast worked, slow timed out.",
    ]
    gateway, llm, tools, _history = _wire_graph(
        script,
        functions=[slow_tool, fast_tool],
        output_mode="stream",
        tool_timeout=0.05,
    )
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    turn = await gateway.submit_message_async("Run both")
    events = await asyncio.wait_for(_collect_events(turn), timeout=2.0)

    results = next(e for e in events if e.type == "tool_results")
    assert results.tool_results is not None
    by_name = {rec["model_tool_name"]: rec for rec in results.tool_results}
    assert by_name["slow_tool"]["status"] == "failed"
    assert by_name["slow_tool"]["error"]["type"] == "ToolTimeoutError"
    assert by_name["slow_tool"]["error"]["retryable"] is True
    assert by_name["fast_tool"]["status"] == "succeeded"
    assert events[-1].type == "done"
    assert len(llm.model.requests) == 2


@pytest.mark.asyncio
async def test_turn_after_cancel_during_tool_round_has_valid_paired_history():
    started = asyncio.Event()

    async def slow_lookup(name: str, context: ToolInvocationContext) -> str:
        started.set()
        while True:
            context.throw_if_cancelled()
            await asyncio.sleep(0.02)

    script = [
        {
            "content": "",
            "tool_calls": [{"id": "call_cancel_1", "name": "slow_lookup", "arguments": {"name": "a"}}],
            "usage": {"input_tokens": 50, "output_tokens": 12},
        },
        "Clean answer on turn 2.",
    ]
    gateway, llm, tools, _history = _wire_graph(
        script,
        functions=[slow_lookup],
        output_mode="stream",
    )
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    turn1 = await gateway.submit_message_async("First question")

    async def cancel_once_tool_starts():
        await asyncio.wait_for(started.wait(), timeout=2.0)
        turn1.cancel()

    canceller = asyncio.create_task(cancel_once_tool_starts())
    events1 = await asyncio.wait_for(_collect_events(turn1), timeout=2.0)
    await canceller

    assert events1[-1].type == "cancelled"
    assert events1[-1].turn_usage is not None
    assert events1[-1].turn_usage.total.input_tokens == 50
    assert events1[-1].turn_usage.total.output_tokens == 12

    # Submit a second turn right away: turn 1's cancelled tool round must be paired
    # in history so turn 2's request has matching tool_use + tool_result blocks.
    turn2 = await gateway.submit_message_async("Second question")
    events2 = await asyncio.wait_for(_collect_events(turn2), timeout=2.0)
    assert events2[-1].type == "done"

    req2 = llm.model.requests[1]
    roles = [m["role"] for m in req2]
    # Notices after the first message go as tagged user text (message_entries).
    assert roles == ["system", "user", "user", "assistant", "tool", "user", "user"]
    assert req2[3]["tool_calls"][0]["id"] == "call_cancel_1"
    assert req2[4]["tool_call_id"] == "call_cancel_1"
    assert req2[4]["content"].startswith("Cancelled:")


@pytest.mark.asyncio
async def test_mid_stream_cancel_drops_partial_reply_and_next_turn_succeeds():
    script = [
        "This partial reply should be dropped before entering history.",
        "Fresh answer.",
    ]
    gateway, llm, tools, _history = _wire_graph(script, output_mode="stream")
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()

    turn1 = await gateway.submit_message_async("First")
    events1 = []
    async for event in turn1.stream():
        events1.append(event)
        if event.type == "token":
            turn1.cancel()

    assert events1[-1].type == "cancelled"
    await gateway.ports.output["assistant_message_output"].drain()

    turn2 = await gateway.submit_message_async("Second")
    events2 = await asyncio.wait_for(_collect_events(turn2), timeout=2.0)
    assert events2[-1].type == "done"

    req2 = llm.model.requests[1]
    assert [m["role"] for m in req2] == ["system", "user", "user", "user", "user"]
    assert all("partial reply" not in (m.get("content") or "") for m in req2)


async def _collect_events(turn):
    return [event async for event in turn.stream()]
