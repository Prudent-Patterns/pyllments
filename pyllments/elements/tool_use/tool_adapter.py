from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from pyllments.elements.tool_use.tool_invocation_context import ToolInvocationContext


@dataclass(frozen=True)
class Bills:
    """What a billable tool charges per call: item, class, and unit quantity."""

    item: str
    cls: str
    quantity: int | Callable[[Any], int] = 1


@dataclass
class ToolSpec:
    """Normalized tool definition exposed to ToolUseElement."""

    adapter_name: str
    provider_name: str | None
    tool_name: str
    model_tool_name: str
    description: str
    parameters_schema: dict[str, Any]
    permission_required: bool = False
    parallel_safe: bool = True
    cuttable: bool = True
    bills: Any | None = None
    timeout: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolResult:
    """Normalized successful tool execution result."""

    content: list[dict[str, Any]]
    raw: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "raw": self.raw,
            "metadata": self.metadata,
        }


@dataclass
class ToolError:
    """A tool call's failure as recorded on its record and read by the model.

    ``message`` says why it failed in plain words; ``fix`` what to do instead
    (valid values, the call to make first); ``retryable`` whether the same call
    could work if made again.
    """

    type: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)
    fix: str | None = None

    def to_dict(self) -> dict[str, Any]:
        error = {
            "type": self.type,
            "message": self.message,
            "retryable": self.retryable,
            "details": self.details,
        }
        if self.fix:
            error["fix"] = self.fix
        return error


class ToolCallError(Exception):
    """Raised by a tool for a failure the model can correct.

    The model reads ``why``, then ``fix`` if given, and whether the same call
    could work again (``retryable``), and decides its next call from them.
    """

    def __init__(
        self,
        why: str,
        *,
        fix: str | None = None,
        retryable: bool = False,
        code: str = "ToolCallError",
        details: dict[str, Any] | None = None,
    ):
        super().__init__(why)
        self.why = why
        self.fix = fix
        self.retryable = retryable
        self.code = code
        self.details = dict(details or {})

    def to_error(self) -> ToolError:
        return ToolError(
            type=self.code,
            message=self.why,
            retryable=self.retryable,
            details=self.details,
            fix=self.fix,
        )


class ToolAdapter(Protocol):
    """Backend-facing tool adapter contract."""

    name: str

    async def setup(self) -> None: ...

    async def list_tools(self) -> dict[str, ToolSpec]: ...

    async def call_tool(
        self,
        *,
        provider_name: str | None,
        tool_name: str,
        parameters: dict | None,
        context: ToolInvocationContext | None = None,
    ) -> ToolResult: ...

    async def close(self) -> None: ...
