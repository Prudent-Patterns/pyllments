from __future__ import annotations

import asyncio
from typing import List, TYPE_CHECKING, Union

import param

from pyllments.base.component_base import Component
from pyllments.base.element_base import Element
from pyllments.payloads import MessagePayload, ToolUsePayload

from .checkpoint import CheckpointPlan, StaleCheckpoint
from .history_handler_model import HistoryHandlerModel

if TYPE_CHECKING:
    import panel as pn

PayloadInput = Union[
    MessagePayload,
    ToolUsePayload,
    List[MessagePayload],
    List[ToolUsePayload],
]


class UnfinishedPayloadError(ValueError):
    """A live payload reached a ledger that accepts finished payloads only."""


class HistoryHandlerElement(Element):
    """
    Canonical timeline manager: raw ledger, tiered projection, checkpoints.

    A user message starts a turn. With ``trim_to_fraction`` set, the window's
    first entry stays put and the window only grows at its end, across turns, so
    every request repeats the one before it and a provider's prompt cache keeps
    matching. Earlier turns change only when the window moves (a checkpoint):
    then window-lifetime messages such as the gateway's notices leave, and each
    earlier entry still shown is fixed as the model will see it until the next
    move (its projection tier, without reasoning). Records carry that state.

    A checkpoint moves it with a note in front: :meth:`checkpoint` sends the
    window on ``checkpoint_output`` to whatever writes notes (a
    SummarizerElement), and the note that comes back on ``note_input`` goes in
    front of the window as the cut is made, both at once.

    Ports
    -----
    payload_input : ingest without emission
    payload_emit_input : ingest and emit context
    payload_pre_emit_input : emit current context, then ingest the triggering payload
    note_input : MessagePayload, the note a checkpoint asked for
    context_output : projected payload list for ContextBuilderElement
    checkpoint_output : list of payloads, the window a checkpoint needs a note on
    """

    show_tool_uses = param.Boolean(
        default=False,
        doc="Include tool use views in the history panel.",
    )

    def __init__(self, **params):
        super().__init__(**params)
        self.context_view = None
        self.model = HistoryHandlerModel(**params)
        self.model._context_limit_getter = self._shape_history_tokens
        self.model._active_model_getter = self._shape_model

        self._payload_input_setup()
        self._payload_emit_input_setup()
        self._payload_pre_emit_input_setup()
        self._note_input_setup()
        self._context_output_setup()
        self._checkpoint_output_setup()
        self._pending_checkpoint: tuple[CheckpointPlan, asyncio.Future] | None = None

    def _shape_history_tokens(self) -> int | None:
        run = self.active_run
        if run is not None and run.shape.history_tokens is not None:
            return int(run.shape.history_tokens)
        return None

    def _shape_model(self) -> str | None:
        run = self.active_run
        if run is not None and run.shape.model:
            return str(run.shape.model)
        return None

    async def _ensure_store_ready(self):
        """Wait for persisted history hydration before context-sensitive operations."""
        await self.model.await_store_ready()

    @staticmethod
    async def _normalize_payloads(payload: PayloadInput) -> List[Any]:
        """
        The ledger takes finished payloads only.

        A live payload (a reply still streaming, a tool call not yet run) belongs
        to an uptake element such as the gateway, which emits the finished form.
        Accepting it here would persist an empty record and wait on an event that
        may never come.
        """
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not getattr(item, "finished", True):
                raise UnfinishedPayloadError(
                    f"HistoryHandler received an unfinished {type(item).__name__}. "
                    "Wire the ledger from the element that finishes it (for a reply, "
                    "ChatGatewayElement.assistant_message_output), not from the emitter."
                )
        return items

    @staticmethod
    def _supported_only(items: List[Any]) -> List[Any]:
        return [
            p
            for p in items
            if isinstance(p, (MessagePayload, ToolUsePayload))
        ]

    async def _emit_outputs(self):
        context = self.model.get_context_payloads()
        await self.ports.output["context_output"].stage_emit(context=context)

    async def _ingest_payloads(self, payload: PayloadInput) -> List[Any]:
        """Normalize and load supported payloads into the ledger."""
        items = await self._normalize_payloads(payload)
        supported = self._supported_only(items)
        if supported:
            self.model.load_entries(supported)
        return supported

    def _payload_input_setup(self):
        async def unpack(payload: PayloadInput):
            await self._ingest_payloads(payload)

        self.ports.add_input(name="payload_input", unpack_payload_callback=unpack)

    def _payload_emit_input_setup(self):
        async def unpack(payload: PayloadInput):
            supported = await self._ingest_payloads(payload)
            if supported:
                await self._emit_outputs()

        self.ports.add_input(name="payload_emit_input", unpack_payload_callback=unpack)

    def _payload_pre_emit_input_setup(self):
        async def unpack(payload: PayloadInput):
            await self._ensure_store_ready()
            await self._emit_outputs()
            await self._ingest_payloads(payload)

        self.ports.add_input(
            name="payload_pre_emit_input",
            unpack_payload_callback=unpack,
        )

    async def checkpoint(
        self, fraction: float = 0.4, *, when_over: float = 1.0, force: bool = False
    ) -> bool:
        """Cut the window to ``fraction`` of its limit with a note on all before it.

        Plans the cut (:meth:`HistoryHandlerModel.plan_checkpoint`; nothing to
        do while the window is within ``when_over`` of its limit, unless
        ``force``), sends the window as the model reads it on
        ``checkpoint_output``, and waits for the note on ``note_input``, which
        goes in as the cut is made. Returns whether a note went in.

        Raises :class:`StaleCheckpoint` when the history changed before the
        note came back (nothing changes), and whatever writing the note raised.
        Run it on the flow, between turns (``flow.start(driver=...)``), so the
        note's request is metered and a new turn cancels it.
        """
        if self._pending_checkpoint is not None:
            raise RuntimeError("A checkpoint is already waiting for its note")
        await self._ensure_store_ready()
        plan = self.model.plan_checkpoint(fraction, when_over=when_over, force=force)
        if plan is None:
            return False
        if not self.ports.output["checkpoint_output"].input_ports:
            raise RuntimeError("checkpoint_output is not wired to anything that writes notes")
        future = asyncio.get_running_loop().create_future()
        self._pending_checkpoint = (plan, future)
        try:
            await self.ports.output["checkpoint_output"].stage_emit(
                context=self.model.get_context_payloads()
            )
            await future
        finally:
            self._pending_checkpoint = None
            if future.done() and not future.cancelled():
                future.exception()  # raised on its own path already
        return True

    def _note_input_setup(self):
        async def unpack(payload: MessagePayload):
            pending = self._pending_checkpoint
            if pending is None:
                raise StaleCheckpoint("A note arrived with no checkpoint waiting for it")
            plan, future = pending
            try:
                text = await payload.model.aget_message()
                if not (text or "").strip():
                    raise ValueError("The checkpoint note is empty")
                self.model.apply_checkpoint(text, plan)
            except Exception as exc:
                if not future.done():
                    future.set_exception(exc)
                raise
            if not future.done():
                future.set_result(None)

        self.ports.add_input(
            name="note_input",
            unpack_payload_callback=unpack,
            payload_type=MessagePayload,
        )

    def _context_output_setup(self):
        async def pack(context: list) -> list:
            return context

        self.ports.add_output(
            name="context_output",
            pack_payload_callback=pack,
        )

    def _checkpoint_output_setup(self):
        async def pack(
            context: List[Union[MessagePayload, ToolUsePayload]],
        ) -> List[Union[MessagePayload, ToolUsePayload]]:
            return context

        self.ports.add_output(
            name="checkpoint_output",
            pack_payload_callback=pack,
        )

    @Component.view
    def create_context_view(
        self,
        title: str = "Current History",
        column_css: list = [],
        container_css: list = [],
        title_css: list = [],
        title_visible: bool = True,
    ) -> pn.Column:
        """Display raw payloads in the current projected context window."""
        import panel as pn

        views = []
        for entry in self.model.get_context_entries_for_view():
            payload = entry.payload
            if isinstance(payload, MessagePayload):
                views.append(payload.create_collapsible_view())
            elif self.show_tool_uses and isinstance(payload, ToolUsePayload):
                views.append(payload.create_collapsible_view())

        context_container = pn.Column(
            *views,
            scroll=True,
            sizing_mode="stretch_both",
            stylesheets=container_css,
        )
        self.context_view = pn.Column(
            pn.pane.Markdown(
                f"### {title}",
                visible=title_visible,
                stylesheets=title_css,
                sizing_mode="stretch_width",
            ),
            context_container,
            stylesheets=column_css,
            scroll=False,
        )

        async def _update_context_view(event):
            entries = self.model.get_context_entries_for_view()
            context_container.objects = []
            for entry in entries:
                payload = entry.payload
                if isinstance(payload, MessagePayload):
                    context_container.append(payload.create_collapsible_view())
                elif self.show_tool_uses and isinstance(payload, ToolUsePayload):
                    context_container.append(payload.create_collapsible_view())
            context_container.param.trigger("objects")

        self.watch(self.model, "history", _update_context_view)
        return self.context_view
