"""
SummarizerElement: messages in, one summary out, written by a model.

It is two ordinary elements wired inside one: a ContextBuilderElement lays out
the request and an LLMChatElement answers it. The request is

    [the opening of the last request on prefix_input] + messages + instruction

When ``prefix_input`` carries the conversation's requests and ``tools_input``
its tools, the summary request starts exactly as the conversation's last
request did, so the provider reads all of that from its cache and only the
instruction is new. The instruction comes last for the same reason.

A history handler asks for a summary on ``checkpoint_output`` and takes it
back on ``note_input``:

    builder.ports.messages_output > summarizer.ports.prefix_input
    tools.ports.tools_output > summarizer.ports.tools_input
    history.ports.checkpoint_output > summarizer.ports.messages_emit_input
    summarizer.ports.summary_output > history.ports.note_input
"""

from __future__ import annotations

from typing import Any, Iterable, List, Union

import param

from pyllments.base.element_base import Element
from pyllments.elements.context_builder import ContextBuilderElement
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.pipe import PipeElement
from pyllments.payloads import MessagePayload, ToolUsePayload

NOTE_INSTRUCTION = (
    "Write the note that will stand for this conversation so far: the older "
    "part of it is about to leave your context, and only the most recent turns "
    "stay word for word after the note. Keep what a reader needs to carry on: "
    "the person's goals, what they asked and decided, facts with their numbers, "
    "names, dates and record links exactly as written, what was looked up and "
    "found, and anything still open. Leave out greetings and repetition. Write "
    "plain prose under 400 words. Do not call any tool: reply with the note only."
)

CACHED_PREFIX_BANDS = ("static", "frozen")


def request_prefix(payloads: Iterable[Any]) -> list[Any]:
    """The leading messages of a request that come before its history: those in
    the ``static`` and ``frozen`` bands (``MessageModel.band``)."""
    prefix = []
    for payload in payloads:
        if getattr(getattr(payload, "model", None), "band", "history") not in CACHED_PREFIX_BANDS:
            break
        prefix.append(payload)
    return prefix


Messages = List[Union[MessagePayload, ToolUsePayload]]


class SummarizerElement(Element):
    """
    Turns a list of messages into one summary, written by a model.

    Built from a ContextBuilderElement and an LLMChatElement (``builder`` and
    ``llm``), which run in the summarizer's Flow: on a run, the LLM reads that
    run's shape (model, effort, max_tokens) and its reply joins the run's
    replies, so the host meters and charges it like any other.

    Ports
    -----
    messages_emit_input : list[MessagePayload | ToolUsePayload]
        The messages to summarize, as a model reads them. Each arrival writes
        one summary.
    prefix_input : list[MessagePayload]
        Optional. A request whose opening the summary repeats: its leading
        ``static`` and ``frozen`` messages are kept until the next arrives.
        Wire the conversation's context builder here.
    tools_input : StructuredPayload
        Optional. The tools of the conversation's model: a provider caches tool
        definitions as part of the prompt, so the summary request carries the
        same ones. The instruction tells the model not to call them.
    summary_output : MessagePayload
        The summary: the model's reply, finished, with its usage. Once per
        arrival on ``messages_emit_input``.
    """

    instruction = param.String(
        default=NOTE_INSTRUCTION,
        doc="What the model is asked, as the request's last (user) message.",
    )
    llm = param.ClassSelector(
        class_=LLMChatElement,
        default=None,
        doc="The model that writes the summary. Without one, the keyword arguments "
        "that are not the summarizer's own build an LLMChatElement.",
    )

    def __init__(self, **params):
        own = set(type(self).param) | {"name"}
        llm_params = {key: params.pop(key) for key in list(params) if key not in own}
        super().__init__(**params)
        if self.llm is None:
            self.llm = LLMChatElement(**llm_params)
        elif llm_params:
            raise TypeError(
                f"SummarizerElement got an llm and LLM settings {sorted(llm_params)}: give one"
            )
        self._sink = PipeElement(
            name=f"{self.name}_reply",
            receive_callback=self._on_reply,
            store_received_payloads=False,
        )
        self.llm.ports.message_output > self._sink.ports.pipe_input
        self.builder = ContextBuilderElement(
            input_map={
                "prefix_input": {
                    "payload_type": list[MessagePayload],
                    "persist": True,
                    "callback": request_prefix,
                },
                "messages_emit_input": {"payload_type": Messages},
                "instruction_constant": {"role": "user", "message": self.instruction},
            },
            trigger_map={
                "messages_emit_input": [
                    "[prefix_input]",
                    "messages_emit_input",
                    "instruction_constant",
                ],
            },
            outgoing_input_ports=[self.llm.ports.messages_emit_input],
        )
        self.adopt(self.builder, self.llm, self._sink)

        # The inner elements' ports are the summarizer's: wiring to them is wiring to it.
        self.ports.input["messages_emit_input"] = self.builder.ports.input["messages_emit_input"]
        self.ports.input["prefix_input"] = self.builder.ports.input["prefix_input"]
        self.ports.input["tools_input"] = self.llm.ports.input["tools_input"]
        self.ports.add_output(name="summary_output", pack_payload_callback=self._pack)

    @staticmethod
    async def _pack(summary: MessagePayload) -> MessagePayload:
        return summary

    async def _on_reply(self, reply: MessagePayload) -> MessagePayload:
        await reply.model.aget_message()
        await self.ports.output["summary_output"].stage_emit(summary=reply)
        return reply
