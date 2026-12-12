"""Images and documents travel as parts; every backend sends them in its own blocks."""

import pytest

from pyllments.elements.history_handler.history_handler_model import HistoryHandlerModel
from pyllments.elements.llm_chat import LLMChatElement
from pyllments.payloads import MessagePayload
from pyllments.payloads.message.anthropic_messages import to_anthropic_messages
from pyllments.payloads.message.chat_completions import to_chat_completions
from pyllments.payloads.message.openai_responses import to_responses_input
from pyllments.payloads.message.parts import document_part, image_part, text_part

PNG = "iVBORw0KGgo="


def _photo_message(**source):
    return MessagePayload(
        role="user",
        parts=[text_part("What does this rash look like?"), image_part("image/png", width=360, height=360, alt="rash", **source)],
    )


def test_a_message_with_parts_reads_as_text_everywhere_else():
    message = _photo_message(data=PNG)
    assert message.model.content == "What does this rash look like?\n[Image: rash]"
    # 13 x 13 patches of 28 pixels, plus the words.
    assert message.model._estimate_own_tokens() >= 169


def test_each_backend_sends_the_image_in_its_own_form():
    message = _photo_message(data=PNG)
    chat = to_chat_completions([message])[0]["content"]
    assert chat[1] == {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}}

    _, anthropic = to_anthropic_messages([message])
    assert anthropic[0]["content"][1] == {
        "type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG},
    }

    responses = to_responses_input([message])[0]["content"]
    assert responses[1] == {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"}


def test_a_document_is_sent_whole():
    message = MessagePayload(
        role="user",
        parts=[document_part(url="https://files.test/labs.pdf", pages=3, title="labs.pdf"), text_part("Summarize.")],
    )
    assert message.model.content == "[Document: labs.pdf, 3 pages]\nSummarize."
    _, anthropic = to_anthropic_messages([message])
    assert anthropic[0]["content"][0] == {
        "type": "document", "source": {"type": "url", "url": "https://files.test/labs.pdf"}, "title": "labs.pdf",
    }
    responses = to_responses_input([message])[0]["content"]
    assert responses[0] == {"type": "input_file", "filename": "labs.pdf", "file_url": "https://files.test/labs.pdf"}


def test_an_unresolved_ref_is_never_sent():
    with pytest.raises(ValueError, match="media_resolver"):
        to_chat_completions([_photo_message(ref="photo-1")])


async def test_the_llm_element_resolves_refs_for_each_request_and_keeps_the_ledger_copy():
    fetched = []

    async def resolver(part):
        fetched.append(part["source"]["ref"])
        return {"data": PNG}

    llm = LLMChatElement(backend="mock", output_mode="atomic", media_resolver=resolver)
    message = _photo_message(ref="photo-1")
    sent = await llm._resolve_media([message])
    assert fetched == ["photo-1"]
    assert sent[0] is not message
    assert sent[0].model.parts[1]["source"] == {"data": PNG}
    assert message.model.parts[1]["source"] == {"ref": "photo-1"}


def test_images_stay_until_the_window_moves_then_their_line_stands_in():
    history = HistoryHandlerModel(
        context_token_limit=500, trim_to_fraction=0.9, summary_token_threshold=0, projection_tiers={0: {}},
    )
    history.load_entries([MessagePayload(role="user", content="old question"),
                          MessagePayload(role="assistant", content="old " * 300)])
    history.load_entries([_photo_message(ref="photo-1"), MessagePayload(role="assistant", content="ok")])
    history.load_entries([MessagePayload(role="user", content="next"),
                          MessagePayload(role="assistant", content="more " * 100)])
    # Two turns later the photo is still sent as an image: the window has not moved.
    assert any(p.model.parts for p in history.get_context_payloads())

    # This turn finds the window over its limit: it moves past the old turn, and
    # the photo, kept, is shown as its line from now on.
    history.load_entries([MessagePayload(role="user", content="then")])
    shown = [p for p in history.get_context_payloads() if "rash" in p.model.content]
    assert shown and all(p.model.parts is None for p in shown)
    assert "[Image: rash]" in shown[0].model.content
    assert all("old question" not in p.model.content for p in history.get_context_payloads())


def test_parts_survive_the_records():
    history = HistoryHandlerModel(context_token_limit=8000, trim_to_fraction=0.5, projection_tiers={0: {}})
    history.load_entries([_photo_message(ref="photo-1")])
    rebuilt = HistoryHandlerModel(context_token_limit=8000, trim_to_fraction=0.5, projection_tiers={0: {}})
    rebuilt.load_records(history.export_records())
    assert rebuilt.get_context_payloads()[0].model.parts == history.get_context_payloads()[0].model.parts
