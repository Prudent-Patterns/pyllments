from __future__ import annotations

from typing import Any, List, TYPE_CHECKING, Union

import param

from pyllments.base.component_base import Component
from pyllments.base.element_base import Element
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload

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
    Canonical timeline manager: raw ledger, tiered projection, summarization candidates.

    A user message starts a turn. With ``trim_to_fraction`` set, the window's
    first entry stays put and the window only grows at its end, across turns, so
    every request repeats the one before it and a provider's prompt cache keeps
    matching. Earlier turns change only when the window moves (a checkpoint):
    then window-lifetime messages such as the gateway's notices leave, and each
    earlier entry still shown is fixed as the model will see it until the next
    move (its projection tier, without reasoning). Records carry that state.

    Ports
    -----
    payload_input : ingest without emission
    payload_emit_input : ingest and emit context + summary candidates
    payload_pre_emit_input : emit current context, then ingest the triggering payload
    summary_input : summarizer artifacts (e.g. StructuredPayload)
    context_output : projected payload list for ContextBuilderElement
    summary_candidate_output : StructuredPayload summary_request for SummarizerElement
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
        self._summary_input_setup()
        self._context_output_setup()
        self._summary_candidate_output_setup()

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

        request = self.model.get_summary_request()
        if request is not None:
            await self.ports.output["summary_candidate_output"].stage_emit(
                context=request
            )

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

    def _summary_input_setup(self):
        async def unpack(payload: Any):
            if hasattr(payload, "model") and hasattr(payload.model, "await_ready"):
                await payload.model.await_ready()
            self.model.accept_summary_artifact(payload)

        self.ports.add_input(name="summary_input", unpack_payload_callback=unpack)

    def _context_output_setup(self):
        async def pack(context: list) -> list:
            return context

        self.ports.add_output(
            name="context_output",
            pack_payload_callback=pack,
        )

    def _summary_candidate_output_setup(self):
        async def pack(request: StructuredPayload) -> StructuredPayload:
            return request

        self.ports.add_output(
            name="summary_candidate_output",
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
