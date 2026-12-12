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
    "resume_limit_exceeded",
    "execution_error",
)


class RunBusyError(RuntimeError):
    """Raised when ``Flow.start`` is called while another run is still live on the flow."""


@dataclass(frozen=True)
class ToolAllowance:
    """Per-run allowance for one billable tool item/class pair."""

    item: str
    cls: str
    quantity: int


@dataclass(frozen=True)
class RunShape:
    """Immutable settings handed once to ``flow.start(input, shape=...)`` (G10).

    Standard fields are read directly by pyllments elements (LLMChatElement,
    ChatGatewayElement, HistoryHandlerElement, ToolUseElement). Host-specific
    settings travel in ``extra``.
    """

    model: str | None = None
    effort: str | None = None
    max_tokens: int | None = None
    tool_rounds: int | None = None
    parallel_tools: int | None = None
    history_tokens: int | None = None
    tool_result_tokens: int | None = None
    estimate_margin_percent: int = 100
    tool_allowances: tuple[ToolAllowance, ...] | None = None
    first_byte_timeout: float | None = None
    stream_idle_timeout: float | None = None
    tool_timeout: float | None = None
    deadline: float | None = None
    max_resumes: int | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.estimate_margin_percent < 100:
            raise ValueError("estimate_margin_percent must be at least 100")
        if self.tool_rounds is not None and self.tool_rounds < 0:
            raise ValueError("tool_rounds must be >= 0")
        if self.parallel_tools is not None and self.parallel_tools < 0:
            raise ValueError("parallel_tools must be >= 0")
        if self.tool_result_tokens is not None and self.tool_result_tokens < 1:
            raise ValueError("tool_result_tokens must be >= 1")
        if self.max_resumes is not None and self.max_resumes < 0:
            raise ValueError("max_resumes must be >= 0")
        if self.tool_allowances is not None:
            normalized: list[ToolAllowance] = []
            for entry in self.tool_allowances:
                if isinstance(entry, ToolAllowance):
                    item_allowance = entry
                elif isinstance(entry, Mapping):
                    item_allowance = ToolAllowance(
                        item=str(entry["item"]),
                        cls=str(entry.get("cls", entry.get("class", ""))),
                        quantity=int(entry["quantity"]),
                    )
                elif isinstance(entry, (tuple, list)) and len(entry) == 3:
                    item_allowance = ToolAllowance(
                        item=str(entry[0]), cls=str(entry[1]), quantity=int(entry[2])
                    )
                elif hasattr(entry, "item") and hasattr(entry, "cls") and hasattr(entry, "quantity"):
                    item_allowance = ToolAllowance(
                        item=str(entry.item),
                        cls=str(entry.cls),
                        quantity=int(entry.quantity),
                    )
                else:
                    raise ValueError(f"Unsupported tool allowance entry: {entry!r}")
                if item_allowance.quantity < 0:
                    raise ValueError(f"ToolAllowance quantity must be >= 0, got {item_allowance.quantity}")
                normalized.append(item_allowance)
            object.__setattr__(self, "tool_allowances", tuple(normalized))
        frozen_extra = MappingProxyType(dict(self.extra or {}))
        object.__setattr__(self, "extra", frozen_extra)

    def estimate_limit(self, model_tokens: int) -> int:
        """Maximum estimated tokens that stay within ``model_tokens`` under ``estimate_margin_percent``."""
        return int(model_tokens) * 100 // int(self.estimate_margin_percent)

    def allowance(self, item: str, cls: str) -> int:
        """Allowance for ``(item, cls)``; returns 0 when not listed in ``tool_allowances``."""
        if not self.tool_allowances:
            return 0
        for entry in self.tool_allowances:
            if entry.item == item and entry.cls == cls:
                return entry.quantity
        return 0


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
    # The exception that ended the run, when one did: a ``ProviderError`` says
    # whether output had begun (``phase``) and whether a new run could succeed.
    cause: BaseException | None = None


_SENTINEL = object()


