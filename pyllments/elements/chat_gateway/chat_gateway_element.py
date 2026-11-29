from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

import param

from pyllments.base.element_base import Element
from pyllments.elements.chat_gateway.chat_gateway_model import (
    ChatGatewayModel,
    PendingToolUseState,
)
from pyllments.elements.chat_gateway.pending_tool_use_store import (
    PendingToolUseSnapshot,
    PendingToolUseStore,
)
from pyllments.common.tool_permission import (
    apply_policy_decisions,
    build_tool_result_notice,
    build_tool_use_review,
    normalize_policy_response,
    pending_permission_indices,
    refresh_tool_use_review,
)
from pyllments.elements.chat_gateway.turn_handle import TurnHandle
from pyllments.elements.history_handler.history_store import (
    _deserialize_tool_use,
    _serialize_tool_use,
)
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.runtime.scheduler import schedule_task


class ChatGatewayElement(Element):
    """
    Chat-specific round loop between application code and Pyllments chat flows.

    Submits user messages into the graph, pairs assistant replies with tool
    rounds, enforces round/failure budgets and optional permission policy, and
    routes approved tool payloads strictly through ports (G4):
    ``approved_tool_use_output`` -> ``ToolUseElement.approved_tool_use_input`` ->
    ``ToolUseElement.tool_result_output`` -> ``tool_result_input``.

    Per-request options such as ``{"tool_choice": "none"}`` travel on the
    emitted ``turn_notice_output`` payload rather than a separate side-channel
    port (G5).

    Ports
    -----
    message_output : out
        User ``MessagePayload`` instances into the flow.
    assistant_message_input : in
        Live assistant ``MessagePayload`` from ``LLMChatElement``.
    assistant_message_output : out
        The same reply, finished and sealed, once per round.
    turn_notice_output : out
        System ``MessagePayload`` with ``lifetime="turn"`` emitted once per
        round as its last arrival; carries ``request_options`` when tools are
        turned off for that round.
    tool_use_input : in
        ``ToolUsePayload`` from ``ToolUseElement.tool_use_output``.
    approved_tool_use_output : out
        Approved ``ToolUsePayload`` routed to ``ToolUseElement.approved_tool_use_input``.
    tool_result_input : in
        Executed ``ToolUsePayload`` returning from ``ToolUseElement.tool_result_output``.
    tool_events_output : out
        Tool-call completion events as ``StructuredPayload``.
    tool_result_output : out
        Settled, sealed ``ToolUsePayload`` results for history/UI/context.
    """

    pending_store = param.Parameter(
        default=None,
        doc=(
            "Optional application-owned PendingToolUseStore used to persist "
            "pending tool permission reviews across process or UI restarts."
        ),
    )

    def __init__(self, **params):
        super().__init__(**params)
        self.model = ChatGatewayModel(**params)
        self.model._max_tool_rounds_getter = self._shape_tool_rounds
        self._pending_abort_tasks: set[asyncio.Task] = set()
        self._setup_ports()

    def _shape_tool_rounds(self) -> int | None:
        run = self.active_run
        if run is not None and run.shape.tool_rounds is not None:
            return int(run.shape.tool_rounds)
        return None

    def _setup_ports(self):
        self._message_output_setup()
        self._assistant_message_output_setup()
        self._turn_notice_output_setup()
        self._assistant_message_input_setup()
        self._tool_use_input_setup()
        self._approved_tool_use_output_setup()
        self._tool_result_input_setup()
        self._tool_events_output_setup()
        self._tool_result_output_setup()

    @staticmethod
    async def _invoke_hook(callback: Callable | None, *args: Any, **kwargs: Any) -> Any:
        """Run a sync or async application hook and return its result."""
        if callback is None:
            return None
        result = callback(*args, **kwargs)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    def _message_output_setup(self):
        async def pack(payload: MessagePayload) -> MessagePayload:
            return payload

        self.ports.add_output(name="message_output", pack_payload_callback=pack)

    def _turn_notice_output_setup(self):
        async def pack(payload: MessagePayload) -> MessagePayload:
            return payload

        self.ports.add_output(name="turn_notice_output", pack_payload_callback=pack)

    async def _emit_turn_notice(self, turn_id: str) -> None:
        """Tell the model where the turn stands before its next reply.

        Per-request options (``{"tool_choice": "none"}`` on a last round) travel
        on this notice payload so connection order never races (G5).
        """
        options = {"tool_choice": "none"} if self.model.next_round_is_last(turn_id) else None
        notice = MessagePayload(
            content=self.model.render_turn_notice(turn_id),
            role="system",
            lifetime="turn",
            request_options=options,
        )
        notice.finish()
        await self.ports.output["turn_notice_output"].stage_emit(payload=notice)

    def _assistant_message_output_setup(self):
        async def pack(payload: MessagePayload) -> MessagePayload:
            return payload

        self.ports.add_output(name="assistant_message_output", pack_payload_callback=pack)

    async def _emit_finished_reply(
        self,
        turn_id: str,
        round_index: int,
        *,
        allow_cancelled: bool = False,
        expected_reply: MessagePayload | None = None,
    ) -> None:
        """Emit a round's reply as finished, once, whichever path gets here first."""
        reply = self.model.claim_reply_emission(
            turn_id,
            round_index,
            allow_cancelled=allow_cancelled,
            expected_reply=expected_reply,
        )
        if reply is None:
            return
        if reply.finished and not reply.sealed:
            reply.finish()
        await self.ports.output["assistant_message_output"].stage_emit(payload=reply)

    async def _watch_reply(self, turn_id: str, round_index: int, payload: MessagePayload) -> None:
        """Wait for a live reply to finish, then emit it. Runs as the port's own task."""
        try:
            if not payload.finished:
                await payload.model.await_ready()
            if (
                payload.model.cancelled
                or getattr(payload.model, "_failed", False)
                or self.model.is_turn_cancelled(turn_id)
            ):
                return
            # A reply that called tools enters history paired with its tool results
            # when the tool round settles, so cancel never leaves an unanswered call (G12).
            if self.tools_wired and payload.model.tool_calls:
                return
            await self._emit_finished_reply(turn_id, round_index, expected_reply=payload)
        except Exception as exc:
            self.logger.error(f"Reply watcher failed for {turn_id}: {exc}")
            self.model.fail_turn(turn_id, str(exc))

    def _assistant_message_input_setup(self):
        async def unpack(payload: MessagePayload):
            turn_id = self.model.match_turn(payload)
            if turn_id is None:
                self.logger.warning(
                    "Received assistant message with no pending turn; ignoring"
                )
                return

            state = self.model.get_turn_state(turn_id)
            if state is None or state.cancelled:
                payload.model.cancel()
                return

            round_index = state.rounds - 1
            self.ports.output["assistant_message_output"].track_task(
                self.spawn(self._watch_reply(turn_id, round_index, payload))
            )

            await self._invoke_hook(
                self.model.on_assistant_message,
                payload,
                turn_id,
            )

        self.ports.add_input(
            name="assistant_message_input",
            unpack_payload_callback=unpack,
            payload_type=MessagePayload,
        )

    @property
    def tools_wired(self) -> bool:
        """Whether anything feeds ``tool_use_input``; without it a reply's calls end the turn."""
        return bool(self.ports.input["tool_use_input"].output_ports)

    def _approved_tool_use_output_setup(self):
        async def pack(payload: ToolUsePayload) -> ToolUsePayload:
            return payload

        self.ports.add_output(name="approved_tool_use_output", pack_payload_callback=pack)

    def _tool_result_input_setup(self):
        async def unpack(payload: ToolUsePayload):
            await self._handle_executed_tool_use(payload)

        self.ports.add_input(
            name="tool_result_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
        )

    def _tool_use_input_setup(self):
        async def unpack(payload: ToolUsePayload):
            turn_id = self.model.resolve_turn_id_for_tools(payload)
            if turn_id is None:
                self.logger.warning(
                    "Received tool use payload with no resolvable turn; ignoring"
                )
                return
            payload.model.metadata["turn_id"] = turn_id
            state = self.model.get_turn_state(turn_id)
            if state is not None:
                payload.model.metadata["round_index"] = max(0, state.rounds - 1)

            try:
                verdict = self.model.tool_rounds_over_budget(turn_id)
                max_rounds = self.model.effective_max_tool_rounds()
                if verdict == "fail":
                    self.model.fail_turn(
                        turn_id,
                        f"tool_round_budget_exhausted: the model kept calling tools past "
                        f"{max_rounds} rounds",
                    )
                    return
                if verdict == "deny":
                    payload.model.metadata["execution_owner"] = (
                        self.model.current_execution_owner()
                    )
                    payload.model.deny(
                        reason=(
                            f"Tool round budget reached ({max_rounds} rounds). "
                            "Answer with what you have."
                        ),
                        decided_by="gateway",
                    )
                    payload.finish()
                    await self._invoke_hook(self.model.on_tool_use, build_tool_use_review(payload))
                    await self._emit_tool_result_if_active(payload)
                    return

                await self._handle_tool_use_payload(payload)
            except Exception as exc:
                self.logger.error(f"Tool round failed for {turn_id}: {exc}")
                self.model.fail_turn(turn_id, str(exc))

        self.ports.add_input(
            name="tool_use_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
        )

    async def _handle_tool_use_payload(self, payload: ToolUsePayload) -> None:
        """Process an arriving tool-use payload through the optional permission gate."""
        review = build_tool_use_review(payload)
        response = await self._invoke_hook(self.model.on_tool_use, review)

        if payload.model.completed:
            # Finished on arrival (every call failed to bind or parse, say).
            if self.model.turn_awaits_results(payload.model.metadata.get("turn_id")):
                if not payload.sealed:
                    payload.model.metadata["execution_owner"] = self.model.current_execution_owner()
                    payload.finish()
                await self._emit_tool_result_if_active(payload)
            return

        await self._apply_policy_response(payload, review, response)

    async def _apply_policy_response(
        self,
        payload: ToolUsePayload,
        review: dict[str, Any],
        response: Any,
    ) -> ToolUsePayload | None:
        """Apply optional policy decisions and dispatch approved calls over ports."""
        indices = pending_permission_indices(payload)
        decisions = normalize_policy_response(response, indices) if indices else None
        if decisions:
            apply_policy_decisions(payload, indices, decisions)

        refresh_tool_use_review(review, payload)
        await self._dispatch_or_settle_tool_use(payload, review)
        return payload

    @staticmethod
    def _has_executable_approved(payload: ToolUsePayload) -> bool:
        return any(
            record.get("status") == "approved"
            for record in payload.model.tool_calls
        )

    async def _dispatch_or_settle_tool_use(
        self,
        payload: ToolUsePayload,
        review: dict[str, Any] | None = None,
    ) -> None:
        """Route approved records to ``approved_tool_use_output`` or settle directly if terminal."""
        if review is None:
            review = build_tool_use_review(payload)
        if not payload.sealed:
            payload.model.metadata["execution_owner"] = self.model.current_execution_owner()

        await self._sync_pending_state(
            payload,
            review,
            payload.model.pending_permission_indices(),
        )

        if self._has_executable_approved(payload):
            out_port = self.ports.output["approved_tool_use_output"]
            if not out_port.input_ports:
                for index, record in enumerate(payload.model.tool_calls):
                    if record.get("status") in {"approved", "awaiting_permission", "running"}:
                        payload.model.attach_error(
                            index,
                            {
                                "type": "ToolExecutorNotWiredError",
                                "message": (
                                    "ChatGatewayElement.approved_tool_use_output is not connected "
                                    "to ToolUseElement.approved_tool_use_input"
                                ),
                                "retryable": False,
                                "details": {},
                            },
                        )
                await self._handle_executed_tool_use(payload, review=review)
                return
            await out_port.stage_emit(payload=payload)
            return

        if payload.model.completed:
            if not payload.sealed:
                payload.finish()
            await self._emit_tool_result_if_active(payload)

    async def _handle_executed_tool_use(
        self,
        payload: ToolUsePayload,
        *,
        review: dict[str, Any] | None = None,
    ) -> None:
        """Handle a ToolUsePayload returning from ``ToolUseElement.tool_result_output``."""
        existing = self._find_pending_state_for_payload(payload)
        resolved_review = (
            existing.review
            if existing is not None
            else (review if review is not None else build_tool_use_review(payload))
        )
        refresh_tool_use_review(resolved_review, payload)
        await self._sync_pending_state(
            payload,
            resolved_review,
            payload.model.pending_permission_indices(),
        )
        if payload.model.completed:
            if not payload.sealed:
                payload.finish()
            await self._emit_tool_result_if_active(payload)

    async def _emit_tool_result_if_active(self, payload: ToolUsePayload) -> None:
        """Notify the application and commit completed active results as one whole round (G12).

        When a turn was cancelled during a tool round, the reply and its settled
        tool payload (completed calls kept, open calls marked cancelled) still
        enter history as a valid pair, without emitting a turn notice or starting
        another model round.
        """
        owner = payload.model.metadata.get("execution_owner")
        active = self.model.is_execution_owner_active(owner)
        notice = build_tool_result_notice(payload)
        if not active:
            notice["orphaned"] = True
        await self._invoke_hook(self.model.on_tool_result, notice)
        turn_id = payload.model.metadata.get("turn_id")
        if active:
            step_round: int | None = None
            step_reply = None
            if turn_id:
                state = self.model.get_turn_state(turn_id)
                if state is not None and state.rounds:
                    step_round = state.rounds - 1
                    step_reply = state.assistant_messages[step_round]
                    await self._emit_finished_reply(turn_id, step_round)
            await self.ports.output["tool_result_output"].stage_emit(payload=payload)

            run = self.flow.run if self.flow is not None else None
            should_continue = True
            if (
                run is not None
                and not run.is_done
                and not run.is_cancelling
                and not (turn_id and self.model.is_turn_cancelled(turn_id))
                and step_round is not None
                and step_reply is not None
            ):
                try:
                    should_continue = await run.record_step(
                        step_round,
                        usage=step_reply.model.usage,
                        payloads=[step_reply, payload],
                    )
                except Exception as exc:
                    if turn_id:
                        self.model.fail_turn(turn_id, str(exc))
                    run.fail(exc)
                    return

            if turn_id:
                self.model.record_tool_results(turn_id, payload)
                if not should_continue:
                    self.model.complete_turn(turn_id)
                    return
                if (
                    self.model.is_turn_cancelled(turn_id)
                    or (run is not None and (run.is_cancelling or run.is_done))
                ):
                    return
                await self._emit_turn_notice(turn_id)
            return

        if turn_id:
            state = self.model.get_turn_state(turn_id)
            if (
                state is not None
                and state.cancelled
                and not state.error
                and state.rounds > len(state.tool_results)
            ):
                round_index = state.rounds - 1
                reply = state.assistant_messages[round_index]
                if reply.finished and reply.model.tool_calls:
                    await self._emit_finished_reply(
                        turn_id, round_index, allow_cancelled=True
                    )
                    self.model.record_tool_results(turn_id, payload)
                    await self.ports.output["tool_result_output"].stage_emit(payload=payload)

    async def _sync_pending_state(
        self,
        payload: ToolUsePayload,
        review: dict[str, Any],
        pending_indices: list[int],
    ) -> None:
        """Persist or clear pending tool reviews based on remaining permission state."""
        existing = self._find_pending_state_for_payload(payload)
        if self.model.tools_need_permission(payload):
            if existing is None:
                state = self.model.register_pending_tool_use(
                    payload,
                    review,
                    pending_indices=payload.model.pending_permission_indices(),
                )
            else:
                state = existing
                state.review = review
                state.pending_indices = payload.model.pending_permission_indices()
            await self._persist_pending_request(state)
            return

        if existing is not None:
            self.model.pop_pending_tool_use(existing.review)
            await self._delete_pending_request(existing)

    def _find_pending_state_for_payload(
        self,
        payload: ToolUsePayload,
    ) -> PendingToolUseState | None:
        for state in self.model._pending_tool_uses:
            if state.payload is payload:
                return state
        return None

    async def _persist_pending_request(self, state: PendingToolUseState) -> None:
        if self.pending_store is None:
            return
        now = time.time()
        if state.pending_snapshot is None:
            state.pending_snapshot = PendingToolUseSnapshot(
                payload_data=_serialize_tool_use(state.payload),
                created_at=now,
                updated_at=now,
            )
        else:
            state.pending_snapshot.payload_data = _serialize_tool_use(state.payload)
            state.pending_snapshot.updated_at = now
        state.pending_snapshot = await self.pending_store.save_pending_tool_use(
            state.pending_snapshot
        )

    async def _delete_pending_request(self, state: PendingToolUseState) -> None:
        if self.pending_store is None or state.pending_snapshot is None:
            return
        await self.pending_store.clear_pending_tool_use(state.pending_snapshot)
        state.pending_snapshot = None

    async def _clear_pending_tool_uses(self, *, reason: str) -> None:
        """Drop pending permission reviews and cancel their unresolved tool records."""
        for state in self.model.pop_all_pending_tool_uses():
            if not state.payload.sealed:
                state.payload.model.cancel_non_terminal_calls(
                    state.pending_indices,
                    reason=reason,
                )
            await self._delete_pending_request(state)

    def _connected_tool_executors(self) -> list[Any]:
        """Find connected ToolUseElement instances via local port wiring (no global registry)."""
        seen: set[int] = set()
        executors: list[Any] = []
        for elem in (
            *self.ports.output["approved_tool_use_output"].connected_elements,
            *self.ports.input["tool_use_input"].connected_elements,
        ):
            if elem is None or id(elem) in seen:
                continue
            if hasattr(elem, "cancel_execution_for_owner"):
                seen.add(id(elem))
                executors.append(elem)
        return executors

    def _connected_history(self) -> Any | None:
        """Find the HistoryHandlerElement wired to this gateway or its Flow."""
        if self.flow is not None and self.flow.history is not None:
            return self.flow.history
        for elem in self.ports.output["message_output"].connected_elements:
            if elem is not None and hasattr(getattr(elem, "model", None), "tighten_window"):
                return elem
        return None

    async def retry_round0_after_context_too_long(self, turn_id: str) -> bool:
        """Tighten history once and re-issue round 0 after a pre-output ContextTooLongError (2i)."""
        history = self._connected_history()
        if history is None or not self.model.can_reset_round0_for_retry(turn_id):
            return False
        notice_targets = self.ports.output["turn_notice_output"].input_ports
        if not notice_targets and not history.ports.output["context_output"].input_ports:
            return False
        if not history.model.tighten_window():
            return False
        dropped = self.model.reset_round0_for_retry(turn_id)
        if dropped is None:
            return False
        if self.active_run is not None:
            self.active_run.drop_reply(dropped)
        history.model.drop_trailing_turn_notices()
        notice_drives_emit = history.ports.input["payload_emit_input"] in notice_targets
        if not notice_drives_emit:
            await history._emit_outputs()
        await self._emit_turn_notice(turn_id)
        return True

    async def _cancel_running_tools(self, execution_owner: str) -> None:
        """Propagate cancellation to connected ToolUseElement invocations for an owner."""
        for executor in self._connected_tool_executors():
            await executor.cancel_execution_for_owner(execution_owner)

    async def _abort_branch_tool_work(
        self,
        execution_owner: str | None,
        *,
        reason: str,
    ) -> None:
        """Clear pending reviews and cancel running tools for a superseded branch."""
        await self._clear_pending_tool_uses(reason=reason)
        if execution_owner:
            await self._cancel_running_tools(execution_owner)

    async def _drain_pending_aborts(self) -> None:
        """Wait for any in-flight cancel aborts so settled cancelled results reach history first."""
        if not self._pending_abort_tasks:
            return
        pending = list(self._pending_abort_tasks)
        await asyncio.gather(*pending, return_exceptions=True)
        await self.ports.output["tool_result_output"].drain()

    async def _prepare_new_user_message(self) -> str:
        """Clear prior pending reviews / abort running standalone tool work before a new message."""
        await self._drain_pending_aborts()
        previous_owner, new_owner = self.model.begin_new_execution_branch()
        if previous_owner:
            await self._abort_branch_tool_work(
                previous_owner,
                reason="Superseded by new user message",
            )
        return new_owner

    def _tool_events_output_setup(self):
        async def pack(payload: dict) -> StructuredPayload:
            return StructuredPayload(data=payload)

        self.ports.add_output(name="tool_events_output", pack_payload_callback=pack)

    def _tool_result_output_setup(self):
        async def pack(payload: ToolUsePayload) -> ToolUsePayload:
            return payload

        self.ports.add_output(name="tool_result_output", pack_payload_callback=pack)

    async def emit_tool_event(self, turn_id: str, tool_calls: list[dict]) -> None:
        """Emit streamed tool-call completion for downstream tool routing."""
        if self.model.is_turn_cancelled(turn_id):
            return
        event = {"tool_calls": tool_calls}
        await self._invoke_hook(self.model.on_tool_event, event)
        await self.ports.output["tool_events_output"].stage_emit(payload=event)

    async def resolve_tool_use(
        self,
        review: dict[str, Any],
        decisions: list[dict[str, Any]] | dict[str, Any],
    ) -> ToolUsePayload | None:
        """Apply delayed application decisions to a pending tool review."""
        state = self.model.get_pending_tool_use(review)
        if state is None:
            self.logger.warning("Unknown or already-resolved tool review")
            return None

        normalized = normalize_policy_response(decisions, state.pending_indices)
        if normalized is None:
            return None

        apply_policy_decisions(state.payload, state.pending_indices, normalized)
        refresh_tool_use_review(state.review, state.payload)
        await self._dispatch_or_settle_tool_use(state.payload, state.review)
        return state.payload

    async def hydrate_pending_tool_uses(self) -> list[dict[str, Any]]:
        """Restore pending tool reviews from the optional pending store."""
        if self.pending_store is None:
            return []

        restored: list[dict[str, Any]] = []
        snapshots = await self.pending_store.load_pending_tool_uses()
        for snapshot in snapshots:
            payload = _deserialize_tool_use(snapshot.payload_data)
            payload.model.recover_stale_running()

            indices = payload.model.pending_permission_indices()
            if not indices:
                await self.pending_store.clear_pending_tool_use(snapshot)
                continue

            review = build_tool_use_review(payload)
            state = PendingToolUseState(
                payload=payload,
                review=review,
                pending_indices=indices,
                pending_snapshot=snapshot,
            )
            self.model._pending_tool_uses.append(state)
            restored.append(review)
            await self._invoke_hook(
                self.model.on_pending_tool_use_restored,
                review,
            )

        return restored

    def resolve_tool_use_sync(
        self,
        review: dict[str, Any],
        decisions: list[dict[str, Any]] | dict[str, Any],
    ) -> None:
        """Schedule :meth:`resolve_tool_use` on the runtime loop."""
        schedule_task(self.resolve_tool_use(review, decisions))

    async def submit_message_async(
        self,
        content: str,
        role: str = "user",
        facts: dict[str, Any] | None = None,
        **kwargs,
    ) -> TurnHandle:
        """Submit a user message and await its emission onto ``message_output``."""
        await self._prepare_new_user_message()
        turn_id = self.model.create_turn_id()
        user_message = MessagePayload(
            content=content,
            role=role,
            **kwargs,
        )
        user_message.finish()
        self.model.register_turn(turn_id, user_message, facts)
        try:
            await self._invoke_hook(
                self.model.on_user_message_submitted,
                user_message,
                turn_id,
            )
            await self.ports.output["message_output"].stage_emit(payload=user_message)
            await self._emit_turn_notice(turn_id)
        except Exception as exc:
            self.model.fail_turn(turn_id, str(exc))
            raise
        return TurnHandle(turn_id=turn_id, user_message=user_message, gateway=self)

    def submit_message(
        self, content: str, role: str = "user", facts: dict[str, Any] | None = None, **kwargs
    ) -> TurnHandle:
        """Inject a user message into the flow and return a turn handle."""
        turn_id = self.model.create_turn_id()
        user_message = MessagePayload(
            content=content,
            role=role,
            **kwargs,
        )
        user_message.finish()
        self.model.register_turn(turn_id, user_message, facts)

        async def _emit():
            try:
                await self._prepare_new_user_message()
                await self._invoke_hook(
                    self.model.on_user_message_submitted,
                    user_message,
                    turn_id,
                )
                await self.ports.output["message_output"].stage_emit(payload=user_message)
                await self._emit_turn_notice(turn_id)
            except Exception as exc:
                self.logger.error(f"Turn submission failed for {turn_id}: {exc}")
                self.model.fail_turn(turn_id, str(exc))

        self.spawn(_emit())
        return TurnHandle(turn_id=turn_id, user_message=user_message, gateway=self)

    def cancel(self, turn_id: str) -> None:
        """Cancel an in-flight turn and abort any running tool work."""
        self.model.cancel_turn(turn_id)
        owner = self.model.current_execution_owner()
        self.model.supersede_owner(owner)

        async def _abort():
            await self._abort_branch_tool_work(owner, reason="Turn cancelled by user")

        task = self.spawn(_abort())
        self._pending_abort_tasks.add(task)
        task.add_done_callback(self._pending_abort_tasks.discard)
