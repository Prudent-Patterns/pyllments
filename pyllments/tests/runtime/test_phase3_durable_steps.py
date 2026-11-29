"""Phase 3 tests: whole-step on_step persistence, resumable runs, unified records, per-script tokens."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pyllments.base.payload_base import Payload
from pyllments.common.token_estimate import ESTIMATOR_VERSION, estimate_tokens
from pyllments.elements.chat_gateway import ChatGatewayElement
from pyllments.elements.context_builder import ContextBuilderElement
from pyllments.elements.history_handler import HistoryHandlerElement
from pyllments.elements.history_handler.history_projection import HistoryEntry, validate_tool_pairs
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.tool_use import Bills, ToolInvocationContext, ToolUseElement
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.payloads.message.usage import Usage, UsageLine
from pyllments.runtime import Flow, Run, RunShape, ToolAllowance


def _build_chat_flow(
    *,
    script: list[Any],
    tools: list[Any] | None = None,
    system_prompt: str = "You are a clinical assistant.",
) -> tuple[Flow, ChatGatewayElement, HistoryHandlerElement, LLMChatElement, ToolUseElement]:
    gateway = ChatGatewayElement(
        name="gateway",
        max_tool_rounds=4,
    )
    history = HistoryHandlerElement(
        name="history",
        context_token_limit=8000,
        history_token_limit=16000,
        trim_to_fraction=0.75,
        summary_token_threshold=0,
        projection_tiers={0: {}},
    )
    llm = LLMChatElement(
        name="llm",
        backend="mock",
        generate_content_on_emit=False,
        output_mode="stream",
        script=list(script),
    )
    tool_element = ToolUseElement(
        name="tools",
        functions=tools or [],
        prefix_names=False,
    )
    gateway.ports.message_output > history.ports.payload_emit_input
    gateway.ports.assistant_message_output > history.ports.payload_input
    gateway.ports.turn_notice_output > history.ports.payload_input
    gateway.ports.tool_result_output > history.ports.payload_emit_input

    builder = ContextBuilderElement(
        name="builder",
        input_map={
            "system_constant": {"role": "system", "message": system_prompt},
            "history": {"ports": [history.ports.context_output]},
            "turn_notice": {"ports": [gateway.ports.turn_notice_output]},
        },
        trigger_map={"turn_notice": ["system_constant", "history", "turn_notice"]},
        outgoing_input_ports=[llm.ports.messages_emit_input],
    )

    llm.ports.message_output > gateway.ports.assistant_message_input
    llm.ports.tool_use_output > tool_element.ports.tool_use_input
    tool_element.ports.tool_use_output > gateway.ports.tool_use_input
    gateway.ports.approved_tool_use_output > tool_element.ports.approved_tool_use_input
    tool_element.ports.tool_result_output > gateway.ports.tool_result_input
    tool_element.ports.tools_output > llm.ports.tools_input

    flow = Flow(
        [gateway, history, builder, llm, tool_element],
        gateway=gateway,
        history=history,
    )
    return flow, gateway, history, llm, tool_element


@pytest.mark.asyncio
async def test_on_step_fires_once_at_whole_step_boundary_before_next_llm_call():
    """on_step is awaited after reply+tool_results are committed in history, before round N+1 starts."""
    timeline: list[str] = []
    step_snapshots: list[tuple[int, list[UsageLine], int, int]] = []

    def web_search(q: str, context: ToolInvocationContext) -> str:
        timeline.append(f"tool:{q}")
        context.bill("rerank", "call", 1)
        return f"result for {q}"

    web_search.bills = Bills(item="web_search", cls="query")

    flow, _gw, history, llm, _tools = _build_chat_flow(
        script=[
            {
                "content": "",
                "tool_calls": [{"name": "web_search", "arguments": {"q": "bp"}}],
                "usage": Usage(
                    lines=(
                        UsageLine("mock", "input", 120),
                        UsageLine("mock", "output", 25),
                    )
                ),
            },
            {
                "content": "Your BP is steady.",
                "usage": Usage(
                    lines=(
                        UsageLine("mock", "input", 180),
                        UsageLine("mock", "output", 12),
                    )
                ),
            },
        ],
        tools=[web_search],
    )

    orig_generate = llm.model.generate_response

    def wrapped_generate(messages, **kwargs):
        timeline.append(f"llm_call:{len(llm.model.requests)}")
        return orig_generate(messages, **kwargs)

    llm.model.generate_response = wrapped_generate

    async def on_step(round_index: int, lines: list[UsageLine], payloads: list[Any]) -> None:
        timeline.append(f"on_step_start:{round_index}")
        # History must already contain the complete, valid step with paired tool calls.
        history.model.validate_tool_pairs()
        records = flow.records()
        await asyncio.sleep(0.02)
        step_snapshots.append((round_index, list(lines), len(payloads), len(records)))
        timeline.append(f"on_step_end:{round_index}")

    run = flow.start(
        "Check my BP",
        shape=RunShape(
            tool_rounds=3,
            tool_allowances=(ToolAllowance("web_search", "query", 2),),
        ),
        on_step=on_step,
    )
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"

    # Round 0 on_step finished BEFORE round 1 LLM call started!
    assert timeline.index("on_step_end:0") < timeline.index("llm_call:1")
    # Exactly two whole-step callbacks: round 0 (tool round) and round 1 (final answer).
    assert [r for r, _, _, _ in step_snapshots] == [0, 1]

    # Round 0 received BOTH model lines and tool usage lines together in one shot.
    r0_lines = step_snapshots[0][1]
    assert any(line.cls == "input" and line.quantity == 120 for line in r0_lines)
    assert any(line.item == "web_search" and line.cls == "query" and line.quantity == 1 for line in r0_lines)
    assert any(line.item == "rerank" and line.cls == "call" and line.quantity == 1 for line in r0_lines)
    assert step_snapshots[0][2] == 2  # [reply, tool_result_payload]
    assert step_snapshots[1][2] == 1  # [final_reply]


@pytest.mark.asyncio
async def test_on_step_returning_false_stops_before_next_llm_round():
    """Returning False from on_step ends the run cleanly at the step boundary."""
    def lookup(name: str) -> str:
        return f"ok:{name}"

    flow, _gw, history, llm, _tools = _build_chat_flow(
        script=[
            {"content": "", "tool_calls": [{"name": "lookup", "arguments": {"name": "a"}}]},
            "Should never be requested.",
        ],
        tools=[lookup],
    )
    calls: list[int] = []

    async def stop_after_first(round_index: int, lines: list[UsageLine], payloads: list[Any]) -> bool:
        calls.append(round_index)
        return False

    run = flow.start("Run once", shape=RunShape(tool_rounds=4), on_step=stop_after_first)
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"
    assert calls == [0]
    assert len(llm.model.requests) == 1
    history.model.validate_tool_pairs()


@pytest.mark.asyncio
async def test_on_step_exception_fails_run_without_deadlock_or_next_round():
    """An exception in on_step fails the run immediately before starting round N+1."""
    def lookup(name: str) -> str:
        return f"ok:{name}"

    flow, _gw, _history, llm, _tools = _build_chat_flow(
        script=[
            {"content": "", "tool_calls": [{"name": "lookup", "arguments": {"name": "a"}}]},
            "Should never run.",
        ],
        tools=[lookup],
    )

    async def failing_save(round_index: int, lines: list[UsageLine], payloads: list[Any]) -> None:
        raise RuntimeError("sqlite_write_failed")

    run = flow.start("Trigger save error", shape=RunShape(tool_rounds=4), on_step=failing_save)
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "error"
    assert "sqlite_write_failed" in (outcome.error or "")
    assert len(llm.model.requests) == 1


@pytest.mark.asyncio
async def test_resumable_flow_partial_steps_and_max_resumes_cap():
    """Partial step saves, resume_records delivery, and max_resumes enforcement (G12 / 2h)."""
    saved_items: list[tuple[int, int]] = []

    async def controller(run: Run, query: str) -> None:
        already_done = {rec["metadata"].get("item_id") for rec in run.resume_records}
        for item_id in ("src-1", "src-2"):
            if item_id in already_done:
                continue
            payload = StructuredPayload(data={"source": item_id, "summary": f"read {item_id}"}).finish()
            await run.record_step(
                0,
                usage=Usage(lines=(UsageLine("reader", "page", 1),)),
                payloads=[payload],
                partial=True,
            )
            saved_items.append((0, 1))
        await run.record_step(0, payloads=[])
        run.complete(result=f"done:{query}:resumed={len(already_done)}")

    flow = Flow(entry=controller)
    pre_saved = [
        StructuredPayload(data={"source": "src-1", "summary": "read src-1"}).finish().to_record(
            metadata={"item_id": "src-1"}
        )
    ]

    step_calls: list[tuple[int, list[UsageLine], int]] = []
    run = flow.start(
        "bp research",
        shape=RunShape(max_resumes=2),
        on_step=lambda step, lines, payloads: step_calls.append((step, list(lines), len(payloads))),
        resume=pre_saved,
        resume_count=2,
    )
    outcome = await asyncio.wait_for(run.done(), timeout=3)
    assert outcome.status == "done"
    assert outcome.result == "done:bp research:resumed=1"
    # Only src-2 ran (partial save) + final whole-step close.
    assert len(saved_items) == 1
    assert [(s, n) for s, _, n in step_calls] == [(0, 1), (0, 0)]
    # Partial lines reach on_step once (on partial save) AND roll up into outcome.usage!
    assert step_calls[0][1] == [UsageLine("reader", "page", 1)]
    assert step_calls[1][1] == []
    assert outcome.usage.total.lines == (UsageLine("reader", "page", 1),)

    # Exceeding max_resumes fails immediately before spawning controller work.
    over_run = flow.start(
        "bp research",
        shape=RunShape(max_resumes=2),
        resume=pre_saved,
        resume_count=3,
    )
    over_outcome = await asyncio.wait_for(over_run.done(), timeout=3)
    assert over_outcome.status == "error"
    assert over_outcome.reason == "resume_limit_exceeded"


def test_unified_payload_to_record_and_from_record_preserves_tokens_and_usage():
    """MessagePayload, ToolUsePayload, and StructuredPayload round-trip losslessly (G12 / 2b)."""
    msg = MessagePayload(
        role="assistant",
        content="Take lisinopril 10 mg daily.",
        mode="atomic",
        usage=Usage(
            lines=(
                UsageLine("anthropic/claude-haiku-5-5", "input", 500),
                UsageLine("anthropic/claude-haiku-5-5", "output", 42),
            )
        ),
        model_name="anthropic/claude-haiku-5-5",
    ).finish()
    msg.run_id = "run-123"
    msg.step = 1
    msg_rec = msg.to_record()
    restored_msg = MessagePayload.from_record(msg_rec)
    assert restored_msg.model.content == msg.model.content
    assert restored_msg.model.tokens == 42
    assert restored_msg.model.tokens_source == "reported"
    assert restored_msg.model.usage is not None
    assert restored_msg.model.usage.input_tokens == 500
    assert restored_msg.model.model_name == "anthropic/claude-haiku-5-5"
    assert restored_msg.run_id == "run-123"
    assert restored_msg.step == 1

    tool = ToolUsePayload()
    idx = tool.model.add_proposed_call(
        model_tool_name="web_search",
        parameters={"q": "hypertension"},
        tool_call_id="call-1",
    )
    tool.model.attach_result(idx, {"content": [{"type": "text", "text": "ACE inhibitors"}], "raw": "ACE inhibitors"})
    tool.model.usage = Usage(lines=(UsageLine("web_search", "query", 1),))
    tool.finish()
    tool_rec = tool.to_record()
    restored_tool = ToolUsePayload.from_record(tool_rec)
    assert restored_tool.model.tokens == tool.model.tokens
    assert restored_tool.model.tokens_source == "estimated"
    assert restored_tool.model.usage is not None
    assert restored_tool.model.usage.lines == (UsageLine("web_search", "query", 1),)

    structured = StructuredPayload(data={"k": "v"}).finish()
    restored_structured = Payload.from_record(structured.to_record())
    assert isinstance(restored_structured, StructuredPayload)
    assert restored_structured.model.data == {"k": "v"}
    assert restored_structured.model.tokens == structured.model.tokens

    with pytest.raises(TypeError):
        MessagePayload.from_record(tool_rec)


def test_validate_tool_pairs_rejects_unpaired_call_and_orphan_result():
    """validate_tool_pairs() passes on paired steps and raises on broken history (G12)."""
    call_msg = MessagePayload(
        role="assistant",
        content="",
        mode="atomic",
        tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
        ],
    ).finish()
    result_payload = ToolUsePayload()
    idx = result_payload.model.add_proposed_call(
        model_tool_name="search", parameters={}, tool_call_id="c1"
    )
    result_payload.model.attach_result(idx, {"content": [{"type": "text", "text": "ok"}], "raw": "ok"})
    result_payload.finish()

    call_entry = HistoryEntry(payload=call_msg, raw_token_count=10, timestamp=1.0, entry_id="e1")
    result_entry = HistoryEntry(payload=result_payload, raw_token_count=10, timestamp=2.0, entry_id="e2")

    validate_tool_pairs([call_entry, result_entry])

    with pytest.raises(ValueError, match="unpaired_calls=1"):
        validate_tool_pairs([call_entry])

    with pytest.raises(ValueError, match="orphaned_results=1"):
        validate_tool_pairs([result_entry])


def test_per_script_and_high_entropy_token_estimator_weights():
    """Non-Latin scripts and opaque base64/hex blobs are conservatively priced (2g)."""
    assert ESTIMATOR_VERSION >= 2

    arabic = "مرحبا بكم في العيادة الطبية لمتابعة ضغط الدم اليومي"
    hebrew = "שלום רב וברוכים הבאים למרפאה למעקב לחץ דם יומי"
    hindi = "नमस्ते आपका रक्तचाप सामान्य है और दवा नियमित लें"
    thai = "สวัสดีครับ ความดันโลหิตของคุณอยู่ในเกณฑ์ปกติ"
    base64_blob = "QWxhZGRpbjpvcGVuIHNlc2FtZSBhbmQgYSBsb25nIGJhc2U2NCBzdHJpbmc="
    base64_with_slashes = "aB3+cD4/eF5+gH6/iJ7+kL8/mN9+oP0/qR1+sT2/uV3=="
    hex_digest = "a3f5c91e0b44d82e7c1093ab56fd2910e4c8b7019f3e62a4"

    # Under the old 7 chars/token default these were ~3-5x too low; now ~1.8-2.0 chars/token.
    assert estimate_tokens(arabic) >= len(arabic.replace(" ", "")) // 2
    assert estimate_tokens(hebrew) >= len(hebrew.replace(" ", "")) // 2
    assert estimate_tokens(hindi) >= len(hindi.replace(" ", "")) // 3
    assert estimate_tokens(thai) >= len(thai.replace(" ", "")) // 3
    assert estimate_tokens(base64_blob) >= 25
    assert estimate_tokens(base64_with_slashes) >= 22
    assert estimate_tokens(hex_digest) >= 24

    # Normal long medical words, CamelCase identifiers, and URL paths are not misclassified.
    assert estimate_tokens("hydrochlorothiazide") == 3
    assert estimate_tokens("electroencephalography") == 4
    assert estimate_tokens("MedicationAdministration") == 4
    assert estimate_tokens("ToolExecutorNotWiredError") == 4
    assert estimate_tokens("https://example.com/api/v2/Patient/12345/Observation") == 17

    # Long homogeneous runs stay strictly linear (no quadratic regex backtracking).
    import time

    t0 = time.perf_counter()
    assert estimate_tokens("a" * 20_000) > 0
    assert estimate_tokens("A1a=" * 5_000) > 0
    assert (time.perf_counter() - t0) < 0.25


@pytest.mark.asyncio
async def test_deny_path_cancelled_during_hook_preserves_valid_pairs_and_skips_on_step():
    """Cancelling while on_tool_use runs on a denied round leaves no orphan result and skips on_step."""
    def lookup(name: str) -> str:
        return f"ok:{name}"

    flow, gw, history, _llm, _tools = _build_chat_flow(
        script=[
            {"content": "", "tool_calls": [{"name": "lookup", "arguments": {"name": "a"}}]},
            "Done.",
        ],
        tools=[lookup],
    )
    hook_entered = asyncio.Event()
    release_hook = asyncio.Event()
    step_calls: list[int] = []

    async def on_tool_use(_review):
        hook_entered.set()
        await release_hook.wait()

    gw.model.on_tool_use = on_tool_use

    run = flow.start(
        "Deny then cancel",
        shape=RunShape(tool_rounds=0),
        on_step=lambda r, _lines, _p: step_calls.append(r),
    )
    await asyncio.wait_for(hook_entered.wait(), timeout=2)
    cancel_task = asyncio.create_task(run.cancel(reason="cancelled"))
    await asyncio.sleep(0.02)
    release_hook.set()
    outcome = await asyncio.wait_for(cancel_task, timeout=3)
    assert outcome.status == "cancelled"
    assert step_calls == []
    history.model.validate_tool_pairs()
