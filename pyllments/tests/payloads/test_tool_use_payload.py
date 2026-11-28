import pytest

from pyllments.base.payload_base import SealedPayloadError
from pyllments.payloads import ToolUsePayload


def test_tool_use_payload_lifecycle_and_sealing():
    payload = ToolUsePayload(executor_element_name="main_tools")
    index = payload.model.add_tool_call(
        adapter_name="functions",
        tool_name="ping",
        model_tool_name="functions_ping",
        parameters={"x": 1},
        permission_required=True,
    )
    assert payload.model.needs_permission()
    payload.model.apply_permission_request()
    assert payload.model.tool_calls[index]["status"] == "awaiting_permission"

    # Unfinished payload cannot be sealed.
    with pytest.raises(ValueError, match="pending"):
        payload.finish()

    payload.model.approve()
    assert payload.model.can_execute(index)
    payload.model.attach_result(
        index,
        {"content": [{"type": "text", "text": "pong"}], "raw": None, "metadata": {}},
    )
    assert payload.model.completed
    assert "pong" in payload.model.content

    payload.finish()
    assert payload.sealed is True
    assert "pong" in payload.model.content
    with pytest.raises(SealedPayloadError):
        payload.model.status = "running"
    with pytest.raises(SealedPayloadError):
        payload.model.attach_error(index, {"type": "Err", "message": "late", "retryable": False, "details": {}})


def test_tool_use_payload_denial():
    payload = ToolUsePayload(executor_element_name="main_tools")
    payload.model.add_tool_call(
        adapter_name="mcp",
        provider_name="fs",
        tool_name="delete",
        model_tool_name="fs_delete",
        permission_required=True,
    )
    payload.model.deny(reason="nope")
    assert payload.model.completed
    assert "denied" in payload.model.content.lower() or payload.model.status == "completed"
    payload.finish()
    assert payload.sealed is True


def test_tool_use_payload_is_pure_data_without_executor_methods():
    payload = ToolUsePayload(executor_element_name="main_tools")
    assert not hasattr(payload, "execute_approved")
    assert not hasattr(payload, "bind_executor")
    assert not hasattr(ToolUsePayload, "register_executor")


def test_tool_calls_are_list_without_generated_ids():
    payload = ToolUsePayload(executor_element_name="main_tools")
    payload.model.add_tool_call(
        adapter_name="functions",
        tool_name="ping",
        model_tool_name="functions_ping",
    )
    assert isinstance(payload.model.tool_calls, list)
    assert "tool_use_id" not in payload.model.tool_calls[0]
    assert "payload_id" not in payload.param
    assert "correlation_id" not in payload.param
