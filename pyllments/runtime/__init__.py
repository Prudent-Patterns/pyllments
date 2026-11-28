"""Runtime primitives (lazy exports to avoid circular imports with elements/ports)."""

__all__ = [
    "ContextTooLongError",
    "Flow",
    "RUN_REASONS",
    "RUN_STATUSES",
    "Run",
    "RunBusyError",
    "RunEvent",
    "RunOutcome",
    "RunShape",
    "ToolAllowance",
]


def __getattr__(name: str):
    if name == "Flow":
        from pyllments.runtime.flow import Flow

        return Flow
    if name in {
        "RUN_REASONS",
        "RUN_STATUSES",
        "Run",
        "RunBusyError",
        "RunEvent",
        "RunOutcome",
        "RunShape",
        "ToolAllowance",
    }:
        from pyllments.runtime import run as _run

        return getattr(_run, name)
    if name == "ContextTooLongError":
        from pyllments.elements.llm_chat.http_chat_model import ContextTooLongError

        return ContextTooLongError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
