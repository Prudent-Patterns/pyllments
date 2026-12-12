"""
The prompt a chat flow sends only grows at its end, across rounds and turns.

Every provider caches a prompt by its exact prefix. Between checkpoints (moves
of the window's start) no request may change anything an earlier request sent;
LLMChatElement's ``request_check`` reports whether each one only appended.
"""

import asyncio

import pytest

from pyllments.elements.chat_gateway import ChatGatewayElement
from pyllments.elements.context_builder import ContextBuilderElement
from pyllments.elements.history_handler import HistoryHandlerElement
from pyllments.elements.history_handler import StaleCheckpoint
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.summarizer import SummarizerElement
from pyllments.elements.tool_use import ToolUseElement
from pyllments.payloads.message.anthropic_messages import to_anthropic_messages
from pyllments.runtime import Flow, RunShape


def lookup(name: str) -> str:
    """Look a record up."""
    return f"{name}: on file " + "detail " * 30


def _flow(script, *, context_token_limit=100_000, notes=None):
    gateway = ChatGatewayElement(turn_notice_template="Today is {{ date }}. Round {{ round }}.")
    history = HistoryHandlerElement(
        context_token_limit=context_token_limit,
        trim_to_fraction=0.4,
        history_token_limit=context_token_limit * 2,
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
    elements = [gateway, history, llm, builder, tools]
    summarizer = None
    if notes is not None:
        # Writes the checkpoint notes on the cached prompt: the conversation's
        # requests and tools in, the window from the history, the note back to it.
        summarizer = SummarizerElement(backend="mock", output_mode="atomic", script=notes)
        builder.ports.messages_output > summarizer.ports.prefix_input
        tools.ports.tools_output > summarizer.ports.tools_input
        history.ports.checkpoint_output > summarizer.ports.messages_emit_input
        summarizer.ports.summary_output > history.ports.note_input
        elements.append(summarizer)
    flow = Flow(elements, gateway=gateway, history=history)
    flow.summarizer = summarizer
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


async def _checkpoint(flow, fraction=0.4, **kwargs):
    """A checkpoint as a host runs one: a run of its own on the flow, between turns."""
    run = flow.start(
        None,
        shape=RunShape(max_tokens=500),
        driver=lambda _run, _input: flow.history.checkpoint(fraction, **kwargs),
    )
    return run, await asyncio.wait_for(run.done(), timeout=3)


async def test_a_checkpoint_note_is_written_on_the_cached_prompt_and_replaces_the_old_turns():
    long = "word " * 120
    script = [f"Answer one {long}", f"Answer two {long}", "Three."]
    flow, llm, tools = _flow(
        script, context_token_limit=250, notes=["So far: two questions answered."]
    )
    history = flow.history
    summarizer = flow.summarizer
    await _turns(flow, tools, ["Question one?", "Question two?"])
    assert history.model.plan_checkpoint(0.4).dropped_entries > 0
    last_request = llm.model.requests[-1]

    run, outcome = await _checkpoint(flow)
    assert outcome.status == "done" and outcome.result is True
    side = summarizer.llm.model.requests[-1]
    # The note's request repeats the last request and its reply, then asks, with
    # the same tools: the provider reads all but the question from its cache.
    assert side[: len(last_request)] == last_request
    assert side[-1]["role"] == "user" and "note" in side[-1]["content"]
    assert summarizer.llm.model.tools == llm.model.tools
    # It ran on the checkpoint's run: that run's shape, and its reply to charge.
    assert summarizer.llm.model.request_args[-1]["max_tokens"] == 500
    assert [reply.model.content for reply in run.replies] == ["So far: two questions answered."]

    # Saved at once (as the host does) and loaded cold: measured the same.
    cold, _cold_llm, _cold_tools = _flow(["x"], context_token_limit=250)
    cold.load(flow.records())
    assert cold.history.model._current_window_size() == history.model._current_window_size()
    await _turns(flow, tools, ["Question three?"])
    turn_three = llm.model.request_payloads[-1]
    assert [p.model.band for p in turn_three[:3]] == ["static", "frozen", "note"]
    assert turn_three[2].model.content == "So far: two questions answered."
    assert "Question one?" not in [p.model.content for p in turn_three]

    # The next turn does not cut again: the reply sent before the cut no longer anchors.
    assert history.model.plan_checkpoint(0.4) is None

    rebuilt, _llm, _tools = _flow(["x"], context_token_limit=250)
    rebuilt.load(flow.records())
    assert rebuilt.history.model.note.model.content == "So far: two questions answered."
    # Measured the same after a cold start: a reply from before the cut does not anchor.
    assert rebuilt.history.model._current_window_size() == history.model._current_window_size()
    assert rebuilt.history.model.plan_checkpoint(0.4) is None
    assert [p.model.content for p in rebuilt.history.model.get_context_payloads()] == [
        p.model.content for p in history.model.get_context_payloads()
    ]


async def test_a_host_between_turns_checkpoints_before_the_window_reaches_its_limit():
    long = "word " * 120
    flow, _llm, tools = _flow([f"Answer one {long}", f"Answer two {long}"], context_token_limit=400)
    await _turns(flow, tools, ["Question one?", "Question two?"])
    history = flow.history.model
    assert history.plan_checkpoint(0.4) is None, "within its limit"
    plan = history.plan_checkpoint(0.4, when_over=0.6)
    assert plan is not None and plan.kept_turns >= 1


async def test_a_window_sized_from_the_providers_count_leaves_out_the_rest_of_the_request():
    flow, _llm, tools = _flow([{"content": "Hi.", "usage": {"input_tokens": 1500, "output_tokens": 10}}])
    await _turns(flow, tools, ["Hello?"])
    history = flow.history.model
    whole = history._current_window_size()
    assert whole >= 1500, "anchored on the provider's count of the whole request"
    history.outside_tokens = 1200
    assert history._current_window_size() == whole - 1200


async def test_after_a_checkpoint_a_cold_start_does_not_anchor_on_a_reply_from_before_it():
    small = {"input_tokens": 300, "output_tokens": 10}
    large = {"input_tokens": 1200, "output_tokens": 10}
    script = [{"content": "One.", "usage": small}, {"content": "Two.", "usage": large}]
    flow, _llm, tools = _flow(script, context_token_limit=1000)
    await _turns(flow, tools, ["First?", "Second?"])
    history = flow.history.model
    assert history._current_window_size() > 1000, "anchored on the reported count"
    plan = history.plan_checkpoint(0.4)
    history.apply_checkpoint("So far: two questions.", plan)
    warm = history._current_window_size()
    assert warm < 1000, "the reply from before the cut no longer anchors"

    cold, _llm2, _tools2 = _flow(["x"], context_token_limit=1000)
    cold.load(flow.records())
    assert cold.history.model._current_window_size() == warm


async def test_a_checkpoint_never_cuts_inside_a_turn(monkeypatch):
    import sys

    module = sys.modules[__name__]

    def big(name: str) -> str:
        """Look a record up."""
        return f"{name}: " + "detail " * (500 if name == "a" else 150)

    monkeypatch.setattr(module, "lookup", big)
    script = ["Hi.", _call("a"), _call("b"), "Ok."]
    flow, _llm, tools = _flow(script, context_token_limit=600)
    await _turns(flow, tools, ["Hello", "Are a and b on file?"], RunShape(tool_rounds=3))
    # The last turn alone is over the limit: no cut keeps a user message.
    assert flow.history.model.plan_checkpoint(0.4, when_over=0.8) is None


async def test_a_checkpoint_planned_before_the_history_changed_is_refused():
    from pyllments.elements.history_handler import StaleCheckpoint

    long = "word " * 120
    flow, _llm, tools = _flow([f"One {long}", f"Two {long}", "Three."], context_token_limit=250)
    await _turns(flow, tools, ["First?", "Second?"])
    history = flow.history.model
    plan = history.plan_checkpoint(0.4)
    assert plan is not None
    await _turns(flow, tools, ["Third?"])
    with pytest.raises(StaleCheckpoint):
        history.apply_checkpoint("So far.", plan)


async def test_a_checkpoint_with_nothing_due_asks_for_no_note():
    flow, _llm, tools = _flow(["Hi."], notes=["unused"])
    await _turns(flow, tools, ["Hello"])
    _run, outcome = await _checkpoint(flow, when_over=0.8)
    assert outcome.status == "done" and outcome.result is False
    assert flow.summarizer.llm.model.requests == []


async def test_a_note_that_fails_leaves_the_window_as_it_was():
    long = "word " * 120
    flow, _llm, tools = _flow(
        [f"One {long}", f"Two {long}"], context_token_limit=250, notes=["   "]
    )
    await _turns(flow, tools, ["First?", "Second?"])
    before = [p.model.content for p in flow.history.model.get_context_payloads()]
    _run, outcome = await _checkpoint(flow)
    assert outcome.status == "error" and "empty" in outcome.error
    assert flow.history.model.note is None
    assert [p.model.content for p in flow.history.model.get_context_payloads()] == before
    # Nothing is left waiting: the next checkpoint may ask again.
    assert flow.history._pending_checkpoint is None


async def test_cancelling_a_driven_run_stops_its_driver_at_once():
    import time

    flow, _llm, _tools = _flow(["Hi."])
    started = asyncio.Event()

    async def forever(_run, _input):
        started.set()
        await asyncio.Event().wait()

    run = flow.start(None, driver=forever)
    await started.wait()
    began = time.monotonic()
    outcome = await run.cancel(reason="superseded")
    assert outcome.status == "cancelled"
    assert time.monotonic() - began < 1, "not after the grace period"
    assert flow.run is None
