"""
The prompt a chat flow sends only grows at its end, across rounds and turns.

Every provider caches a prompt by its exact prefix. Between checkpoints (moves
of the window's start) no request may change anything an earlier request sent;
LLMChatElement's ``request_check`` reports whether each one only appended.
"""

import asyncio

from pyllments.elements.chat_gateway import ChatGatewayElement
from pyllments.elements.context_builder import ContextBuilderElement
from pyllments.elements.history_handler import HistoryHandlerElement
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.tool_use import ToolUseElement
from pyllments.payloads.message.anthropic_messages import to_anthropic_messages
from pyllments.runtime import Flow, RunShape


def lookup(name: str) -> str:
    """Look a record up."""
    return f"{name}: on file " + "detail " * 30


def _flow(script, *, context_token_limit=100_000):
    gateway = ChatGatewayElement(turn_notice_template="Today is {{ date }}. Round {{ round }}.")
    history = HistoryHandlerElement(
        context_token_limit=context_token_limit,
        trim_to_fraction=0.4,
        history_token_limit=context_token_limit * 2,
        summary_token_threshold=0,
        projection_tiers={0: {}},
    )
    llm = LLMChatElement(backend="mock", output_mode="stream", script=script)
    gateway.ports.message_output > history.ports.payload_emit_input
    gateway.ports.turn_notice_output > history.ports.payload_input
    gateway.ports.tool_result_output > history.ports.payload_emit_input
    builder = ContextBuilderElement(
        input_map={
            "system_constant": {"role": "system", "message": "You help.", "band": "static"},
            "subject_constant": {"role": "system", "message": "About Alex.", "band": "frozen"},
            "history": {"ports": [history.ports.context_output]},
            "turn_notice": {"ports": [gateway.ports.turn_notice_output]},
        },
        trigger_map={"turn_notice": ["system_constant", "subject_constant", "history", "turn_notice"]},
        outgoing_input_ports=[llm.ports.messages_emit_input],
    )
    llm.ports.message_output > gateway.ports.assistant_message_input
    gateway.ports.assistant_message_output > history.ports.payload_input
    tools = ToolUseElement(name="tools", functions={"lookup": lookup}, prefix_names=False)
    tools.ports.tools_output > llm.ports.tools_input
    llm.ports.tool_use_output > tools.ports.tool_use_input
    tools.ports.tool_use_output > gateway.ports.tool_use_input
    gateway.ports.approved_tool_use_output > tools.ports.approved_tool_use_input
    tools.ports.tool_result_output > gateway.ports.tool_result_input
    flow = Flow([gateway, history, llm, builder, tools], gateway=gateway, history=history)
    return flow, llm, tools


def _call(name):
    return {"content": "", "tool_calls": [{"name": "lookup", "arguments": {"name": name}}]}


async def _turns(flow, tools, prompts, shape=None):
    await tools.model.await_ready()
    await tools.ports.output["tools_output"].drain()
    for prompt in prompts:
        outcome = await asyncio.wait_for(
            flow.start({"prompt": prompt, "facts": {"date": "2026-12-11"}}, shape=shape).done(),
            timeout=3,
        )
        assert outcome.status == "done", outcome.error


async def test_every_request_only_appends_across_rounds_and_turns():
    script = [_call("a"), _call("b"), "Both are on file.", "Noted.", _call("c"), "Also on file."]
    flow, llm, tools = _flow(script)
    await _turns(flow, tools, ["Are a and b on file?", "Thanks.", "And c?"], RunShape(tool_rounds=3))

    requests = llm.model.requests
    assert len(requests) == 6
    for before, after in zip(requests, requests[1:]):
        assert after[: len(before)] == before


async def test_the_flow_sends_one_cache_breakpoint_per_rarely_changing_band():
    flow, llm, tools = _flow(["Hello."])
    await _turns(flow, tools, ["Hi"])
    payloads = llm.model.request_payloads[0]
    system, _ = to_anthropic_messages(payloads, cache_control={"type": "ephemeral"})
    assert [block["text"] for block in system] == ["You help.", "About Alex."]
    assert all("cache_control" in block for block in system)


async def test_a_window_rebuilt_from_its_records_sends_the_same_request():
    script = [_call("a"), "On file.", "Sure.", "Fine."]
    flow, llm, tools = _flow(script, context_token_limit=400)
    await _turns(flow, tools, ["Is a on file?", "Thanks " + "word " * 80, "One more"])
    records = flow.records()

    rebuilt, llm2, tools2 = _flow(["Fine."], context_token_limit=400)
    rebuilt.load(records)
    await _turns(rebuilt, tools2, ["Last one"])
    flow_again, llm3, tools3 = _flow(script, context_token_limit=400)
    await _turns(flow_again, tools3, ["Is a on file?", "Thanks " + "word " * 80, "One more", "Last one"])
    assert llm2.model.requests[-1] == llm3.model.requests[-1]
