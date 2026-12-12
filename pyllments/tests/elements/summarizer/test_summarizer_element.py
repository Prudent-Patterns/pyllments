"""SummarizerElement: messages in, one summary out, on the opening of a request it was given."""

import pytest

from pyllments.elements.llm_chat import LLMChatElement
from pyllments.elements.pipe import PipeElement
from pyllments.elements.summarizer import NOTE_INSTRUCTION, SummarizerElement
from pyllments.payloads import MessagePayload


def _wired(summarizer):
    messages, prefix, out = PipeElement(), PipeElement(), PipeElement()
    messages.ports.pipe_output > summarizer.ports.messages_emit_input
    prefix.ports.pipe_output > summarizer.ports.prefix_input
    summarizer.ports.summary_output > out.ports.pipe_input
    return messages, prefix, out


def _conversation():
    return [
        MessagePayload(role="user", content="Is prednisone on my list?"),
        MessagePayload(role="assistant", content="Yes, 5 mg daily."),
    ]


async def test_it_summarizes_the_messages_it_is_sent_with_the_instruction_last():
    summarizer = SummarizerElement(backend="mock", output_mode="atomic", script=["Prednisone 5 mg."])
    messages, _prefix, out = _wired(summarizer)

    await messages.async_send_payload(_conversation())

    [request] = summarizer.llm.model.requests
    assert [m["content"] for m in request] == [
        "Is prednisone on my list?", "Yes, 5 mg daily.", NOTE_INSTRUCTION,
    ]
    assert request[-1]["role"] == "user"
    [summary] = out.received_payloads
    assert summary.model.content == "Prednisone 5 mg."


async def test_it_repeats_only_the_fixed_opening_of_the_request_it_was_given():
    summarizer = SummarizerElement(
        backend="mock", output_mode="atomic", script=["Note."], instruction="Sum it up."
    )
    messages, prefix, _out = _wired(summarizer)
    await prefix.async_send_payload([
        MessagePayload(role="system", content="You help.", band="static"),
        MessagePayload(role="system", content="About Alex.", band="frozen"),
        MessagePayload(role="user", content="Hi"),
    ])

    await messages.async_send_payload(_conversation())

    [request] = summarizer.llm.model.requests
    assert [m["content"] for m in request] == [
        "You help.", "About Alex.", "Is prednisone on my list?", "Yes, 5 mg daily.", "Sum it up.",
    ]


def test_it_takes_a_model_or_its_settings_not_both():
    llm = LLMChatElement(backend="mock")
    assert SummarizerElement(llm=llm).llm is llm
    with pytest.raises(TypeError):
        SummarizerElement(llm=llm, backend="mock")
