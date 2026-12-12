"""Phase 2 tests: payload sealing (G1), port-driven ToolUseElement guards (G4/G6/G9/G10),
connection-order-independent request options (G5), anchored history cut (G7), and
round-0 ContextTooLongError retry (2i).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pyllments.base.payload_base import SealedPayloadError
from pyllments.elements.chat_gateway import ChatGatewayElement
from pyllments.elements.context_builder import ContextBuilderElement
from pyllments.elements.history_handler import HistoryHandlerElement
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.llm_chat.http_chat_model import ContextTooLongError
from pyllments.elements.pipe import PipeElement
from pyllments.elements.tool_use import (
    Bills,
    STEP_LIMIT_TEXT,
    ToolInvocationContext,
    ToolUseElement,
    tool_spec,
)
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.payloads.message.usage import usage_from_counts
from pyllments.runtime import Flow, RunShape, ToolAllowance


def _build_chat_flow(
    *,
    script,
    tools=None,
    max_tool_rounds: int = 4,
    context_token_limit: int = 4000,
    history_token_limit: int = 8000,
    trim_to_fraction: float | None = 0.5,
    reverse_connections: bool = False,
):
    gateway = ChatGatewayElement(max_tool_rounds=max_tool_rounds)
    history = HistoryHandlerElement(
        history_token_limit=history_token_limit,
        context_token_limit=context_token_limit,
        trim_to_fraction=trim_to_fraction,
        summary_token_threshold=0,
        projection_tiers={0: {}},
    )
    llm = LLMChatElement(
        backend="mock",
        output_mode="stream",
        script=list(script),
    )
    elements = [gateway, history, llm]
    tool_el = None
    if tools is not None:
        tool_el = ToolUseElement(functions=tools, prefix_names=False)
        elements.append(tool_el)

    if not reverse_connections:
        # Forward order: history subscribes to turn_notice_output BEFORE ContextBuilderElement.
        gateway.ports.message_output > history.ports.payload_emit_input
        gateway.ports.assistant_message_output > history.ports.payload_input
        gateway.ports.turn_notice_output > history.ports.payload_input

    context = ContextBuilderElement(
        input_map={
            "system_constant": {"role": "system", "message": "Be brief."},
            "history": {"ports": [history.ports.context_output]},
            "turn_notice": {"ports": [gateway.ports.turn_notice_output]},
        },
        trigger_map={"turn_notice": ["system_constant", "history", "turn_notice"]},
        outgoing_input_ports=[llm.ports.messages_emit_input],
    )
    elements.append(context)

    if reverse_connections:
        # Reverse order: ContextBuilderElement subscribed to turn_notice_output BEFORE history.
        gateway.ports.turn_notice_output > history.ports.payload_input
        gateway.ports.assistant_message_output > history.ports.payload_input
        gateway.ports.message_output > history.ports.payload_emit_input
        llm.ports.message_output > gateway.ports.assistant_message_input
        if tool_el is not None:
            tool_el.ports.tool_result_output > gateway.ports.tool_result_input
            gateway.ports.approved_tool_use_output > tool_el.ports.approved_tool_use_input
            tool_el.ports.tool_use_output > gateway.ports.tool_use_input
            llm.ports.tool_use_output > tool_el.ports.tool_use_input
            gateway.ports.tool_result_output > history.ports.payload_emit_input
            tool_el.ports.tools_output > llm.ports.tools_input
    else:
        llm.ports.message_output > gateway.ports.assistant_message_input
        if tool_el is not None:
            gateway.ports.tool_result_output > history.ports.payload_emit_input
            tool_el.ports.tools_output > llm.ports.tools_input
            llm.ports.tool_use_output > tool_el.ports.tool_use_input
            tool_el.ports.tool_use_output > gateway.ports.tool_use_input
            gateway.ports.approved_tool_use_output > tool_el.ports.approved_tool_use_input
            tool_el.ports.tool_result_output > gateway.ports.tool_result_input

    flow = Flow(elements, gateway=gateway, history=history)
    return flow, gateway, history, llm, tool_el


@pytest.mark.asyncio
async def test_g1_payload_sealing_on_finish_and_history_ingest():
    """Payloads entering history are sealed and refuse further parameter writes (G1)."""
    flow, _gw, history, _llm, _tools = _build_chat_flow(script=["Sealed answer."])
    run = flow.start("Seal me")
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"

    for entry in history.model.history:
        assert entry.payload.sealed is True
        if isinstance(entry.payload, MessagePayload):
            with pytest.raises(SealedPayloadError):
                entry.payload.model.content = "mutated"


@pytest.mark.asyncio
async def test_g4_standalone_port_driven_tool_use_without_gateway():
    """ToolUseElement executes directly over ports without any ChatGatewayElement."""

    def add(a: int, b: int) -> dict:
        """Add two integers."""
        return {"sum": a + b}

    # Mode 1: auto_execute=True from tool_request_structured_input -> tool_result_output.
    tools_auto = ToolUseElement(name="standalone_auto", functions=[add], prefix_names=False, auto_execute=True)
    req_pipe = PipeElement(name="req")
    res_pipe = PipeElement(name="res")
    req_pipe.ports.pipe_output > tools_auto.ports.tool_request_structured_input
    tools_auto.ports.tool_result_output > res_pipe.ports.pipe_input
    await tools_auto.await_ready()

    await req_pipe.async_send_payload(StructuredPayload(data=[{"name": "add", "parameters": {"a": 4, "b": 6}}]))
    assert len(res_pipe.received_payloads) == 1
    out = res_pipe.received_payloads[0]
    assert out.sealed is True
    assert out.model.tool_calls[0]["status"] == "succeeded"
    assert '"sum": 10' in out.model.content

    # Mode 2: proposed ToolUsePayload sent directly to approved_tool_use_input in a non-chat Flow.
    tools_direct = ToolUseElement(name="standalone_direct", functions=[add], prefix_names=False)
    await tools_direct.await_ready()
    flow = Flow(
        [tools_direct],
        entry=tools_direct.ports.approved_tool_use_input,
        result_port=tools_direct.ports.tool_result_output,
    )
    proposed = ToolUsePayload()
    proposed.model.add_proposed_call(model_tool_name="add", parameters={"a": 7, "b": 8}, tool_call_id="c1")
    outcome = await asyncio.wait_for(flow.start(proposed).done(), timeout=3)
    assert outcome.status == "done"
    assert isinstance(outcome.result, ToolUsePayload)
    assert outcome.result.sealed is True
    assert outcome.result.model.tool_calls[0]["result"]["raw"]["value"] == {"sum": 15}


@pytest.mark.asyncio
async def test_g6_g10_parallel_tools_step_limit_forces_last_round_without_mutating_gateway():
    """Calls past RunShape.parallel_tools return limit_reached and force the next reply tool-free."""
    ran: list[str] = []

    def lookup(q: str) -> dict:
        ran.append(q)
        return {"q": q}

    flow, gateway, _hist, llm, _tools = _build_chat_flow(
        script=[
            {
                "content": "",
                "tool_calls": [
                    {"name": "lookup", "arguments": {"q": "one"}},
                    {"name": "lookup", "arguments": {"q": "two"}},
                    {"name": "lookup", "arguments": {"q": "three"}},
                ],
            },
            "Done with what ran.",
        ],
        tools=[lookup],
        max_tool_rounds=6,
    )
    run = flow.start("Run 3", shape=RunShape(tool_rounds=6, parallel_tools=2))
    outcome = await asyncio.wait_for(run.done(), timeout=3)

    assert outcome.status == "done"
    assert ran == ["one", "two"]
    # The next reply was told to answer without tools, without mutating
    # gateway.model.max_tool_rounds or the request's settings.
    assert llm.model.request_args[0].get("tool_choice") is None
    assert llm.model.request_args[1].get("tool_choice") is None
    assert "answer the person in words now" in llm.model.requests[1][-1]["content"]
    assert gateway.model.max_tool_rounds == 6
    # The third call carried the step limit text.
    second_req = llm.model.requests[1]
    tool_msgs = [m for m in second_req if m["role"] == "tool"]
    assert STEP_LIMIT_TEXT in tool_msgs[2]["content"]


@pytest.mark.asyncio
async def test_g6_tool_result_cutting_and_uncuttable_refusal():
    """Oversized results are cut before entering history; cuttable=False refuses instead of cutting."""

    def search(q: str) -> dict:
        return {
            "items": [{"ref": f"r{i}", "line": f"item {i} " + "text " * 30} for i in range(10)],
            "mode": "all",
        }

    @tool_spec(cuttable=False)
    def propose(count: int) -> dict:
        return {"status": "proposed", "changes": [{"title": f"c{i} " + "detail " * 40} for i in range(count)]}

    def plain(q: str) -> str:
        return "A" * 1000 + "MIDDLE" * 100 + "Z" * 1000

    flow, _gw, history, _llm, _tools = _build_chat_flow(
        script=[
            {
                "content": "",
                "tool_calls": [
                    {"name": "search", "arguments": {"q": "all"}},
                    {"name": "propose", "arguments": {"count": 10}},
                    {"name": "plain", "arguments": {"q": "big"}},
                ],
            },
            "Handled.",
        ],
        tools=[search, propose, plain],
    )
    run = flow.start(
        "Fetch big results",
        shape=RunShape(tool_rounds=2, tool_result_tokens=80, estimate_margin_percent=120),
    )
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"

    tool_entry = next(e.payload for e in history.model.history if isinstance(e.payload, ToolUsePayload))
    search_rec, propose_rec, plain_rec = tool_entry.model.tool_calls
    assert search_rec["status"] == "succeeded"
    assert search_rec["result"]["metadata"]["truncated"] is True
    assert "cut" in search_rec["result"]["raw"]["value"]
    assert len(search_rec["result"]["raw"]["value"]["items"]) < 10

    assert propose_rec["status"] == "failed"
    assert "too large for one step" in propose_rec["error"]["message"]

    assert plain_rec["status"] == "succeeded"
    assert "[truncated]" in plain_rec["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_parallel_safe_false_runs_sequentially_in_order():
    """Tools marked parallel_safe=False never overlap and run in call order."""
    active = 0
    max_concurrent = 0
    order: list[str] = []

    @tool_spec(parallel_safe=False)
    async def write_item(label: str) -> dict:
        nonlocal active, max_concurrent
        active += 1
        max_concurrent = max(max_concurrent, active)
        order.append(f"start:{label}")
        await asyncio.sleep(0.03)
        order.append(f"end:{label}")
        active -= 1
        return {"ok": label}

    tools = ToolUseElement(functions=[write_item], prefix_names=False)
    await tools.await_ready()
    payload = ToolUsePayload()
    payload.model.add_proposed_call(model_tool_name="write_item", parameters={"label": "a"}, tool_call_id="1")
    payload.model.add_proposed_call(model_tool_name="write_item", parameters={"label": "b"}, tool_call_id="2")
    tools._resolve_proposed_records(payload)

    await tools.execute_tool_use_payload(payload)
    assert max_concurrent == 1
    assert order == ["start:a", "end:a", "start:b", "end:b"]


@pytest.mark.asyncio
async def test_tool_allowances_claim_release_and_billing_rollup():
    """Per-run allowances block parallel overspend, release on error, and bill into RunOutcome.usage."""
    executed_queries: list[str] = []

    @tool_spec(bills=Bills(item="web_search", cls="query", quantity=lambda r: int(r["billed"])))
    async def web_search(q: str, fail: bool = False, context: ToolInvocationContext | None = None) -> dict:
        executed_queries.append(q)
        await asyncio.sleep(0.02)
        if fail:
            raise RuntimeError("search upstream 500")
        if context is not None:
            context.bill("rerank", "call", 1)
        return {"hits": [q], "billed": 1}

    steps_seen: list[tuple[int, list]] = []
    flow, _gw, _hist, _llm, _tools = _build_chat_flow(
        script=[
            # Round 0: one failing call (claims then releases) + one succeeding call -> 1 allowance used.
            {
                "content": "",
                "tool_calls": [
                    {"name": "web_search", "arguments": {"q": "bad", "fail": True}},
                    {"name": "web_search", "arguments": {"q": "good"}},
                    {"name": "web_search", "arguments": {"q": "blocked_parallel"}},
                ],
            },
            # Round 1: allowance of 2 had 1 released + 1 used -> 1 left, so only first of 2 runs!
            {
                "content": "",
                "tool_calls": [
                    {"name": "web_search", "arguments": {"q": "round2_ok"}},
                    {"name": "web_search", "arguments": {"q": "round2_over"}},
                ],
            },
            "All done.",
        ],
        tools=[web_search],
    )
    run = flow.start(
        "Search web",
        shape=RunShape(
            tool_rounds=4,
            tool_allowances=(ToolAllowance(item="web_search", cls="query", quantity=2),),
        ),
        on_step=lambda r, lines, _p: steps_seen.append((r, lines)),
    )
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"
    # Parallel round 0 claimed 2 slots (bad + good), blocked third synchronously before await.
    # bad failed and released its claim, leaving 1 slot for round 1 (round2_ok ran, round2_over blocked).
    assert executed_queries == ["bad", "good", "round2_ok"]

    # Both declared Bills (web_search/query = 2) and dynamic context.bill (rerank/call = 2) rolled up!
    billed_totals: dict[tuple[str, str], int] = {}
    for line in outcome.usage.total.lines:
        billed_totals[(line.item, line.cls)] = billed_totals.get((line.item, line.cls), 0) + line.quantity
    assert billed_totals[("web_search", "query")] == 2
    assert billed_totals[("rerank", "call")] == 2
    # on_step received the tool usage lines too.
    all_step_lines = [line for _, lines in steps_seen for line in lines]
    assert any(l.item == "web_search" and l.cls == "query" for l in all_step_lines)
    assert any(l.item == "rerank" and l.cls == "call" for l in all_step_lines)


@pytest.mark.parametrize("reverse_connections", [False, True])
@pytest.mark.asyncio
async def test_g5_request_options_independent_of_port_connection_order(reverse_connections):
    """The round's notice is the request's last message in either port wiring order (G5)."""

    def lookup(name: str) -> str:
        return f"{name}: ok"

    flow, _gw, _hist, llm, _tools = _build_chat_flow(
        script=[
            {"content": "", "tool_calls": [{"name": "lookup", "arguments": {"name": "a"}}]},
            "Final answer without tools.",
            "Zero-round answer.",
        ],
        tools=[lookup],
        reverse_connections=reverse_connections,
    )
    tools_off = "answer the person in words now"

    out1 = await asyncio.wait_for(
        flow.start("Check a", shape=RunShape(tool_rounds=1)).done(), timeout=3
    )
    assert out1.status == "done"
    assert tools_off not in llm.model.requests[0][-1]["content"]
    assert tools_off in llm.model.requests[1][-1]["content"]

    # Run 2 with tool_rounds=0: its first request already says tools are off.
    out2 = await asyncio.wait_for(
        flow.start("No tools", shape=RunShape(tool_rounds=0)).done(), timeout=3
    )
    assert out2.status == "done"
    assert tools_off in llm.model.requests[2][-1]["content"]
    assert [args.get("tool_choice") for args in llm.model.request_args] == [None, None, None]


def test_g7_history_window_cut_uses_anchored_provider_usage():
    """HistoryHandlerModel._move_window_start uses G7 anchored prompt_size at turn start."""
    from pyllments.elements.history_handler.history_handler_model import HistoryHandlerModel

    model = HistoryHandlerModel(
        context_token_limit=500,
        trim_to_fraction=0.5,
        summary_token_threshold=0,
        projection_tiers={0: {}},
    )
    # Turn 1 has tiny text, but provider reported 480 input + 40 output = 520 tokens (e.g. huge system prompt).
    u1 = MessagePayload(role="user", content="short q1")
    a1 = MessagePayload(
        role="assistant",
        content="short a1",
        usage=usage_from_counts(item="anthropic/claude-haiku-5-5", uncached_input=480, output=40),
        model_name="anthropic/claude-haiku-5-5",
    )
    model.load_entries([u1, a1])
    assert len(model.get_context_payloads()) == 2

    # Starting turn 2 triggers anchored cut because 520 + u2 > 500 even though raw text sum is ~10 tokens.
    u2 = MessagePayload(role="user", content="short q2")
    model.load_entries([u2])
    ctx = model.get_context_payloads()
    assert [m.model.content for m in ctx] == ["short q2"]


@pytest.mark.asyncio
async def test_2i_round0_context_too_long_tightens_window_and_retries_once():
    """Pre-output ContextTooLongError on round 0 tightens history once and succeeds on retry (2i)."""
    flow, _gw, history, llm, _tools = _build_chat_flow(
        script=["turn 1", "turn 2", "turn 3", "recovered reply"],
        context_token_limit=8000,
        trim_to_fraction=0.5,
    )
    # Seed 3 prior turns in history.
    for i in range(3):
        out = await asyncio.wait_for(flow.start(f"Turn {i} prompt").done(), timeout=3)
        assert out.status == "done"
    assert len(flow.records()) == 9  # user, notice, reply per turn

    orig_gen = llm.model.generate_response
    seen_prompt_lengths: list[int] = []

    def fail_first_then_succeed(messages):
        seen_prompt_lengths.append(len(messages))
        if len(seen_prompt_lengths) == 1:
            async def boom():
                if False:
                    yield None
                raise ContextTooLongError("prompt is too long: 210000 > 200000")

            return MessagePayload(role="assistant", mode="stream", message_coroutine=boom())
        return orig_gen(messages)

    llm.model.generate_response = fail_first_then_succeed

    outcome = await asyncio.wait_for(flow.start("Turn 4 prompt").done(), timeout=3)
    assert outcome.status == "done"
    assert outcome.result == "recovered reply"
    # Retried once with a strictly shorter prompt!
    assert len(seen_prompt_lengths) == 2
    assert seen_prompt_lengths[1] < seen_prompt_lengths[0]

    # If the provider STILL raises ContextTooLongError even after tightening, fail cleanly with context_too_long.
    def always_too_long(_messages):
        async def boom():
            if False:
                yield None
            raise ContextTooLongError("prompt is too long: still too big")

        return MessagePayload(role="assistant", mode="stream", message_coroutine=boom())

    llm.model.generate_response = always_too_long
    outcome_fail = await asyncio.wait_for(flow.start("Turn 5 prompt").done(), timeout=3)
    assert outcome_fail.status == "error"
    assert outcome_fail.reason == "context_too_long"


@pytest.mark.asyncio
async def test_phase2_regressions_cancel_batches_retry_billing_atomic_and_sealing():
    """Regression coverage for reviewer findings: multi-batch cancel, retry usage/atomic/sliding,
    mid-turn slice pair safety, bad bills.quantity, hydrated sealing, and hook cleanup.
    """
    # 1. Multi-batch parallel_safe=False must NOT run batch 2 after cancel.
    ran: list[str] = []
    batch1_started = asyncio.Event()

    @tool_spec(parallel_safe=False)
    async def write_step(label: str, context: ToolInvocationContext) -> dict:
        ran.append(label)
        if label == "first":
            batch1_started.set()
            while True:
                context.throw_if_cancelled()
                await asyncio.sleep(0.01)
        return {"ok": label}

    flow_c, _gw_c, _hist_c, _llm_c, tools_c = _build_chat_flow(
        script=[
            {
                "content": "",
                "tool_calls": [
                    {"name": "write_step", "arguments": {"label": "first"}},
                    {"name": "write_step", "arguments": {"label": "second"}},
                ],
            },
            "never",
        ],
        tools=[write_step],
    )
    run_c = flow_c.start("Do two writes", shape=RunShape(tool_rounds=2))
    await asyncio.wait_for(batch1_started.wait(), timeout=2)
    out_c = await run_c.cancel(reason="cancelled")
    assert out_c.status == "cancelled"
    assert ran == ["first"]
    # Done hook cleaned up _hooked_run_ids and _run_ledgers.
    assert tools_c is not None
    assert run_c.run_id not in tools_c._hooked_run_ids
    assert run_c.run_id not in tools_c._run_ledgers

    # 2. Round-0 ContextTooLongError retry in BOTH stream and atomic modes + trim_to_fraction=None
    #    must not double-count usage or deadlock drain().
    for output_mode, trim_frac in (("stream", None), ("atomic", 0.5)):
        flow_r, _gw_r, _hist_r, llm_r, _t_r = _build_chat_flow(
            script=["t1", "t2", {"content": "ok retry", "usage": {"input_tokens": 100, "output_tokens": 12}}],
            trim_to_fraction=trim_frac,
        )
        llm_r.model.output_mode = output_mode
        await asyncio.wait_for(flow_r.start("Q1").done(), timeout=2)
        await asyncio.wait_for(flow_r.start("Q2").done(), timeout=2)

        orig_gen = llm_r.model.generate_response
        attempts = 0

        def fail_once(messages):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                if output_mode == "stream":
                    async def boom_stream():
                        if False:
                            yield None
                        raise ContextTooLongError("prompt is too long")
                    return MessagePayload(role="assistant", mode="stream", message_coroutine=boom_stream())
                async def boom_atomic():
                    raise ContextTooLongError("prompt is too long")
                return MessagePayload(role="assistant", mode="atomic", message_coroutine=boom_atomic())
            return orig_gen(messages)

        llm_r.model.generate_response = fail_once
        out_r = await asyncio.wait_for(flow_r.start("Q3").done(), timeout=3)
        assert out_r.status == "done"
        assert out_r.result == "ok retry"
        assert attempts == 2
        assert out_r.usage.request_count == 1
        assert out_r.usage.total.input_tokens == 100
        assert out_r.usage.total.output_tokens == 12

    # 3. Hydrated records from flow.load() are sealed (G1).
    recs = flow_r.records()
    flow_hydrated, _gw_h, hist_h, _llm_h, _t_h = _build_chat_flow(script=["next"])
    flow_hydrated.load(recs)
    assert len(hist_h.model.history) > 0
    assert all(entry.payload.sealed for entry in hist_h.model.history)

    # 4. Tighter RunShape.history_tokens mid-turn must never split (assistant_tool_call, tool_result).
    hist_h.model.load_records([])
    hist_h.model.context_token_limit = 5000
    hist_h.model.trim_to_fraction = 0.5
    u = MessagePayload(role="user", content="Find my labs " + "word " * 40)
    a = MessagePayload(
        role="assistant",
        content="",
        tool_calls=[{"id": "tc_1", "type": "function", "function": {"name": "search", "arguments": '{"q": "labs"}'}}],
    )
    t = ToolUsePayload()
    idx = t.model.add_proposed_call(model_tool_name="search", parameters={"q": "labs"}, tool_call_id="tc_1")
    t.model.attach_result(idx, {"content": [{"type": "text", "text": "result " + "data " * 40}]})
    t.finish()
    hist_h.model.load_entries([u, a, t])
    hist_h.model._context_limit_getter = lambda: 30
    sliced = hist_h.model.get_context_payloads()
    assert isinstance(sliced[0], MessagePayload) and sliced[0].model.role == "user"

    # 5. Exception in Bills.quantity releases claim and does not abort sibling calls; negative qty clamped.
    @tool_spec(bills=Bills(item="api", cls="call", quantity=lambda r: int(r["missing_key"])))
    async def bad_bill(x: str) -> dict:
        return {"ok": x}

    @tool_spec(bills=Bills(item="api", cls="call", quantity=lambda _r: -5))
    async def neg_bill(x: str) -> dict:
        return {"ok": x}

    tools_b = ToolUseElement(functions=[bad_bill, neg_bill], prefix_names=False)
    await tools_b.await_ready()
    flow_b = Flow(
        [tools_b],
        entry=tools_b.ports.approved_tool_use_input,
        result_port=tools_b.ports.tool_result_output,
    )
    p = ToolUsePayload()
    p.model.add_proposed_call(model_tool_name="bad_bill", parameters={"x": "1"}, tool_call_id="b1")
    p.model.add_proposed_call(model_tool_name="neg_bill", parameters={"x": "2"}, tool_call_id="b2")
    out_b = await asyncio.wait_for(
        flow_b.start(
            p,
            shape=RunShape(tool_allowances=(ToolAllowance(item="api", cls="call", quantity=2),)),
        ).done(),
        timeout=3,
    )
    assert out_b.status == "done"
    recs_b = out_b.result.model.tool_calls
    assert recs_b[0]["status"] == "failed" and recs_b[0]["error"]["type"] == "ToolBillingError"
    assert recs_b[1]["status"] == "succeeded"
    assert out_b.run_id not in tools_b._hooked_run_ids

