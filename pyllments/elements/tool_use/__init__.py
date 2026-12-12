from .tool_use_element import ToolUseElement
from .tool_use_model import ToolUseModel, build_adapters
from .tool_adapter import Bills, ToolAdapter, ToolCallError, ToolSpec, ToolResult, ToolError
from .function_tool_adapter import FunctionToolAdapter, tool_spec
from .tool_guards import STEP_LIMIT_TEXT, allowance_limit_text, fit_result_value
from .tool_invocation_context import (
    AbortSignal,
    ToolCancelled,
    ToolInvocationContext,
)

__all__ = [
    "ToolUseElement",
    "ToolUseModel",
    "Bills",
    "ToolAdapter",
    "ToolSpec",
    "ToolResult",
    "ToolError",
    "ToolCallError",
    "MCPToolAdapter",
    "FunctionToolAdapter",
    "tool_spec",
    "STEP_LIMIT_TEXT",
    "allowance_limit_text",
    "fit_result_value",
    "AbortSignal",
    "ToolCancelled",
    "ToolInvocationContext",
    "build_adapters",
]


def __getattr__(name):
    # The MCP adapter imports the mcp client, which the Worker edition lacks.
    if name == "MCPToolAdapter":
        from .mcp_tool_adapter import MCPToolAdapter

        return MCPToolAdapter
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
