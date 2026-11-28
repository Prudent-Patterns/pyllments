"""Built-in tool execution guards: result cutting, step limits, and per-run allowances (G6/G10)."""

from __future__ import annotations

from typing import Any, Callable

from pyllments.common.token_estimate import estimate_tokens

from .function_tool_adapter import result_text

STEP_LIMIT_TEXT = "limit reached"
_OVERSIZED_ERROR = "the result is too large for one step: ask for less at a time"


def allowance_limit_text(name: str) -> str:
    return (
        f"limit reached: {name} has no allowance left in this turn. "
        "Answer the person with what you have."
    )


def _halve_longest(value: Any) -> Any:
    """Return ``value`` with its longest string cut in half and marked."""
    path: tuple[Any, ...] | None = None
    longest = -1

    def walk(node: Any, at: tuple[Any, ...]) -> None:
        nonlocal path, longest
        if isinstance(node, str) and len(node) > longest:
            path, longest = at, len(node)
        elif isinstance(node, dict):
            for key, child in node.items():
                if not at and key == "cut":
                    continue
                walk(child, (*at, key))
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, (*at, index))

    walk(value, ())
    if path is None or longest < 2:
        return value

    def rebuilt(node: Any, at: tuple[Any, ...]) -> Any:
        if not at:
            return node[: len(node) // 2] + "…"
        head, rest = at[0], at[1:]
        if isinstance(node, dict):
            return {**node, head: rebuilt(node[head], rest)}
        copy = list(node)
        copy[head] = rebuilt(node[head], rest)
        return copy

    return rebuilt(value, path)


def _cut_string_head_tail(
    text: str,
    *,
    token_limit: int,
    estimate_fn: Callable[[str], int],
) -> str:
    """Cut a plain string keeping head and tail with a clear truncation marker."""
    marker = "\n… [truncated] …\n"
    if estimate_fn(marker) > token_limit:
        raise ValueError(_OVERSIZED_ERROR)
    lo, hi = 0, len(text)
    best: str | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        head_len = (mid + 1) // 2
        tail_len = mid - head_len
        candidate = (
            f"{text[:head_len]}{marker}{text[len(text) - tail_len:]}"
            if tail_len > 0
            else f"{text[:head_len]}{marker}"
        )
        if estimate_fn(candidate) <= token_limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        raise ValueError(_OVERSIZED_ERROR)
    return best


def fit_result_value(
    value: Any,
    *,
    token_limit: int,
    cuttable: bool = True,
    estimate_fn: Callable[[str], int] = estimate_tokens,
) -> tuple[Any, bool]:
    """Fit ``value`` within ``token_limit`` estimated tokens; returns ``(value, was_cut)``.

    For dict payloads, trailing entries in ``items`` or ``records`` are dropped
    first (marking ``cut`` and ``truncated: True``), then the longest strings are
    halved until the JSON fits. For plain strings, head and tail are preserved
    with a truncation marker. Non-cuttable tools raise ``ValueError`` instead of
    silently losing structure.
    """
    if estimate_fn(result_text(value)) <= token_limit:
        return value, False

    if not cuttable:
        raise ValueError(_OVERSIZED_ERROR)

    if isinstance(value, str):
        return _cut_string_head_tail(value, token_limit=token_limit, estimate_fn=estimate_fn), True

    if isinstance(value, dict):
        fitted = dict(value)
        for key in ("items", "records"):
            kept = fitted.get(key)
            if not isinstance(kept, list):
                continue
            kept = list(kept)
            while len(kept) > 1 and estimate_fn(result_text({**fitted, key: kept})) > token_limit:
                kept.pop()
            dropped = len(value[key]) - len(kept)
            fitted[key] = kept
            if dropped:
                fitted["cut"] = (
                    f"{dropped} more not shown: a step's results are capped; "
                    "ask for fewer, or narrow the request"
                )
                fitted["truncated"] = True
        for _ in range(64):
            if estimate_fn(result_text(fitted)) <= token_limit:
                return fitted, True
            next_fitted = _halve_longest(fitted)
            if next_fitted == fitted:
                break
            fitted = next_fitted
            if isinstance(fitted, dict):
                fitted["truncated"] = True
        if estimate_fn(result_text(fitted)) <= token_limit:
            return fitted, True
        raise ValueError(_OVERSIZED_ERROR)

    if isinstance(value, list):
        kept = list(value)
        while len(kept) > 1 and estimate_fn(result_text(kept)) > token_limit:
            kept.pop()
        if estimate_fn(result_text(kept)) <= token_limit:
            return kept, True
        for _ in range(64):
            if estimate_fn(result_text(kept)) <= token_limit:
                return kept, True
            next_kept = _halve_longest(kept)
            if next_kept == kept:
                break
            kept = next_kept
        if estimate_fn(result_text(kept)) <= token_limit:
            return kept, True
        raise ValueError(_OVERSIZED_ERROR)

    return _cut_string_head_tail(
        result_text(value), token_limit=token_limit, estimate_fn=estimate_fn
    ), True


def fit_tool_result_dict(
    result_dict: dict[str, Any],
    *,
    token_limit: int | None,
    cuttable: bool = True,
    estimate_fn: Callable[[str], int] = estimate_tokens,
) -> dict[str, Any]:
    """Enforce ``token_limit`` on a normalized ``ToolResult.to_dict()`` before history storage (G6)."""
    if token_limit is None:
        return result_dict
    raw = result_dict.get("raw")
    if isinstance(raw, dict) and "value" in raw:
        fitted_val, was_cut = fit_result_value(
            raw["value"],
            token_limit=token_limit,
            cuttable=cuttable,
            estimate_fn=estimate_fn,
        )
        if not was_cut:
            return result_dict
        meta = dict(result_dict.get("metadata") or {})
        meta["truncated"] = True
        return {
            "content": [{"type": "text", "text": result_text(fitted_val)}],
            "raw": {**raw, "value": fitted_val},
            "metadata": meta,
        }

    content = list(result_dict.get("content") or [])
    combined = "\n".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
    if estimate_fn(combined) <= token_limit:
        return result_dict
    if not cuttable:
        raise ValueError(_OVERSIZED_ERROR)
    cut_text = _cut_string_head_tail(combined, token_limit=token_limit, estimate_fn=estimate_fn)
    meta = dict(result_dict.get("metadata") or {})
    meta["truncated"] = True
    return {
        "content": [{"type": "text", "text": cut_text}],
        "raw": raw,
        "metadata": meta,
    }


class RunAllowanceLedger:
    """Per-run synchronous claim/release/record tracker for billed tool allowances."""

    def __init__(self, allowance_lookup: Callable[[str, str], int]):
        self._allowance = allowance_lookup
        self._used: dict[tuple[str, str], int] = {}
        self._reserved: dict[tuple[str, str], int] = {}

    def remaining(self, item: str, cls: str) -> int:
        key = (item, cls)
        return self._allowance(item, cls) - self._used.get(key, 0) - self._reserved.get(key, 0)

    def claim(self, item: str, cls: str, units: int = 1) -> bool:
        """Synchronously reserve ``units`` before awaiting so parallel calls cannot overspend."""
        if self.remaining(item, cls) < units:
            return False
        key = (item, cls)
        self._reserved[key] = self._reserved.get(key, 0) + units
        return True

    def release_claim(self, item: str, cls: str, units: int = 1) -> None:
        key = (item, cls)
        left = self._reserved.get(key, 0) - units
        if left > 0:
            self._reserved[key] = left
        else:
            self._reserved.pop(key, None)

    def record(self, item: str, cls: str, quantity: int) -> None:
        key = (item, cls)
        self._used[key] = self._used.get(key, 0) + int(quantity)
