"""Disposable run primitives: RunShape, RunEvent, RunOutcome, and Run.

A Run is one disposable execution of a Flow (ADR 0023, G8-G11):
- immutable settings handed once via ``RunShape``;
- owns every background task spawned during the run;
- cooperative cancel -> grace period -> hard cancel;
- deadline enforcement;
- push-based event fan-out to any number of readers;
- ends exactly once with a closed status/reason, result/error, and TurnUsage.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from loguru import logger

from pyllments.payloads.message.usage import TurnUsage, Usage, UsageLine

if TYPE_CHECKING:
    from pyllments.runtime.flow import Flow


RUN_STATUSES = ("done", "error", "cancelled")

RUN_REASONS = (
    "completed",
    "cancelled",
    "superseded",
    "deadline_exceeded",
    "tool_rounds_exhausted",
    "context_too_long",
    "provider_error",
    "stream_stalled",
    "execution_error",
)


class RunBusyError(RuntimeError):
    """Raised when ``Flow.start`` is called while another run is still live on the flow."""


@dataclass(frozen=True)
class RunShape:
    """Immutable settings handed once to ``flow.start(input, shape=...)`` (G10).

    Standard fields are read directly by pyllments elements (LLMChatElement,
    ChatGatewayElement, HistoryHandlerElement, ToolUseElement). Host-specific
    limits (such as tool allowances) travel in ``extra``.
    """

    model: str | None = None
    effort: str | None = None
    max_tokens: int | None = None
    tool_rounds: int | None = None
    history_tokens: int | None = None
    first_byte_timeout: float | None = None
    stream_idle_timeout: float | None = None
    tool_timeout: float | None = None
    deadline: float | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        frozen_extra = MappingProxyType(dict(self.extra or {}))
        object.__setattr__(self, "extra", frozen_extra)


@dataclass(frozen=True)
class RunEvent:
    """One event published by a live Run to all subscribers."""

    run_id: str
    type: str
    payload: Any = None
    content_delta: str = ""
    tool_calls: list[dict[str, Any]] | None = None
    tool_results: list[dict[str, Any]] | None = None
    round_index: int | None = None
    usage: Usage | None = None
    turn_usage: TurnUsage | None = None
    error: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    """The single, immutable ending of a Run."""

    run_id: str
    status: str
    reason: str
    result: Any = None
    error: str | None = None
    usage: TurnUsage = field(default_factory=TurnUsage)


_SENTINEL = object()


def classify_error_reason(exc: BaseException | str) -> str:
    """Map an exception or error message to a closed RUN_REASONS code."""
    from pyllments.elements.llm_chat.http_chat_model import ContextTooLongError

    if isinstance(exc, ContextTooLongError):
        return "context_too_long"
    if isinstance(exc, TimeoutError):
        text = str(exc).lower()
        if "stalled" in text:
            return "stream_stalled"
        if "first-byte" in text or "request failed" in text:
            return "provider_error"
        return "deadline_exceeded"
    text = str(exc).lower()
    if "tool_round_budget_exhausted" in text:
        return "tool_rounds_exhausted"
    if "context_too_long" in text or "context_length_exceeded" in text or "prompt is too long" in text:
        return "context_too_long"
    if "stream stalled" in text:
        return "stream_stalled"
    if (
        "anthropic request failed" in text
        or "openai request failed" in text
        or "chat request failed" in text
        or "provider_error" in text
    ):
        return "provider_error"
    return "execution_error"


class Run:
    """One disposable execution owned by a :class:`Flow`.

    A Run owns every task spawned by elements during its execution, enforces
    deadlines and cooperative cancellation with a grace period, fans out
    ``RunEvent`` frames to any number of readers, collects per-step usage,
    and resolves ``done()`` exactly once.
    """

    def __init__(
        self,
        flow: Flow,
        *,
        shape: RunShape | None = None,
        run_id: str | None = None,
        on_step: Callable[[int, list[UsageLine], list[Any]], Any] | None = None,
        cancel_grace_seconds: float = 5.0,
    ):
        self.flow = flow
        self.shape = shape or RunShape()
        self.run_id = run_id or str(uuid4())
        self.on_step = on_step
        self.cancel_grace_seconds = float(cancel_grace_seconds)

        self._loop = asyncio.get_running_loop()
        self._done_future: asyncio.Future[RunOutcome] = self._loop.create_future()
        self._outcome: RunOutcome | None = None
        self._cancelling = False
        self._cancel_task: asyncio.Task[RunOutcome] | None = None

        self._tasks: set[asyncio.Task[Any]] = set()
        self._cancel_hooks: list[Callable[[str], Awaitable[None] | None]] = []
        self._replies: list[Any] = []
        self._round_usages: dict[int, Usage] = {}
        self._extra_lines: dict[int, list[UsageLine]] = {}
        self._step_fired: set[int] = set()

        self._event_buffer: list[RunEvent] = []
        self._subscribers: set[asyncio.Queue[Any]] = set()

        self._deadline_task: asyncio.Task[None] | None = None
        if self.shape.deadline is not None and self.shape.deadline > 0:
            self._deadline_task = self._loop.create_task(self._watch_deadline(self.shape.deadline))

    @property
    def is_done(self) -> bool:
        return self._outcome is not None

    @property
    def is_cancelling(self) -> bool:
        return self._cancelling

    @property
    def outcome(self) -> RunOutcome | None:
        return self._outcome

    def add_cancel_hook(self, hook: Callable[[str], Awaitable[None] | None]) -> None:
        """Register a cooperative stop callback invoked on ``run.cancel()``."""
        self._cancel_hooks.append(hook)

    def register_reply(self, reply: Any) -> None:
        """Track a provider MessagePayload emitted during this run for usage rollup."""
        if not any(existing is reply for existing in self._replies):
            self._replies.append(reply)

    def spawn(self, coro: Awaitable[Any], *, name: str | None = None) -> asyncio.Task[Any]:
        """Spawn a task owned by this run; an unhandled exception fails the run."""
        if self.is_done:
            # Close the coroutine cleanly so Python does not warn about unawaited coroutines.
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            task = self._loop.create_task(asyncio.sleep(0))
            return task

        task = self._loop.create_task(coro, name=name)
        setattr(task, "_pyllments_run_id", self.run_id)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not self.is_done and not self._cancelling:
            logger.debug("Run {} background task failed: {!r}", self.run_id, exc)
            self.fail(exc)

    async def _watch_deadline(self, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        if not self.is_done and not self._cancelling:
            await self._abort_for_error(
                f"Run exceeded deadline of {seconds}s",
                reason="deadline_exceeded",
            )

    def publish(self, event: RunEvent, *, _terminal: bool = False) -> None:
        """Buffer and push ``event`` to every subscriber without blocking."""
        if self._outcome is not None and not _terminal:
            return
        self._event_buffer.append(event)
        for queue in list(self._subscribers):
            queue.put_nowait(event)

    async def record_step(
        self,
        round_index: int,
        usage: Usage | None = None,
        payloads: list[Any] | None = None,
    ) -> None:
        """Record a step's usage lines and invoke ``on_step`` once per round."""
        if usage is not None:
            self._round_usages[round_index] = usage
        if round_index in self._step_fired:
            return
        self._step_fired.add(round_index)
        lines: list[UsageLine] = []
        if usage is not None:
            lines.extend(usage.lines)
        lines.extend(self._extra_lines.get(round_index, ()))
        if self.on_step is not None:
            res = self.on_step(round_index, lines, list(payloads or ()))
            if asyncio.iscoroutine(res):
                await res

    def add_usage_lines(self, round_index: int, lines: list[UsageLine]) -> None:
        """Attach non-model billable usage lines (e.g. paid tools) to a step."""
        self._extra_lines.setdefault(round_index, []).extend(lines)

    def current_usage(self) -> TurnUsage:
        """Aggregate usage from recorded steps and tracked replies."""
        rounds: list[Usage] = []
        if self._replies:
            for idx, reply in enumerate(self._replies):
                reply_usage = getattr(getattr(reply, "model", None), "usage", None)
                recorded = self._round_usages.get(idx)
                chosen = reply_usage or recorded
                extra = self._extra_lines.get(idx, [])
                if chosen is not None and extra:
                    rounds.append(Usage(lines=chosen.lines + tuple(extra)))
                elif chosen is not None:
                    rounds.append(chosen)
                elif extra:
                    rounds.append(Usage(lines=tuple(extra)))
            return TurnUsage.from_rounds(rounds, request_count=len(self._replies))

        for idx in sorted(set(self._round_usages) | set(self._extra_lines)):
            chosen = self._round_usages.get(idx)
            extra = self._extra_lines.get(idx, [])
            if chosen is not None and extra:
                rounds.append(Usage(lines=chosen.lines + tuple(extra)))
            elif chosen is not None:
                rounds.append(chosen)
            elif extra:
                rounds.append(Usage(lines=tuple(extra)))
        return TurnUsage.from_rounds(rounds, request_count=len(self._round_usages))

    def complete(self, result: Any = None, *, reason: str = "completed") -> RunOutcome:
        """Finish the run cleanly as ``done`` (idempotent)."""
        if self._outcome is not None:
            return self._outcome
        return self._finalize(status="done", reason=reason, result=result)

    def fail(self, error: BaseException | str, *, reason: str | None = None) -> RunOutcome:
        """Finish the run as ``error`` (idempotent)."""
        if self._outcome is not None:
            return self._outcome
        resolved_reason = reason or classify_error_reason(error)
        message = str(error) or resolved_reason
        return self._finalize(status="error", reason=resolved_reason, error=message)

    async def _abort_for_error(self, error: BaseException | str, *, reason: str) -> RunOutcome:
        """Stop in-flight work cooperatively, then seal the run as ``error``."""
        if self._outcome is not None:
            return self._outcome
        self._cancelling = True
        await self._stop_work(reason)
        return self.fail(error, reason=reason)

    async def cancel(self, *, reason: str = "cancelled") -> RunOutcome:
        """Cooperatively cancel the run, waiting up to ``cancel_grace_seconds`` to settle."""
        if self._outcome is not None:
            return self._outcome
        if self._cancel_task is not None:
            return await asyncio.shield(self._cancel_task)
        self._cancelling = True
        caller = asyncio.current_task()
        self._cancel_task = self._loop.create_task(self._do_cancel(reason, caller=caller))
        return await asyncio.shield(self._cancel_task)

    async def _do_cancel(
        self, reason: str, *, caller: asyncio.Task[Any] | None = None
    ) -> RunOutcome:
        if self._outcome is not None:
            return self._outcome
        await self._stop_work(reason, caller=caller)
        if self._outcome is not None:
            return self._outcome
        return self._finalize(
            status="cancelled",
            reason=reason,
            exclude={caller} if caller is not None else None,
        )

    async def _stop_work(
        self, reason: str, *, caller: asyncio.Task[Any] | None = None
    ) -> None:
        """Run cancel hooks, wait the grace period for tracked tasks, then hard-cancel stragglers."""
        current = asyncio.current_task()
        excluded = {t for t in (current, caller) if t is not None}
        for hook in list(self._cancel_hooks):
            try:
                res = hook(reason)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                logger.debug("Run {} cancel hook error: {!r}", self.run_id, exc)

        pending = [t for t in list(self._tasks) if not t.done() and t not in excluded]
        if pending and self.cancel_grace_seconds > 0:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=self.cancel_grace_seconds,
                )
            except asyncio.TimeoutError:
                pass

        stragglers = [t for t in list(self._tasks) if not t.done() and t not in excluded]
        for task in stragglers:
            task.cancel()
        if stragglers:
            await asyncio.gather(*stragglers, return_exceptions=True)

    def _finalize(
        self,
        *,
        status: str,
        reason: str,
        result: Any = None,
        error: str | None = None,
        exclude: set[asyncio.Task[Any]] | None = None,
    ) -> RunOutcome:
        if self._outcome is not None:
            return self._outcome
        if self._deadline_task is not None and not self._deadline_task.done():
            self._deadline_task.cancel()

        # Cancel any leftover background tasks if finishing without _stop_work.
        current = asyncio.current_task()
        excluded = {t for t in (current, *(exclude or ())) if t is not None}
        for task in list(self._tasks):
            if not task.done() and task not in excluded:
                task.cancel()

        usage = self.current_usage()
        outcome = RunOutcome(
            run_id=self.run_id,
            status=status,
            reason=reason,
            result=result,
            error=error,
            usage=usage,
        )
        self._outcome = outcome
        self.flow._on_run_finished(self)

        terminal_event = RunEvent(
            run_id=self.run_id,
            type=status,
            payload=result,
            turn_usage=usage,
            error=error,
            reason=reason,
        )
        self.publish(terminal_event, _terminal=True)
        for queue in list(self._subscribers):
            queue.put_nowait(_SENTINEL)

        if not self._done_future.done():
            self._done_future.set_result(outcome)
        return outcome

    async def done(self) -> RunOutcome:
        """Await the run's single terminal outcome."""
        return await asyncio.shield(self._done_future)

    async def events(self) -> AsyncIterator[RunEvent]:
        """Subscribe to this run's events from start to its single terminal event."""
        queue: asyncio.Queue[Any] = asyncio.Queue()
        for buffered in list(self._event_buffer):
            queue.put_nowait(buffered)
        if self._outcome is not None:
            queue.put_nowait(_SENTINEL)
        else:
            self._subscribers.add(queue)
        try:
            while True:
                item = await queue.get()
                if item is _SENTINEL:
                    break
                yield item
        finally:
            self._subscribers.discard(queue)
