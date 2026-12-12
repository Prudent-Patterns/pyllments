"""A failed tool call tells the model why, what to do instead, and whether to try again."""

from pyllments.elements.chat_gateway.chat_gateway_model import ChatGatewayModel, TurnState
from pyllments.elements.llm_chat.proposed_tool_use import proposed_tool_use_from_message
from pyllments.elements.tool_use import ToolCallError, ToolUseElement
from pyllments.payloads import MessagePayload, ToolUsePayload
from pyllments.payloads.tool_use.tool_messages import tool_result_text


def open_record(ref: str) -> str:
    """Open one record."""
    if not ref.startswith("medication:"):
        raise ToolCallError(f"No record for {ref}", fix="Use a ref from search, like medication:1a2b3c4d.")
    return "prednisone"


async def _run(calls):
    tools = ToolUseElement(name="tools", functions={"open_record": open_record}, prefix_names=False)
    await tools.model.await_ready()
    payload = proposed_tool_use_from_message(MessagePayload(role="assistant", content="", tool_calls=calls))
    tools._resolve_proposed_records(payload)
    await tools.execute_tool_use_payload(payload)
    return payload


def _call(name, arguments, call_id="c1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


async def test_a_tool_call_error_reaches_the_model_with_its_fix():
    payload = await _run([_call("open_record", '{"ref": "visit:3b9e01aa"}')])
    record = payload.model.tool_calls[0]
    assert record["status"] == "failed"
    assert tool_result_text(record) == (
        "Error: No record for visit:3b9e01aa\n"
        "To fix: Use a ref from search, like medication:1a2b3c4d."
    )


async def test_bad_arguments_and_unknown_tools_say_what_to_do():
    payload = await _run([_call("open_record", '{"wrong": 1}'), _call("nope", "{}", "c2")])
    bad_args, unknown = (tool_result_text(record) for record in payload.model.tool_calls)
    assert "To fix: Call it again with arguments that match its parameters." in bad_args
    assert "To fix: Call one of: open_record" in unknown


def test_the_notice_names_a_call_that_failed_the_same_way_twice():
    model = ChatGatewayModel(turn_notice_template="{{ repeated | join(', ') }}")
    state = TurnState(turn_id="t", user_message=MessagePayload(role="user", content="hi"))
    model._turn_states["t"] = state
    failed = {"status": "failed", "model_tool_name": "open_record", "error": {"message": "No record for x"}}
    for _ in range(2):
        payload = ToolUsePayload()
        payload.model.tool_calls = [dict(failed)]
        model.record_tool_results("t", payload)
    assert state.failed_calls == 2
    assert model.render_turn_notice("t") == "open_record"
