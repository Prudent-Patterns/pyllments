"""
Token usage of one paid call, in one provider-neutral shape.

Every model call reports non-overlapping :class:`UsageLine` entries so that
``uncached_input_tokens + cached_input_tokens + cache_write_tokens == input_tokens``
holds by construction. Reasoning tokens live as an ``"of which"`` detail on the
``"output"`` line so they are never double-billed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal, Sequence

UsageSource = Literal["reported", "estimated"]

USAGE_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens")

_CACHE_WRITE_CLASSES = frozenset({"cache_write", "cache_write_5m", "cache_write_1h"})


def _plain(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    dump = getattr(raw, "model_dump", None)
    if callable(dump):
        dumped = dump()
        return dumped if isinstance(dumped, dict) else None
    return None


def _int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    return int(value) if isinstance(value, (int, float)) else 0


@dataclass(frozen=True)
class UsageLine:
    """One non-overlapping class of one billed item (quantities only, never prices)."""

    item: str
    cls: str
    quantity: int
    source: UsageSource = "reported"
    details: dict[str, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "item": self.item,
            "class": self.cls,
            "quantity": int(self.quantity),
            "source": self.source,
        }
        if self.details:
            out["details"] = {str(k): int(v) for k, v in self.details.items()}
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UsageLine:
        raw_details = data.get("details")
        details = (
            {str(k): _int(v) for k, v in raw_details.items() if _int(v) > 0}
            if isinstance(raw_details, dict)
            else None
        )
        source_val = data.get("source")
        source: UsageSource = "estimated" if source_val == "estimated" else "reported"
        return cls(
            item=str(data.get("item") or ""),
            cls=str(data.get("class") or data.get("cls") or ""),
            quantity=_int(data.get("quantity")),
            source=source,
            details=details or None,
        )


@dataclass(frozen=True)
class Usage:
    """Complete, non-overlapping usage lines for one request or a summed set of requests."""

    lines: tuple[UsageLine, ...] = ()

    @property
    def item(self) -> str:
        return self.lines[0].item if self.lines else ""

    @property
    def uncached_input_tokens(self) -> int:
        return sum(line.quantity for line in self.lines if line.cls == "input")

    @property
    def cached_input_tokens(self) -> int:
        return sum(line.quantity for line in self.lines if line.cls == "cache_read")

    @property
    def cache_write_5m_tokens(self) -> int:
        return sum(line.quantity for line in self.lines if line.cls == "cache_write_5m")

    @property
    def cache_write_1h_tokens(self) -> int:
        return sum(line.quantity for line in self.lines if line.cls == "cache_write_1h")

    @property
    def cache_write_tokens(self) -> int:
        return sum(line.quantity for line in self.lines if line.cls in _CACHE_WRITE_CLASSES)

    @property
    def input_tokens(self) -> int:
        return self.uncached_input_tokens + self.cached_input_tokens + self.cache_write_tokens

    @property
    def output_tokens(self) -> int:
        return sum(line.quantity for line in self.lines if line.cls == "output")

    @property
    def reasoning_tokens(self) -> int:
        return sum(
            _int((line.details or {}).get("reasoning"))
            for line in self.lines
            if line.cls == "output"
        )

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def estimated(self) -> bool:
        return any(line.source == "estimated" for line in self.lines)

    @property
    def reported(self) -> bool:
        return bool(self.lines) and all(line.source == "reported" for line in self.lines)

    def has_class(self, cls_name: str) -> bool:
        return any(line.cls == cls_name for line in self.lines)

    def with_line(self, line: UsageLine) -> Usage:
        if line.quantity <= 0:
            return self
        return Usage.merge((self, Usage(lines=(line,))))

    def to_dict(self) -> dict[str, Any]:
        return {"lines": [line.to_dict() for line in self.lines]}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Usage | None:
        if not isinstance(data, dict):
            return None
        raw_lines = data.get("lines")
        if not isinstance(raw_lines, list):
            return None
        lines = tuple(
            line
            for item in raw_lines
            if isinstance(item, dict)
            for line in (UsageLine.from_dict(item),)
            if line.quantity > 0 and line.cls
        )
        return cls(lines=lines) if lines else None

    @classmethod
    def merge(cls, usages: Iterable[Usage | None]) -> Usage:
        """Sum usage lines across multiple calls, grouped by (item, cls, source)."""
        totals: dict[tuple[str, str, UsageSource], int] = {}
        details_by_key: dict[tuple[str, str, UsageSource], dict[str, int]] = {}
        for usage in usages:
            if usage is None:
                continue
            for line in usage.lines:
                if line.quantity <= 0:
                    continue
                key = (line.item, line.cls, line.source)
                totals[key] = totals.get(key, 0) + int(line.quantity)
                if line.details:
                    bucket = details_by_key.setdefault(key, {})
                    for dk, dv in line.details.items():
                        bucket[dk] = bucket.get(dk, 0) + _int(dv)
        merged = tuple(
            UsageLine(
                item=item,
                cls=cls_name,
                quantity=qty,
                source=source,
                details=details_by_key.get((item, cls_name, source)) or None,
            )
            for (item, cls_name, source), qty in totals.items()
            if qty > 0
        )
        return cls(lines=merged)


@dataclass(frozen=True)
class TurnUsage:
    """Per-round and summed usage across a multi-round turn."""

    rounds: tuple[Usage | None, ...] = ()
    total: Usage = field(default_factory=Usage)
    request_count: int = 0

    @classmethod
    def from_rounds(
        cls,
        rounds: Sequence[Usage | None],
        *,
        request_count: int | None = None,
    ) -> TurnUsage:
        round_tuple = tuple(rounds)
        return cls(
            rounds=round_tuple,
            total=Usage.merge(round_tuple),
            request_count=len(round_tuple) if request_count is None else int(request_count),
        )


def usage_from_counts(
    *,
    item: str = "",
    uncached_input: Any = 0,
    cache_read: Any = 0,
    cache_write_5m: Any = 0,
    cache_write_1h: Any = 0,
    cache_write: Any = 0,
    output: Any = 0,
    reasoning: Any = 0,
    extra_lines: Sequence[UsageLine] = (),
    source: UsageSource = "reported",
) -> Usage | None:
    """Build a non-overlapping :class:`Usage` from component counts; None when empty."""
    lines: list[UsageLine] = []
    for cls_name, qty in (
        ("input", _int(uncached_input)),
        ("cache_read", _int(cache_read)),
        ("cache_write_5m", _int(cache_write_5m)),
        ("cache_write_1h", _int(cache_write_1h)),
        ("cache_write", _int(cache_write)),
    ):
        if qty > 0:
            lines.append(UsageLine(item=item, cls=cls_name, quantity=qty, source=source))

    out_qty = _int(output)
    if out_qty > 0:
        reasoning_qty = min(_int(reasoning), out_qty)
        details = {"reasoning": reasoning_qty} if reasoning_qty > 0 else None
        lines.append(
            UsageLine(item=item, cls="output", quantity=out_qty, source=source, details=details)
        )

    for extra in extra_lines:
        if extra.quantity > 0:
            lines.append(extra)

    return Usage(lines=tuple(lines)) if lines else None


def usage_record(
    input_tokens: Any = 0,
    cached_input_tokens: Any = 0,
    cache_write_tokens: Any = 0,
    output_tokens: Any = 0,
    *,
    item: str = "",
    cache_write_class: str = "cache_write_5m",
    reasoning_tokens: Any = 0,
    source: UsageSource = "reported",
) -> Usage:
    """Build a :class:`Usage` from whole-prompt ``input_tokens`` and its cached splits."""
    whole = _int(input_tokens)
    read = _int(cached_input_tokens)
    written = _int(cache_write_tokens)
    uncached = max(whole - read - written, 0)
    kwargs: dict[str, Any] = {
        "item": item,
        "uncached_input": uncached,
        "cache_read": read,
        "output": _int(output_tokens),
        "reasoning": _int(reasoning_tokens),
        "source": source,
    }
    if cache_write_class == "cache_write_1h":
        kwargs["cache_write_1h"] = written
    elif cache_write_class == "cache_write":
        kwargs["cache_write"] = written
    else:
        kwargs["cache_write_5m"] = written
    return usage_from_counts(**kwargs) or Usage()


def normalize_usage(
    raw: Any,
    *,
    item: str = "",
    cache_write_class: str = "cache_write_5m",
) -> Usage | None:
    """
    ``raw`` as a :class:`Usage`, or None when it carries no counts.

    Accepts a :class:`Usage`, a serialized ``{"lines": [...]}`` dict, a legacy
    4-key record (``input_tokens``, ``cached_input_tokens``, ``cache_write_tokens``,
    ``output_tokens``), or chat-completions usage (``prompt_tokens``,
    ``completion_tokens``, ``prompt_tokens_details``, ``completion_tokens_details``).
    """
    if raw is None:
        return None
    if isinstance(raw, Usage):
        return raw if raw.lines else None
    data = _plain(raw)
    if not data:
        return None
    if "lines" in data:
        return Usage.from_dict(data)
    if "cached_input_tokens" in data or "input_tokens" in data or "output_tokens" in data:
        usage = usage_record(
            input_tokens=data.get("input_tokens"),
            cached_input_tokens=data.get("cached_input_tokens"),
            cache_write_tokens=data.get("cache_write_tokens"),
            output_tokens=data.get("output_tokens"),
            item=item or str(data.get("item") or ""),
            cache_write_class=cache_write_class,
            reasoning_tokens=data.get("reasoning_tokens"),
        )
        return usage if usage.lines else None
    if "prompt_tokens" in data or "completion_tokens" in data:
        prompt_details = _plain(data.get("prompt_tokens_details")) or {}
        completion_details = _plain(data.get("completion_tokens_details")) or {}
        usage = usage_record(
            input_tokens=data.get("prompt_tokens"),
            cached_input_tokens=prompt_details.get("cached_tokens"),
            cache_write_tokens=prompt_details.get("cache_write_tokens"),
            output_tokens=data.get("completion_tokens"),
            item=item or str(data.get("item") or ""),
            cache_write_class=cache_write_class,
            reasoning_tokens=completion_details.get("reasoning_tokens"),
        )
        return usage if usage.lines else None
    return None
