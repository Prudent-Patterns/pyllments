from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, AsyncIterator

from pyllments.payloads.message.stream_events import MessageStreamEvent

if TYPE_CHECKING:
    from pyllments.payloads import MessagePayload
    from pyllments.elements.chat_gateway.chat_gateway_element import ChatGatewayElement


class TurnHandle:
    """
    Application-facing handle for a single chat turn.

    One ``stream()`` covers the whole turn, round by round: the reply's events,
    then ``tool_results`` when that reply called tools and the gateway ran
    them, then the next reply, until a reply calls no tools and ``done`` ends
    the turn.

    Parameters
    ----------
    turn_id : str
        Unique turn identifier.
    user_message : MessagePayload
        The user message emitted into the flow.
    gateway : ChatGatewayElement
        Gateway element used to bind responses, cancellation, and tool events.
    """

    def __init__(self, turn_id: str, user_message: MessagePayload, gateway: ChatGatewayElement):
        self.turn_id = turn_id
        self.user_message = user_message
        self._gateway = gateway
        self._gateway_model = gateway.model

    def _turn_usage(self):
        state = self._gateway_model.get_turn_state(self.turn_id)
        return state.turn_usage() if state is not None else None

    def _last_round_usage(self):
        state = self._gateway_model.get_turn_state(self.turn_id)
        if state is not None and state.assistant_messages:
            return state.assistant_messages[-1].model.usage
        return None

    def _terminal_event(self, *, round_index: int | None = None) -> MessageStreamEvent:
        state = self._gateway_model.get_turn_state(self.turn_id)
        turn_usage = state.turn_usage() if state is not None else None
        last_usage = self._last_round_usage()
        if state is not None and state.error:
            return MessageStreamEvent(
                type='error',
                error=state.error,
                usage=last_usage,
                turn_usage=turn_usage,
                round_index=round_index,
            )
        if state is not None and state.done and not state.cancelled:
            resolved_round = round_index
            if state.assistant_messages and (
                resolved_round is None or resolved_round >= len(state.assistant_messages)
            ):
                resolved_round = len(state.assistant_messages) - 1
            return MessageStreamEvent(
                type='done',
                usage=last_usage,
                turn_usage=turn_usage,
                round_index=resolved_round,
            )
        return MessageStreamEvent(
            type='cancelled',
            usage=last_usage,
            turn_usage=turn_usage,
            round_index=round_index,
        )

    async def _round_events(self, assistant: MessagePayload) -> AsyncIterator[MessageStreamEvent]:
        """A reply's events, with its tool calls as one ``tool_calls_complete``."""
        model = assistant.model
        if model.mode == 'atomic':
            await model.aget_message()
            if model.content:
                yield MessageStreamEvent(type='token', content_delta=model.content)
            if model.tool_calls:
                yield MessageStreamEvent(
                    type='tool_calls_complete',
                    tool_calls=[dict(tc) for tc in model.tool_calls],
                    usage=model.usage,
                )
            return
        async with contextlib.aclosing(model.aiter_events()) as events:
            async for event in events:
                if event.type == 'done':
                    return
                yield event

    async def stream(self) -> AsyncIterator[MessageStreamEvent]:
        """
        Yield the turn's events across every round.

        ``done`` arrives once, when the turn ends. A cancelled turn yields
        ``cancelled``; a failed one yields ``error``. Every ``tool_calls_complete``
        carries that round's ``usage``; every terminal event carries both the final
        round's ``usage`` and the whole turn's ``turn_usage``.
        """
        from pyllments.elements.llm_chat.http_chat_model import ContextTooLongError

        model = self._gateway_model
        round_index = 0
        retried_context_cut = False
        while True:
            if model.is_turn_cancelled(self.turn_id):
                yield self._terminal_event(round_index=round_index)
                return
            assistant = await model.wait_for_round(self.turn_id, round_index)
            if assistant is None:
                yield self._terminal_event(round_index=round_index)
                return

            called_tools: list[dict] | None = None
            yielded_output = False
            retry_round0 = False
            try:
                async with contextlib.aclosing(self._round_events(assistant)) as round_stream:
                    async for event in round_stream:
                        if model.is_turn_cancelled(self.turn_id):
                            assistant.model.cancel()
                            yield self._terminal_event(round_index=round_index)
                            return
                        if event.type == 'token' and event.content_delta:
                            yielded_output = True
                        if event.type == 'tool_calls_complete' and event.tool_calls:
                            yielded_output = True
                            called_tools = event.tool_calls
                            await self._gateway.emit_tool_event(self.turn_id, event.tool_calls)
                            yield MessageStreamEvent(
                                type='tool_calls_complete',
                                tool_calls=event.tool_calls,
                                usage=event.usage or assistant.model.usage,
                                round_index=round_index,
                            )
                            continue
                        if event.type == 'error':
                            if (
                                round_index == 0
                                and not yielded_output
                                and not retried_context_cut
                                and isinstance(event.raw, ContextTooLongError)
                            ):
                                retried_context_cut = True
                                if await self._gateway.retry_round0_after_context_too_long(self.turn_id):
                                    retry_round0 = True
                                    break
                            # The provider failed mid-reply: the turn ends here, as data.
                            model.fail_turn(self.turn_id, str(event.error or 'provider_error'))
                            yield MessageStreamEvent(
                                type='error',
                                error=event.error,
                                raw=event.raw,
                                usage=event.usage or assistant.model.usage,
                                turn_usage=self._turn_usage(),
                                round_index=round_index,
                            )
                            return
                        if event.type == 'cancelled':
                            yield MessageStreamEvent(
                                type='cancelled',
                                usage=event.usage or assistant.model.usage,
                                turn_usage=self._turn_usage(),
                                round_index=round_index,
                            )
                            return
                        yield event
            except ContextTooLongError as exc:
                if (
                    round_index == 0
                    and not yielded_output
                    and not retried_context_cut
                ):
                    retried_context_cut = True
                    if await self._gateway.retry_round0_after_context_too_long(self.turn_id):
                        retry_round0 = True
                if not retry_round0:
                    if not model.is_turn_cancelled(self.turn_id):
                        model.fail_turn(self.turn_id, str(exc))
                    yield MessageStreamEvent(
                        type='error',
                        error=str(exc),
                        raw=exc,
                        usage=assistant.model.usage,
                        turn_usage=self._turn_usage(),
                        round_index=round_index,
                    )
                    return
            except Exception as exc:
                if not model.is_turn_cancelled(self.turn_id):
                    model.fail_turn(self.turn_id, str(exc))
                yield MessageStreamEvent(
                    type='error',
                    error=str(exc),
                    raw=exc,
                    usage=assistant.model.usage,
                    turn_usage=self._turn_usage(),
                    round_index=round_index,
                )
                return

            if retry_round0:
                continue

            if assistant.model.tool_calls and called_tools is None:
                # A reply read before (e.g. final_message after stream) reports its
                # calls only on done; the round still continues.
                called_tools = [dict(tc) for tc in assistant.model.tool_calls]

            if not called_tools or not self._gateway.tools_wired:
                model.complete_turn(self.turn_id)
                yield MessageStreamEvent(
                    type='done',
                    tool_calls=called_tools,
                    usage=assistant.model.usage,
                    turn_usage=self._turn_usage(),
                    round_index=round_index,
                )
                return

            results = await model.wait_for_tool_results(self.turn_id, round_index)
            if results is None:
                yield self._terminal_event(round_index=round_index)
                return
            yield MessageStreamEvent(
                type='tool_results',
                tool_results=[dict(record) for record in results.model.tool_calls],
                raw=results,
                round_index=round_index,
            )
            round_index += 1

    async def final_message(self) -> MessagePayload:
        """
        Return the last assistant message after the turn completes.

        Consumes whatever of the stream has not been read yet.
        """
        async for event in self.stream():
            if event.type in ('cancelled', 'error'):
                raise RuntimeError(f"Turn {self.turn_id} ended: {event.error or 'cancelled'}")
        state = self._gateway_model.get_turn_state(self.turn_id)
        assert state is not None and state.assistant_message is not None
        return state.assistant_message

    def cancel(self) -> None:
        """Cancel this turn, stop provider streaming, and abort running tool work."""
        self._gateway.cancel(self.turn_id)
