"""
The parts of a message that is more than text: images and documents.

A part is a plain dict, so it is stored and exported like the rest of a
message. Its media comes from one ``source``:

- ``{"data": "<base64>"}``: the bytes themselves;
- ``{"url": "https://..."}``: a link the provider fetches;
- ``{"ref": "<host id>"}``: the host's own name for a stored file. A ref is
  never sent: ``LLMChatElement.media_resolver`` turns it into ``data`` or a
  ``url`` for each request, so a ledger keeps names, not bytes.

Every backend reads parts through the chat-completions content list
(``to_wire_content``) and reshapes it to its own blocks. ``MessageModel.content``
stays the text view of the message: its text parts, and a bracketed line for
each image or document, which is what summaries, search and logs read.
"""

from __future__ import annotations

import math
from typing import Any, Awaitable, Callable, Iterable

PART_TYPES = ("text", "image", "document")

# Estimates for the budget, high on purpose: an image as Anthropic counts it
# (28-pixel patches, about 1,600 at most), a document page as its text plus an
# image of the page.
IMAGE_PATCH = 28
IMAGE_MAX_TOKENS = 1600
DOCUMENT_PAGE_TOKENS = 3000
DOCUMENT_PAGES_UNKNOWN = 10

MediaResolver = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": str(text)}


def _source(data: str | None, url: str | None, ref: str | None) -> dict[str, str]:
    given = {key: value for key, value in (("data", data), ("url", url), ("ref", ref)) if value}
    if len(given) != 1:
        raise ValueError("A media part needs exactly one of data, url or ref")
    return given


def image_part(
    media_type: str,
    *,
    data: str | None = None,
    url: str | None = None,
    ref: str | None = None,
    width: int | None = None,
    height: int | None = None,
    alt: str | None = None,
) -> dict[str, Any]:
    """An image; ``width`` and ``height`` in pixels make its token estimate exact."""
    if not media_type.startswith("image/"):
        raise ValueError(f"An image part needs an image media type, not {media_type!r}")
    part: dict[str, Any] = {"type": "image", "media_type": media_type, "source": _source(data, url, ref)}
    if width and height:
        part["width"], part["height"] = int(width), int(height)
    if alt:
        part["alt"] = str(alt)
    return part


def document_part(
    media_type: str = "application/pdf",
    *,
    data: str | None = None,
    url: str | None = None,
    ref: str | None = None,
    pages: int | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """A document the model reads whole (a PDF); ``pages`` makes its estimate exact."""
    part: dict[str, Any] = {"type": "document", "media_type": media_type, "source": _source(data, url, ref)}
    if pages:
        part["pages"] = int(pages)
    if title:
        part["title"] = str(title)
    return part


def check_parts(parts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The parts as given, after checking each has a known type and one source."""
    checked = []
    for part in parts:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind not in PART_TYPES:
            raise ValueError(f"Unknown message part type {kind!r}")
        if kind != "text":
            source = part.get("source")
            if not isinstance(source, dict) or len(source) != 1 or next(iter(source)) not in ("data", "url", "ref"):
                raise ValueError(f"A {kind} part needs a source with one of data, url or ref")
        checked.append(part)
    return checked


def has_media(parts: Iterable[dict[str, Any]] | None) -> bool:
    return any(part.get("type") != "text" for part in parts or ())


def part_label(part: dict[str, Any]) -> str:
    """The bracketed line that stands for an image or document in the text view."""
    if part["type"] == "image":
        return f"[Image: {part.get('alt') or part.get('media_type')}]"
    title = part.get("title") or part.get("media_type")
    pages = f", {part['pages']} pages" if part.get("pages") else ""
    return f"[Document: {title}{pages}]"


def parts_text(parts: Iterable[dict[str, Any]]) -> str:
    """The text view: text parts as they are, media as their bracketed lines."""
    return "\n".join(part["text"] if part["type"] == "text" else part_label(part) for part in parts)


def media_tokens(part: dict[str, Any]) -> int:
    """A generous token estimate for one image or document part."""
    if part["type"] == "image":
        width, height = part.get("width"), part.get("height")
        if not (width and height):
            return IMAGE_MAX_TOKENS
        return min(IMAGE_MAX_TOKENS, math.ceil(width / IMAGE_PATCH) * math.ceil(height / IMAGE_PATCH))
    if part["type"] == "document":
        return DOCUMENT_PAGE_TOKENS * int(part.get("pages") or DOCUMENT_PAGES_UNKNOWN)
    return 0


def _data_url(part: dict[str, Any]) -> str:
    source = part["source"]
    if "ref" in source:
        raise ValueError(
            f"Media ref {source['ref']!r} was not resolved: set LLMChatElement.media_resolver"
        )
    if "url" in source:
        return source["url"]
    return f"data:{part['media_type']};base64,{source['data']}"


def to_wire_content(parts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parts as a chat-completions content list, the form every backend reshapes."""
    content: list[dict[str, Any]] = []
    for part in parts:
        if part["type"] == "text":
            content.append({"type": "text", "text": part["text"]})
        elif part["type"] == "image":
            content.append({"type": "image_url", "image_url": {"url": _data_url(part)}})
        else:
            file: dict[str, Any] = {"filename": part.get("title") or "document"}
            if "url" in part["source"]:
                file["file_url"] = part["source"]["url"]
            else:
                file["file_data"] = _data_url(part)
            content.append({"type": "file", "file": file})
    return content


def split_data_url(url: str) -> tuple[str, str] | None:
    """``(media_type, base64 data)`` for a data URL; None for a web link."""
    if not url.startswith("data:") or ";base64," not in url:
        return None
    head, data = url[5:].split(";base64,", 1)
    return head, data


async def resolve_parts(parts: list[dict[str, Any]], resolver: MediaResolver | None) -> list[dict[str, Any]]:
    """Copies of the parts with every ref replaced by what the resolver gives for it."""
    resolved = []
    for part in parts:
        source = part.get("source") or {}
        if "ref" in source:
            if resolver is None:
                raise ValueError(
                    f"Media ref {source['ref']!r} needs LLMChatElement.media_resolver"
                )
            new_source = await resolver(dict(part))
            part = {**part, "source": _source(new_source.get("data"), new_source.get("url"), None)}
        resolved.append(part)
    return resolved
