"""Flow: wired element graph with one-run-at-a-time execution and cache save/load.

A Flow wraps a wired set of pyllments elements, binds ``element.flow = self``
on each member, enforces one live :class:`Run` at a time (G11), stamps/filters
payloads by ``run_id`` through ports, and exposes ``records()`` / ``load()``
for per-owner cache hydration (ADR 0023).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any

from pyllments.base.element_base import Element
from pyllments.elements.pipe import PipeElement
from pyllments.payloads import MessagePayload
from pyllments.ports.ports import InputPort, OutputPort
from pyllments.runtime.run import (
    Run,
    RunBusyError,
    RunEvent,
    RunOutcome,
    RunShape,
)

if TYPE_CHECKING:
    from pyllments.elements.chat_gateway import ChatGatewayElement
    from pyllments.elements.history_handler import HistoryHandlerElement


class Flow:
    """Wired pyllments graph that runs disposable :class:`Run` executions.

    Works for both chat flows (with a ``gateway``) and arbitrary element graphs
    (with an ``entry`` port/element/callable and a ``result_port``).
    """

    def __init__(
        self,
        elements: Iterable[Element] = (),
        *,
        entry: Element | InputPort | Callable[[Run, Any], Awaitable[None]] | None = None,
        result_port: OutputPort | None = None,
        history: HistoryHandlerElement | None = None,
        gateway: ChatGatewayElement | None = None,
        cancel_grace_seconds: float = 5.0,
    ):
        self.elements: list[Element] = []
        self.entry = entry
        self.result_port = result_port
        self.history = history
        self.gateway = gateway
        self.cancel_grace_seconds = float(cancel_grace_seconds)

        self._active_run: Run | None = None
        self._ended_run_ids: deque[str] = deque(maxlen=256)
        self._ended_run_set: set[str] = set()
        self._result_sink: PipeElement | None = None
        self._entry_driver: PipeElement | None = None

        seen: set[int] = set()
        for candidate in (*elements, history, gateway):
            if isinstance(candidate, Element) and id(candidate) not in seen:
                seen.add(id(candidate))
                self.elements.append(candidate)
                candidate.flow = self  # and the elements it adopted
        if isinstance(entry, Element) and id(entry) not in seen:
            seen.add(id(entry))
            self.elements.append(entry)
            entry.flow = self
        elif isinstance(entry, InputPort):
            if isinstance(entry.containing_element, Element):
                owner = entry.containing_element
                if id(owner) not in seen:
                    seen.add(id(owner))
                    self.elements.append(owner)
                    owner.flow = self
            driver = PipeElement(name="flow_entry_driver")
            driver.flow = self
            driver.ports.pipe_output.connect(entry)
            self._entry_driver = driver
            self.elements.append(driver)

        if self.history is not None and self.history.model._history_store is None:
            self.history.model._managed_by_flow = True

        if self.result_port is not None:
            self._attach_result_port(self.result_port)

    def _attach_result_port(self, port: OutputPort) -> None:
        def _on_result(payload: Any) -> Any:
            run = self._active_run
            if run is not None and not run.is_done and not run.is_cancelling:
                run.complete(result=payload)
            return payload

        sink = PipeElement(name="flow_result_sink", receive_callback=_on_result)
        sink.flow = self
        port.connect(sink.ports.pipe_input)
        self._result_sink = sink
        self.elements.append(sink)

    @property
    def run(self) -> Run | None:
        """The currently active Run on this flow, or None when idle."""
        if self._active_run is not None and self._active_run.is_done:
            return None
        return self._active_run

    def is_ended_run(self, run_id: str | None) -> bool:
        """Whether ``run_id`` belongs to a run on this flow that has already ended."""
        return bool(run_id) and run_id in self._ended_run_set

    def _on_run_finished(self, run: Run) -> None:
        if len(self._ended_run_ids) == self._ended_run_ids.maxlen:
            oldest = self._ended_run_ids.popleft()
            self._ended_run_set.discard(oldest)
        self._ended_run_ids.append(run.run_id)
        self._ended_run_set.add(run.run_id)
        if self._active_run is run:
            self._active_run = None

    async def cancel_running(self, *, reason: str = "superseded") -> RunOutcome | None:
        """Cancel the currently running run (if any) and wait for it to settle."""
        active = self.run
        if active is None:
            return None
        return await active.cancel(reason=reason)

    async def astart(
        self,
        input_value: Any,
        *,
        shape: RunShape | None = None,
        on_step: Callable[[int, list[Any], list[Any]], Any] | None = None,
        run_id: str | None = None,
        resume: list[dict[str, Any]] | None = None,
        resume_count: int = 0,
        cancel_running: bool = False,
        cancel_reason: str = "superseded",
        driver: Callable[[Run, Any], Awaitable[Any]] | None = None,
    ) -> Run:
        """Start a new run, optionally cancelling and settling any running run first."""
        while cancel_running and self.run is not None:
            await self.cancel_running(reason=cancel_reason)
        return self.start(
            input_value,
            shape=shape,
            on_step=on_step,
            run_id=run_id,
            resume=resume,
            resume_count=resume_count,
            driver=driver,
        )

    def start(
        self,
        input_value: Any,
        *,
        shape: RunShape | None = None,
        on_step: Callable[[int, list[Any], list[Any]], Any] | None = None,
        run_id: str | None = None,
        resume: list[dict[str, Any]] | None = None,
        resume_count: int = 0,
        driver: Callable[[Run, Any], Awaitable[Any]] | None = None,
    ) -> Run:
        """Claim this flow synchronously and start a disposable :class:`Run`.

        ``driver`` runs this one run instead of the flow's gateway or entry: work
        on the flow between turns, such as ``history.checkpoint()``. Its elements
        see the run as their own (its shape, its replies, its cancellation), and
        the run ends with what ``driver(run, input_value)`` returns unless it
        ended the run itself. Cancelling the run cancels the driver at once.

        Raises :class:`RunBusyError` if another run is currently active.
        """
        if self.run is not None:
            raise RunBusyError(
                f"Flow already has an active run ({self.run.run_id}); "
                "await flow.cancel_running() or use flow.astart(..., cancel_running=True)."
            )

        run = Run(
            self,
            shape=shape,
            run_id=run_id,
            on_step=on_step,
            cancel_grace_seconds=self.cancel_grace_seconds,
            resume_records=resume,
            resume_count=resume_count,
        )
        self._active_run = run

        if (
            run.shape.max_resumes is not None
            and run.resume_count > run.shape.max_resumes
        ):
            run.fail(
                f"Run exceeded max_resumes ({run.shape.max_resumes})",
                reason="resume_limit_exceeded",
            )
            return run

        if driver is not None:
            run.spawn(self._drive_task(run, driver, input_value), name=f"flow-task-{run.run_id}")
        elif self.gateway is not None and self.entry is None:
            run.spawn(self._drive_gateway(run, input_value), name=f"flow-gateway-{run.run_id}")
        elif callable(self.entry):
            run.spawn(self._drive_callable(run, self.entry, input_value), name=f"flow-entry-{run.run_id}")
        elif isinstance(self.entry, PipeElement):
            run.spawn(self._drive_pipe(run, self.entry, input_value), name=f"flow-pipe-{run.run_id}")
        elif isinstance(self.entry, InputPort):
            run.spawn(self._drive_input_port(run, self.entry, input_value), name=f"flow-port-{run.run_id}")
        else:
            run.fail("Flow has no gateway or entry configured", reason="execution_error")

        return run

    async def _drive_callable(
        self,
        run: Run,
        entry: Callable[[Run, Any], Awaitable[None]],
        input_value: Any,
    ) -> None:
        try:
            res = entry(run, input_value)
            if asyncio.iscoroutine(res):
                await res
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            run.fail(exc)

    async def _drive_task(
        self,
        run: Run,
        driver: Callable[[Run, Any], Awaitable[Any]],
        input_value: Any,
    ) -> None:
        # A driver has no other way to hear a cancel: stop it at once rather than
        # after the run's grace period, so whatever cancelled it is not kept waiting.
        task = asyncio.current_task()
        run.add_cancel_hook(lambda _reason: task.cancel() if task is not None else None)
        try:
            result = driver(run, input_value)
            if asyncio.iscoroutine(result):
                result = await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            run.fail(exc)
            return
        if not run.is_done and not run.is_cancelling:
            run.complete(result=result)

    async def _drive_pipe(self, run: Run, pipe: PipeElement, input_value: Any) -> None:
        try:
            await pipe.async_send_payload(input_value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            run.fail(exc)

    async def _drive_input_port(self, run: Run, port: InputPort, input_value: Any) -> None:
        try:
            assert self._entry_driver is not None
            await self._entry_driver.async_send_payload(input_value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            run.fail(exc)

    async def _drive_gateway(self, run: Run, input_value: Any) -> None:
        """Drive one ChatGatewayElement turn from submission to single terminal outcome."""
        gateway = self.gateway
        assert gateway is not None

        if isinstance(input_value, dict):
            prompt = str(input_value.get("prompt", ""))
            facts = input_value.get("facts")
            role = str(input_value.get("role", "user"))
        elif isinstance(input_value, MessagePayload):
            prompt = input_value.model.content
            facts = None
            role = input_value.model.role
        else:
            prompt = str(input_value)
            facts = None
            role = "user"

        turn = gateway.submit_message(prompt, role=role, facts=facts)
        turn_id = turn.turn_id

        def _cancel_gateway(_reason: str) -> None:
            state = gateway.model.get_turn_state(turn_id)
            if state is not None and not state.cancelled and not state.done:
                gateway.cancel(turn_id)

        run.add_cancel_hook(_cancel_gateway)

        final_parts: list[str] = []
        round_index = 0
        try:
            async with contextlib.aclosing(turn.stream()) as stream:
                async for event in stream:
                    if run.is_cancelling:
                        _cancel_gateway("cancelled")
                        break
                    if event.type == "token":
                        if event.content_delta:
                            final_parts.append(event.content_delta)
                        run.publish(
                            RunEvent(
                                run_id=run.run_id,
                                type="token",
                                content_delta=event.content_delta,
                                round_index=round_index,
                            )
                        )
                    elif event.type == "tool_call_delta":
                        run.publish(
                            RunEvent(
                                run_id=run.run_id,
                                type="tool_call_delta",
                                payload=event.tool_call_delta,
                                round_index=round_index,
                            )
                        )
                    elif event.type == "tool_calls_complete":
                        step_round = event.round_index if event.round_index is not None else round_index
                        # Record round usage now so mid-tool cancels keep it; on_step fires
                        # at the whole-step boundary once tool_results are committed (G12).
                        run.record_round_usage(step_round, event.usage)
                        run.publish(
                            RunEvent(
                                run_id=run.run_id,
                                type="tool_calls_complete",
                                tool_calls=event.tool_calls,
                                round_index=step_round,
                                usage=event.usage,
                            )
                        )
                        round_index = step_round + 1
                    elif event.type == "tool_results":
                        run.publish(
                            RunEvent(
                                run_id=run.run_id,
                                type="tool_results",
                                tool_results=event.tool_results,
                                round_index=event.round_index,
                            )
                        )
                    elif event.type == "error":
                        step_round = event.round_index if event.round_index is not None else round_index
                        if event.usage is not None:
                            run.record_round_usage(step_round, event.usage)
                        err_msg = str(event.error or "turn_error")
                        raw = getattr(event, "raw", None)
                        run.fail(raw if isinstance(raw, BaseException) else err_msg)
                        return
                    elif event.type == "cancelled":
                        step_round = event.round_index if event.round_index is not None else round_index
                        if event.usage is not None:
                            run.record_round_usage(step_round, event.usage)
                        if not run.is_done and not run.is_cancelling:
                            pending_aborts = [t for t in list(gateway._pending_abort_tasks) if not t.done()]
                            if pending_aborts:
                                await asyncio.gather(*pending_aborts, return_exceptions=True)
                            await run.cancel(reason="cancelled")
                        return
                    elif event.type == "done":
                        step_round = event.round_index if event.round_index is not None else round_index
                        # Wait for finished assistant reply to reach history before step save/complete.
                        await gateway.ports.output["assistant_message_output"].drain()
                        state = gateway.model.get_turn_state(turn_id)
                        if state is not None and step_round < len(state.assistant_messages):
                            last_reply = state.assistant_messages[step_round]
                            await run.record_step(
                                step_round,
                                usage=event.usage or last_reply.model.usage,
                                payloads=[last_reply],
                            )
                        elif state is None and event.usage is not None:
                            await run.record_step(step_round, usage=event.usage)
                        run.complete(result="".join(final_parts))
                        return
        except asyncio.CancelledError:
            _cancel_gateway("cancelled")
            raise
        except Exception as exc:
            _cancel_gateway("error")
            run.fail(exc)
            return

        if run.is_cancelling:
            # Wait briefly for gateway's abort task to commit cancelled tool records.
            pending_aborts = [t for t in list(gateway._pending_abort_tasks) if not t.done()]
            if pending_aborts:
                await asyncio.gather(*pending_aborts, return_exceptions=True)

    # --- Cache hydration contract (ADR 0023 / Change 3) ----------------------

    def records(self) -> list[dict[str, Any]]:
        """Serialize the flow's history records (with tokens and usage) for caching."""
        if self.history is None:
            return []
        return self.history.model.export_records()

    def load(self, records: list[dict[str, Any]]) -> dict[str, int]:
        """Hydrate the flow's history from cached records, repairing any broken tool pairs."""
        if self.history is None:
            return {"synthesized_results": 0, "dropped_orphans": 0}
        return self.history.model.load_records(records)

    def prompt_size(
        self,
        extra_text: str | None = None,
        *,
        model: str | None = None,
    ) -> tuple[int, str]:
        """Compute current prompt size using the G7 anchor rule (+ optional new message text)."""
        from pyllments.common.token_estimate import estimate_tokens
        from pyllments.elements.history_handler import prompt_size as _prompt_size

        if self.history is None:
            return (estimate_tokens(extra_text) if extra_text else 0), "estimated"
        payloads = self.history.model.get_context_payloads()
        size, mode = _prompt_size(payloads, model=model)
        if extra_text:
            size += estimate_tokens(extra_text)
        return size, mode
