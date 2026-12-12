"""Phase 1 tests: Flow, Run, RunShape, RunOutcome, run_id stamping, cancel/supersede, and records/load."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pyllments.elements.chat_gateway import ChatGatewayElement
from pyllments.elements.llm_chat.http_chat_model import ProviderError, provider_error
from pyllments.elements.context_builder import ContextBuilderElement
from pyllments.elements.history_handler import HistoryHandlerElement
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.pipe import PipeElement
from pyllments.elements.tool_use import ToolUseElement
from pyllments.payloads import MessagePayload, ToolUsePayload
from pyllments.payloads.message.usage import usage_from_counts
from pyllments.runtime import (
    Flow,
    RunBusyError,
    RunShape,
)


def _build_chat_flow(
    *,
    script=None,
    tools=None,
    max_tool_rounds: int = 4,
    history_token_limit: int = 4000,
    context_token_limit: int = 2000,
    cancel_grace_seconds: float = 2.0,
):
    gateway = ChatGatewayElement(max_tool_rounds=max_tool_rounds)
    history = HistoryHandlerElement(
        history_token_limit=history_token_limit,
        context_token_limit=context_token_limit,
        trim_to_fraction=0.6,
    )
    llm = LLMChatElement(
        backend="mock",
        output_mode="stream",
        script=list(script) if script is not None else ["Hello back!"],
    )
    elements = [gateway, history, llm]
    tool_el = None
    if tools is not None:
        tool_el = ToolUseElement(functions=tools, prefix_names=False)
        llm.ports.tool_use_output > tool_el.ports.tool_use_input
        tool_el.ports.tool_use_output > gateway.ports.tool_use_input
        gateway.ports.approved_tool_use_output > tool_el.ports.approved_tool_use_input
        tool_el.ports.tool_result_output > gateway.ports.tool_result_input
        gateway.ports.tool_result_output > history.ports.payload_input
        tool_el.ports.tools_output > llm.ports.tools_input
        elements.append(tool_el)

    gateway.ports.message_output > history.ports.payload_input
    gateway.ports.assistant_message_output > history.ports.payload_input
    gateway.ports.turn_notice_output > history.ports.payload_emit_input

    context = ContextBuilderElement(
        input_map={
            "system_constant": {"role": "system", "message": "You are helpful."},
            "history": {"ports": [history.ports.context_output]},
        },
        trigger_map={"history": ["system_constant", "history"]},
        outgoing_input_ports=[llm.ports.messages_emit_input],
    )
    elements.append(context)
    llm.ports.message_output > gateway.ports.assistant_message_input

    flow = Flow(
        elements,
        gateway=gateway,
        history=history,
        cancel_grace_seconds=cancel_grace_seconds,
    )
    return flow, gateway, history, llm, tool_el


def test_run_shape_is_immutable():
    shape = RunShape(model="anthropic/claude-haiku-5-5", effort="low", extra={"k": 1})
    with pytest.raises(Exception):
        shape.model = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        shape.extra["k"] = 2  # type: ignore[index]


@pytest.mark.asyncio
async def test_chat_flow_happy_path_multiple_readers_and_unread_run():
    flow, _gw, _hist, _llm, _tools = _build_chat_flow(script=["First reply.", "Second reply."])

    # Run 1: two concurrent readers both receive tokens + single terminal done event.
    steps: list[tuple[int, list]] = []
    run1 = flow.start(
        "Hi there",
        shape=RunShape(max_tokens=500, effort="low", tool_rounds=2),
        on_step=lambda r, lines, _p: steps.append((r, lines)),
    )
    assert flow.run is run1

    async def collect(run):
        return [ev async for ev in run.events()]

    ev_a, ev_b = await asyncio.gather(collect(run1), collect(run1))
    outcome1 = await run1.done()

    assert outcome1.status == "done"
    assert outcome1.reason == "completed"
    assert outcome1.result == "First reply."
    assert flow.run is None
    assert [e.type for e in ev_a] == [e.type for e in ev_b]
    assert ev_a[-1].type == "done" and ev_a[-1].reason == "completed"

    # Run 2: nobody reads run.events() — run still completes cleanly on its own (G8).
    run2 = flow.start("Still listening?")
    outcome2 = await asyncio.wait_for(run2.done(), timeout=3)
    assert outcome2.status == "done"
    assert outcome2.result == "Second reply."


@pytest.mark.asyncio
async def test_atomic_structured_flow_and_immediate_provider_error():
    """One-off flows (like episode_summary) end on result_port and fail immediately on provider error."""
    source = PipeElement(name="summary_in")
    llm = LLMChatElement(
        backend="mock",
        output_mode="atomic",
        generate_content_on_emit=False,
        script=[{"content": "", "tool_calls": [{"name": "write_card", "arguments": {"title": "Sleep"}}]}],
    )
    ctx = ContextBuilderElement(
        input_map={
            "sys_constant": {"role": "system", "message": "Summarize."},
            "txt": {"ports": [source.ports.pipe_output], "role": "user"},
        },
        trigger_map={"txt": ["sys_constant", "txt"]},
        outgoing_input_ports=[llm.ports.messages_emit_input],
    )
    flow = Flow(
        [source, ctx, llm],
        entry=source,
        result_port=llm.ports.tool_use_output,
    )

    run = flow.start(
        MessagePayload(role="user", content="user: slept poorly", mode="atomic"),
        shape=RunShape(max_tokens=1000, effort="low"),
    )
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"
    assert isinstance(outcome.result, ToolUsePayload)
    assert outcome.result.model.tool_calls[0]["tool_name"] == "write_card"

    # Now fail the provider coroutine: the run must end immediately, not hang for 120s.
    def failing_response(_messages):
        async def boom():
            raise provider_error("Anthropic request failed", "overloaded", 503)

        return MessagePayload(role="assistant", mode="atomic", message_coroutine=boom())

    llm.model.generate_response = failing_response
    run_err = flow.start(
        MessagePayload(role="user", content="user: fail me", mode="atomic"),
        shape=RunShape(max_tokens=1000),
    )
    outcome_err = await asyncio.wait_for(run_err.done(), timeout=2)
    assert outcome_err.status == "error"
    assert outcome_err.reason == "provider_error"
    assert "503" in (outcome_err.error or "")
    assert isinstance(outcome_err.cause, ProviderError)
    assert outcome_err.cause.kind == "overloaded"


@pytest.mark.asyncio
async def test_flow_busy_and_new_message_cancels_running_run():
    """flow.start raises RunBusyError when busy; flow.astart(..., cancel_running=True) supersedes cleanly."""
    token_seen = asyncio.Event()

    async def slow_chunks():
        yield SimpleNamespace(
            choices=[],
            usage=usage_from_counts(item="mock/mock", uncached_input=40, cache_read=200),
        )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="Partial text ", tool_calls=None))]
        )
        token_seen.set()
        await asyncio.sleep(5)

    flow, _gw, history, llm, _tools = _build_chat_flow(script=["Fresh answer after cancel."])
    orig_generate = llm.model.generate_response
    call_count = 0

    def generate_response(messages):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return MessagePayload(
                role="assistant",
                mode="stream",
                message_coroutine=slow_chunks(),
                model_name="mock/mock",
            )
        return orig_generate(messages)

    llm.model.generate_response = generate_response

    run1 = flow.start("First message")
    await asyncio.wait_for(token_seen.wait(), timeout=3)

    # Sync start refuses when busy (G11).
    with pytest.raises(RunBusyError):
        flow.start("Competing message")

    # Async start with cancel_running=True cancels run1 (reason="superseded") and starts run2.
    run2 = await flow.astart("Second message", cancel_running=True)
    outcome1 = await run1.done()
    outcome2 = await asyncio.wait_for(run2.done(), timeout=3)

    assert outcome1.status == "cancelled"
    assert outcome1.reason == "superseded"
    # Partial usage from run1 was flushed on cancel (reported input + estimated output).
    assert outcome1.usage.total.input_tokens == 240
    assert outcome1.usage.total.output_tokens > 0

    assert outcome2.status == "done"
    assert outcome2.result == "Fresh answer after cancel."
    # Partial reply text from cancelled run1 must NOT appear in history (THREAD-INV-009).
    assistant_contents = [
        e.payload.model.content
        for e in history.model.history
        if isinstance(e.payload, MessagePayload) and e.payload.model.role == "assistant"
    ]
    assert assistant_contents == ["Fresh answer after cancel."]


@pytest.mark.asyncio
async def test_shape_controls_tool_rounds_effort_max_tokens_and_clears_tool_choice():
    """RunShape bounds each run; tools are turned off by the notice, never by tool_choice."""
    async def ping(x: str) -> dict:
        """Ping."""
        return {"pong": x}

    flow, _gw, _hist, llm, _tools = _build_chat_flow(
        script=["No tools answer.", "With tools answer."],
        tools=[ping],
        max_tool_rounds=6,
    )

    run0 = flow.start(
        "Just answer",
        shape=RunShape(model="anthropic/claude-haiku-5-5", effort="low", max_tokens=321, tool_rounds=0),
    )
    out0 = await asyncio.wait_for(run0.done(), timeout=3)
    assert out0.status == "done"
    args0 = llm.model.request_args[0]
    assert args0["max_tokens"] == 321
    assert args0["output_config"] == {"effort": "low"}
    assert "tool_choice" not in args0
    assert "answer the person in words now" in llm.model.requests[0][-1]["content"]

    # Next run has tool_rounds=3 and OpenAI model effort; the element stays unmutated.
    run1 = flow.start(
        "Use tools if needed",
        shape=RunShape(model="openai/gpt-6-luna", effort="medium", max_tokens=777, tool_rounds=3),
    )
    out1 = await asyncio.wait_for(run1.done(), timeout=3)
    assert out1.status == "done"
    args1 = llm.model.request_args[1]
    assert args1["max_tokens"] == 777
    assert args1["reasoning"] == {"effort": "medium"}
    assert "tool_choice" not in args1
    # Base model_args stayed untouched.
    assert llm.model.model_args == {}


@pytest.mark.asyncio
async def test_shape_tool_timeout_and_cancel_mid_tool_leaves_history_valid():
    """Tool timeout from RunShape fires cleanly, and cancel mid-tool leaves paired history for next run."""
    started = asyncio.Event()

    async def slow_lookup(query: str) -> dict:
        """Slow tool."""
        started.set()
        await asyncio.sleep(5)
        return {"query": query}

    flow, _gw, history, _llm, _tools = _build_chat_flow(
        script=[
            {"content": "", "tool_calls": [{"name": "slow_lookup", "arguments": {"query": "labs"}}]},
            "Recovered after cancel.",
        ],
        tools=[slow_lookup],
    )

    run1 = flow.start("Check labs", shape=RunShape(tool_rounds=2))
    await asyncio.wait_for(started.wait(), timeout=3)
    outcome1 = await run1.cancel(reason="cancelled")
    assert outcome1.status == "cancelled"
    assert outcome1.reason == "cancelled"

    # Turn after cancel works and history has no unpaired tool calls.
    run2 = flow.start("Continue", shape=RunShape(tool_rounds=2))
    outcome2 = await asyncio.wait_for(run2.done(), timeout=3)
    assert outcome2.status == "done"
    assert outcome2.result == "Recovered after cancel."

    # Verify tool_timeout from RunShape overrides default tool timeout.
    started.clear()
    flow_to, _gw2, _h2, _llm2, _t2 = _build_chat_flow(
        script=[
            {"content": "", "tool_calls": [{"name": "slow_lookup", "arguments": {"query": "x"}}]},
            "Timed out gracefully.",
        ],
        tools=[slow_lookup],
    )
    run_to = flow_to.start("Run slow", shape=RunShape(tool_rounds=2, tool_timeout=0.05))
    out_to = await asyncio.wait_for(run_to.done(), timeout=3)
    assert out_to.status == "done"
    assert out_to.result == "Timed out gracefully."


@pytest.mark.asyncio
async def test_deadline_and_late_run_payload_dropped():
    """RunShape.deadline ends hung runs; late payloads from ended runs are dropped at InputPort."""
    received: list[str] = []
    source = PipeElement(name="src")
    sink = PipeElement(name="dst", receive_callback=lambda p: received.append(p.model.content) or p)
    source.ports.pipe_output > sink.ports.pipe_input

    async def hang(_run, _inp):
        await asyncio.sleep(5)

    flow = Flow([source, sink], entry=hang, cancel_grace_seconds=0.1)
    run1 = flow.start("go", shape=RunShape(deadline=0.05))
    out1 = await asyncio.wait_for(run1.done(), timeout=2)
    assert out1.status == "error"
    assert out1.reason == "deadline_exceeded"
    assert flow.is_ended_run(run1.run_id)

    # A stale payload stamped with run1's ended run_id is dropped by sink's InputPort (G11).
    stale = MessagePayload(role="user", content="ghost")
    object.__setattr__(stale, "_run_id", run1.run_id)
    await source.ports.pipe_output.stage_emit(payload=stale)
    assert received == []

    # Fresh payload (no ended run_id) still delivers normally.
    fresh = MessagePayload(role="user", content="alive")
    await source.ports.pipe_output.stage_emit(payload=fresh)
    assert received == ["alive"]


@pytest.mark.asyncio
async def test_flow_records_and_load_preserves_tokens_usage_anchor_and_repairs_pairs():
    """Flow.records() / Flow.load() survives cold start with exact tokens, usage anchor, and pair repair."""
    flow1, _gw1, hist1, llm1, _t1 = _build_chat_flow(script=["Anchored reply."])

    # Attach reported provider usage on mock reply so G7 anchor survives cold start.
    orig_gen = llm1.model.generate_response

    def gen_with_usage(messages):
        reply = orig_gen(messages)
        reply.model.usage = usage_from_counts(
            item="anthropic/claude-haiku-5-5",
            uncached_input=300,
            cache_read=700,
            output=25,
        )
        reply.model.model_name = "anthropic/claude-haiku-5-5"
        return reply

    llm1.model.generate_response = gen_with_usage

    run1 = flow1.start("Remember my meds")
    assert (await asyncio.wait_for(run1.done(), timeout=3)).status == "done"

    records = flow1.records()
    # The turn notice (lifetime="window") is a record too, so a rebuilt window matches.
    assert [r["payload_data"]["role"] for r in records] == ["user", "system", "assistant"]
    assert all(r["raw_token_count"] > 0 for r in records)
    from pyllments.payloads.message.usage import Usage

    saved_usage = Usage.from_dict(records[2]["payload_data"]["usage"])
    assert saved_usage.input_tokens == 1000
    assert saved_usage.output_tokens == 25

    # Cold flow loads records: preserves tokens, usage, and G7 anchored prompt_size.
    flow2, _gw2, hist2, _llm2, _t2 = _build_chat_flow(script=["Next reply."])
    stats = flow2.load(records)
    assert stats == {"synthesized_results": 0, "dropped_orphans": 0}
    size, mode = flow2.prompt_size(model="anthropic/claude-haiku-5-5")
    assert mode == "anchored"
    assert size == 1025
    assert all(e.raw_token_count > 0 for e in hist2.model.history)

    # Loading a broken snapshot with an unpaired assistant tool_call repairs it and estimates 0-token rows.
    broken = [
        {
            "entry_id": "e1",
            "timestamp": 1.0,
            "payload_type": "MessagePayload",
            "payload_data": {"role": "user", "content": "Check labs", "mode": "atomic", "timestamp": 1.0},
            "raw_token_count": 0,
        },
        {
            "entry_id": "e2",
            "timestamp": 2.0,
            "payload_type": "MessagePayload",
            "payload_data": {
                "role": "assistant",
                "content": "",
                "mode": "atomic",
                "timestamp": 2.0,
                "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "search", "arguments": "{}"}}],
            },
            "raw_token_count": 0,
        },
    ]
    repair = flow2.load(broken)
    assert repair["synthesized_results"] == 1
    assert all(e.raw_token_count > 0 for e in hist2.model.history)


@pytest.mark.asyncio
async def test_auto_backend_caches_per_shape_model_and_history_reads_shape_limit():
    """backend='auto' selects & caches provider models from RunShape.model without mutating self.model."""
    llm = LLMChatElement(
        backend="auto",
        model_name="anthropic/claude-haiku-5-5",
        provider_params={"anthropic": {"api_key": "k-anth"}, "openai": {"api_key": "k-oai"}},
    )
    initial_model = llm.model
    history = HistoryHandlerElement(history_token_limit=2000, context_token_limit=2000)

    async def noop(_run, _inp):
        pass

    flow = Flow([llm, history], entry=noop, history=history)
    # Manually drive run shape checks for two different providers.
    from pyllments.runtime.run import Run

    run_oai = Run(flow, shape=RunShape(model="openai/gpt-6-luna", history_tokens=400))
    flow._active_run = run_oai
    oai_model = llm._model_for_run(run_oai)
    assert oai_model is not initial_model
    assert type(oai_model).__name__ == "OpenAIChatModel"
    assert llm.model is initial_model
    assert llm._model_for_run(run_oai) is oai_model
    assert history.model._effective_context_limit() == 400
    assert history.model.context_token_limit == 2000
    run_oai.complete()
    assert history.model._effective_context_limit() == 2000


@pytest.mark.asyncio
async def test_shape_timeouts_apply_asynchronously_on_http_backends():
    """RunShape.first_byte_timeout and stream_idle_timeout survive past generate_response() return."""
    llm = LLMChatElement(
        backend="anthropic",
        model_name="claude-haiku-5-5",
        api_key="test-key",
        output_mode="stream",
    )
    seen: dict[str, object] = {}

    async def fake_post(url, headers, body, *, stream):
        seen["first_byte_timeout"] = llm.model._effective_first_byte_timeout()
        seen["stream_idle_timeout"] = llm.model._effective_stream_idle_timeout()

        async def evs():
            yield {"type": "message_start", "message": {"usage": {"input_tokens": 10}}}
            yield {"type": "message_stop"}

        return evs()

    llm.model._http_post = fake_post
    source = PipeElement(name="in")
    flow = Flow([source, llm], entry=source)
    source.ports.pipe_output > llm.ports.messages_emit_input

    run = flow.start(
        MessagePayload(role="user", content="ping"),
        shape=RunShape(first_byte_timeout=0.05, stream_idle_timeout=0.07),
    )
    # Wait for reply to be created and consume its stream.
    await asyncio.sleep(0.02)
    assert len(run._replies) == 1
    async for _ in run._replies[0].model.aiter_events():
        pass
    run.complete()
    assert seen == {"first_byte_timeout": 0.05, "stream_idle_timeout": 0.07}
    assert llm.model.first_byte_timeout == 120.0
    assert llm.model.stream_idle_timeout == 60.0


@pytest.mark.asyncio
async def test_mid_stream_cancel_and_self_cancel_are_fast_and_deadline_blocks_late_result():
    """Mid-stream cancel, gateway.cancel, and self-cancel settle immediately (no 5s stall)."""
    import time

    token_seen = asyncio.Event()

    async def slow_chunks():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="Hi ", tool_calls=None))]
        )
        token_seen.set()
        await asyncio.sleep(5)

    flow, gw, _hist, llm, _tools = _build_chat_flow(cancel_grace_seconds=2.0)
    llm.model.generate_response = lambda _m: MessagePayload(
        role="assistant", mode="stream", message_coroutine=slow_chunks(), model_name="mock/mock"
    )
    run1 = flow.start("hello")
    await asyncio.wait_for(token_seen.wait(), timeout=2)
    t0 = time.monotonic()
    out1 = await run1.cancel(reason="cancelled")
    elapsed = time.monotonic() - t0
    assert out1.status == "cancelled"
    assert elapsed < 0.5, f"mid-stream cancel stalled {elapsed:.2f}s"

    # External gateway.cancel(turn_id) must not self-deadlock for cancel_grace_seconds.
    token_seen.clear()
    run2 = flow.start("hello2")
    await asyncio.wait_for(token_seen.wait(), timeout=2)
    t1 = time.monotonic()
    turn_id = next(reversed(gw.model._turn_states))
    gw.cancel(turn_id)
    out2 = await asyncio.wait_for(run2.done(), timeout=2)
    elapsed2 = time.monotonic() - t1
    assert out2.status == "cancelled"
    assert elapsed2 < 0.5, f"external gateway.cancel stalled {elapsed2:.2f}s"

    # Entry callable calling await run.cancel() directly must not self-deadlock
    # and must receive RunOutcome cleanly instead of CancelledError.
    self_cancel_outcome: list[object] = []

    async def self_canceller(run, _inp):
        self_cancel_outcome.append(await run.cancel(reason="cancelled"))

    flow_sc = Flow([], entry=self_canceller, cancel_grace_seconds=2.0)
    t2 = time.monotonic()
    out_sc = await asyncio.wait_for(flow_sc.start("go").done(), timeout=2)
    await asyncio.sleep(0)
    assert out_sc.status == "cancelled"
    assert len(self_cancel_outcome) == 1 and self_cancel_outcome[0] == out_sc
    assert time.monotonic() - t2 < 0.5

    # External cancellation of a consumer iterating aiter_events() cancels next_task and closes upstream.
    upstream_closed = False
    started = asyncio.Event()

    async def hanging_stream():
        nonlocal upstream_closed
        try:
            started.set()
            await asyncio.sleep(10)
            yield SimpleNamespace(choices=[])
        finally:
            upstream_closed = True

    hanging_msg = MessagePayload(
        role="assistant", mode="stream", message_coroutine=hanging_stream(), model_name="mock/mock"
    )

    async def consume():
        async for _ in hanging_msg.model.aiter_events():
            pass

    consumer_task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=2)
    consumer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer_task
    assert upstream_closed is True

    # Deadline abort sets _cancelling=True before _stop_work so late result_port cannot flip to done.
    result_pipe = PipeElement(name="res")

    async def slow_entry(run, _inp):
        async def emit_during_cancel(_reason):
            await result_pipe.async_send_payload(MessagePayload(role="assistant", content="too late"))

        run.add_cancel_hook(emit_during_cancel)
        await asyncio.sleep(5)

    flow_dl = Flow(
        [result_pipe],
        entry=slow_entry,
        result_port=result_pipe.ports.pipe_output,
        cancel_grace_seconds=0.1,
    )
    run_dl = flow_dl.start("x", shape=RunShape(deadline=0.04))
    out_dl = await asyncio.wait_for(run_dl.done(), timeout=2)
    assert out_dl.status == "error" and out_dl.reason == "deadline_exceeded"
    # Post-terminal publish is ignored and never appended after the terminal event.
    from pyllments.runtime.run import RunEvent

    before_len = len(run_dl._event_buffer)
    run_dl.publish(RunEvent(run_id=run_dl.run_id, type="token", content_delta="late"))
    assert len(run_dl._event_buffer) == before_len
    assert run_dl._event_buffer[-1].type == "error"


@pytest.mark.asyncio
async def test_concurrent_astart_cancel_running_and_no_port_or_history_leaks():
    """Concurrent astart(cancel_running=True) never raises RunBusyError; no port/history/records leaks."""
    # 1. Concurrent astart(cancel_running=True)
    async def wait_run(_run, _inp):
        await asyncio.sleep(5)

    flow_c = Flow([], entry=wait_run, cancel_grace_seconds=0.1)
    r0 = flow_c.start("0")
    r1, r2 = await asyncio.gather(
        flow_c.astart("1", cancel_running=True),
        flow_c.astart("2", cancel_running=True),
    )
    assert (await r0.done()).status == "cancelled"
    await flow_c.cancel_running()
    assert r1.is_done and r2.is_done

    # 2. InputPort entry does not leak connected PipeElements across runs.
    received: list[str] = []
    sink = PipeElement(name="in_sink")

    async def _forward(p):
        received.append(p.model.content)
        await sink.async_send_payload(p)

    sink.receive_callback = _forward
    flow_in = Flow([sink], entry=sink.ports.pipe_input, result_port=sink.ports.pipe_output)
    for i in range(5):
        out = await asyncio.wait_for(
            flow_in.start(MessagePayload(role="user", content=f"m{i}")).done(), timeout=2
        )
        assert out.status == "done"
    assert len(sink.ports.pipe_input.output_ports) == 1
    assert received == ["m0", "m1", "m2", "m3", "m4"]

    # 3. Tight RunShape.history_tokens does not permanently advance _window_start_seq,
    #    and deserialized stream messages have finished == True and clean pending buffers.
    flow_h, _gw, hist, _llm, _tools = _build_chat_flow(
        script=["a1", "a2", "a3", "a4", "a5"],
        history_token_limit=4000,
        context_token_limit=2000,
    )
    for idx in range(3):
        out = await asyncio.wait_for(flow_h.start(f"Turn {idx} " + "word " * 40).done(), timeout=3)
        assert out.status == "done"
    base_count = len(hist.model.get_context_payloads())
    assert base_count >= 6

    # One tight run must not permanently drop earlier history for the next default-limit run.
    out_tight = await asyncio.wait_for(
        flow_h.start("Tight turn", shape=RunShape(history_tokens=60)).done(), timeout=3
    )
    assert out_tight.status == "done"
    assert len(hist.model.get_context_payloads()) >= base_count + 2

    # Round-trip records: streamed assistant replies hydrate with finished == True.
    recs = flow_h.records()
    flow_cold, _gw2, hist2, _llm2, _t2 = _build_chat_flow(script=["after load"])
    hist2.model._pending_delete_ids.append("stale")
    flow_cold.load(recs)
    assert hist2.model._pending_delete_ids == []
    assert all(e.payload.finished for e in hist2.model.history)

    # Reused historical payloads are NOT dropped when running directly after a Flow run ends.
    direct = await _gw.submit_message_async("Direct after flow")
    events = [ev async for ev in direct.stream()]
    assert any(ev.type == "done" for ev in events)


@pytest.mark.asyncio
async def test_same_tick_cancel_preserves_already_yielded_usage_chunk():
    """If an upstream usage chunk completes on the same tick as cancel(), its usage is kept."""
    waiting_for_usage = asyncio.Event()
    ready = asyncio.Event()

    async def chunks():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="Hi", tool_calls=None))]
        )
        waiting_for_usage.set()
        await ready.wait()
        yield SimpleNamespace(
            choices=[],
            usage={"input_tokens": 1200, "output_tokens": 40},
        )

    msg = MessagePayload(
        role="assistant", mode="stream", message_coroutine=chunks(), model_name="mock/mock"
    )

    async def consume():
        async for _ in msg.model.aiter_events():
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(waiting_for_usage.wait(), timeout=2)
    # Wake the final usage chunk AND cancel on the exact same tick.
    ready.set()
    msg.model.cancel()
    await asyncio.wait_for(task, timeout=2)
    assert msg.model.usage is not None
    assert msg.model.usage.input_tokens == 1200
    assert msg.model.usage.output_tokens == 40