def classify_error_reason(exc: BaseException | str) -> str:
    """Map an exception or error message to a closed RUN_REASONS code."""
    from pyllments.elements.llm_chat.http_chat_model import ProviderError

    if isinstance(exc, ProviderError):
        if exc.kind == "context_too_long":
            return "context_too_long"
        if exc.kind == "stalled":
            return "stream_stalled"
        return "provider_error"
    if isinstance(exc, TimeoutError):
        return "deadline_exceeded"
    text = str(exc).lower()
    if "tool_round_budget_exhausted" in text:
        return "tool_rounds_exhausted"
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
        resume_records: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        resume_count: int = 0,
    ):
        self.flow = flow
        self.shape = shape or RunShape()
        self.run_id = run_id or str(uuid4())
        self.on_step = on_step
        self.cancel_grace_seconds = float(cancel_grace_seconds)
        self.resume_records: tuple[dict[str, Any], ...] = tuple(
            dict(record) for record in (resume_records or ())
        )
        self.resume_count = int(resume_count)
        if self.resume_count < 0:
            raise ValueError("resume_count must be >= 0")

        self._loop = asyncio.get_running_loop()
        self._done_future: asyncio.Future[RunOutcome] = self._loop.create_future()
        self._outcome: RunOutcome | None = None
        self._cancelling = False
        self._cancel_task: asyncio.Task[RunOutcome] | None = None

        self._tasks: set[asyncio.Task[Any]] = set()
        self._cancel_hooks: list[Callable[[str], Awaitable[None] | None]] = []
        self._done_hooks: list[Callable[[RunOutcome], None]] = []
        self._replies: list[Any] = []
        self._round_usages: dict[int, Usage] = {}
        self._extra_lines: dict[int, list[UsageLine]] = {}
        self._partial_lines: dict[int, list[UsageLine]] = {}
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

    @property
    def replies(self) -> tuple[Any, ...]:
        """The provider replies of this run, one per round begun, in order."""
        return tuple(self._replies)

    def tool_lines(self) -> dict[int, tuple[UsageLine, ...]]:
        """Billable non-model usage (paid tools) attached to each round, by round index."""
        return {index: tuple(lines) for index, lines in self._extra_lines.items()}

    def add_cancel_hook(self, hook: Callable[[str], Awaitable[None] | None]) -> None:
        """Register a cooperative stop callback invoked on ``run.cancel()``."""
        self._cancel_hooks.append(hook)

    def add_done_hook(self, hook: Callable[[RunOutcome], None]) -> None:
        """Register a synchronous cleanup callback invoked once when the run ends."""
        if self._outcome is not None:
            hook(self._outcome)
            return
        self._done_hooks.append(hook)

    def register_reply(self, reply: Any) -> None:
        """Track a provider MessagePayload emitted during this run for usage rollup."""
        if not any(existing is reply for existing in self._replies):
            self._replies.append(reply)

    def drop_reply(self, reply: Any) -> bool:
        """Remove a discarded reply (e.g. pre-output ContextTooLongError before round-0 retry)."""
        for idx, existing in enumerate(self._replies):
            if existing is reply:
                self._replies.pop(idx)
                return True
        return False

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

    def record_round_usage(self, round_index: int, usage: Usage | None) -> None:
        """Store a round's model usage without firing the whole-step ``on_step`` hook."""
        if usage is not None:
            self._round_usages[round_index] = usage

    async def record_step(
        self,
        round_index: int,
        usage: Usage | None = None,
        payloads: list[Any] | None = None,
        *,
        partial: bool = False,
    ) -> bool:
        """Record a committed step's usage and await ``on_step`` once per whole step.

        When ``partial=True`` (a finished item in a still-open resumable batch),
        ``on_step`` is awaited with that item's payloads and lines without
        marking the whole step closed. Returns ``False`` only if ``on_step``
        explicitly returned ``False`` to request stopping before the next step.
        """
        if partial:
            lines: list[UsageLine] = list(usage.lines) if usage is not None else []
            if lines:
                self._partial_lines.setdefault(round_index, []).extend(lines)
            if self.on_step is not None:
                res = self.on_step(round_index, lines, list(payloads or ()))
                if asyncio.iscoroutine(res):
                    res = await res
                if res is False:
                    return False
            return True

        if usage is not None:
            self._round_usages[round_index] = usage
        if round_index in self._step_fired:
            return True
        self._step_fired.add(round_index)
        resolved_usage = usage or self._round_usages.get(round_index)
        lines = []
        if resolved_usage is not None:
            lines.extend(resolved_usage.lines)
        lines.extend(self._extra_lines.get(round_index, ()))
        if self.on_step is not None:
            res = self.on_step(round_index, lines, list(payloads or ()))
            if asyncio.iscoroutine(res):
                res = await res
            if res is False:
                return False
        return True

    def add_usage_lines(self, round_index: int, lines: list[UsageLine]) -> None:
        """Attach non-model billable usage lines (e.g. paid tools) to a step."""
        self._extra_lines.setdefault(round_index, []).extend(lines)

    async def record_usage_lines(self, round_index: int, lines: list[UsageLine]) -> None:
        """Attach billable tool usage lines and notify ``on_step`` if the round already fired."""
        if not lines:
            return
        self.add_usage_lines(round_index, lines)
        if round_index in self._step_fired and self.on_step is not None:
            res = self.on_step(round_index, list(lines), [])
            if asyncio.iscoroutine(res):
                await res

    def current_usage(self) -> TurnUsage:
        """Aggregate usage from recorded steps, partial saves, and tracked replies."""
        rounds: list[Usage] = []
        if self._replies:
            for idx, reply in enumerate(self._replies):
                reply_usage = getattr(getattr(reply, "model", None), "usage", None)
                recorded = self._round_usages.get(idx)
                chosen = reply_usage or recorded
                extra = [*self._extra_lines.get(idx, ()), *self._partial_lines.get(idx, ())]
                if chosen is not None and extra:
                    rounds.append(Usage(lines=chosen.lines + tuple(extra)))
                elif chosen is not None:
                    rounds.append(chosen)
                elif extra:
                    rounds.append(Usage(lines=tuple(extra)))
            for idx in sorted(
                i
                for i in (set(self._extra_lines) | set(self._partial_lines))
                if i >= len(self._replies)
            ):
                extra = [*self._extra_lines.get(idx, ()), *self._partial_lines.get(idx, ())]
                if extra:
                    rounds.append(Usage(lines=tuple(extra)))
            return TurnUsage.from_rounds(rounds, request_count=len(self._replies))

        for idx in sorted(set(self._round_usages) | set(self._extra_lines) | set(self._partial_lines)):
            chosen = self._round_usages.get(idx)
            extra = [*self._extra_lines.get(idx, ()), *self._partial_lines.get(idx, ())]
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
        cause = error if isinstance(error, BaseException) else None
        return self._finalize(status="error", reason=resolved_reason, error=message, cause=cause)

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
        cause: BaseException | None = None,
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
            cause=cause,
        )
        self._outcome = outcome
        self.flow._on_run_finished(self)

        for done_hook in list(self._done_hooks):
            try:
                done_hook(outcome)
            except Exception as exc:
                logger.debug("Run {} done hook error: {!r}", self.run_id, exc)
        self._done_hooks.clear()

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
