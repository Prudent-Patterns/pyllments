from pyllments.payloads.message.usage import (
    TurnUsage,
    Usage,
    UsageLine,
    normalize_usage,
    usage_from_counts,
)


def test_a_record_passes_through_with_non_overlapping_lines():
    usage = normalize_usage({"input_tokens": 9, "cached_input_tokens": 4, "output_tokens": 2})
    assert isinstance(usage, Usage)
    assert usage.input_tokens == 9
    assert usage.uncached_input_tokens == 5
    assert usage.cached_input_tokens == 4
    assert usage.cache_write_tokens == 0
    assert usage.output_tokens == 2
    assert (
        usage.uncached_input_tokens + usage.cached_input_tokens + usage.cache_write_tokens
        == usage.input_tokens
    )


def test_chat_completions_usage_is_read_with_reasoning_detail():
    raw = {
        "prompt_tokens": 50,
        "completion_tokens": 15,
        "prompt_tokens_details": {"cached_tokens": 32},
        "completion_tokens_details": {"reasoning_tokens": 10},
    }
    usage = normalize_usage(raw, item="openai/gpt-5.5")
    assert isinstance(usage, Usage)
    assert usage.input_tokens == 50
    assert usage.uncached_input_tokens == 18
    assert usage.cached_input_tokens == 32
    assert usage.output_tokens == 15
    assert usage.reasoning_tokens == 10
    # Reasoning is an "of which" detail on output, never a second billed line.
    assert [line.cls for line in usage.lines] == ["input", "cache_read", "output"]


def test_no_counts_is_none():
    assert normalize_usage(None) is None
    assert normalize_usage({}) is None
    assert normalize_usage({"something": 1}) is None


def test_usage_roundtrip_and_merge():
    r1 = usage_from_counts(
        item="anthropic/claude-haiku-5-5",
        uncached_input=10,
        cache_read=100,
        cache_write_5m=20,
        output=15,
    )
    r2 = usage_from_counts(
        item="anthropic/claude-haiku-5-5",
        uncached_input=5,
        cache_read=130,
        cache_write_1h=10,
        output=8,
    )
    assert r1 is not None and r2 is not None
    assert Usage.from_dict(r1.to_dict()) == r1

    turn = TurnUsage.from_rounds([r1, r2])
    assert turn.request_count == 2
    assert turn.total.uncached_input_tokens == 15
    assert turn.total.cached_input_tokens == 230
    assert turn.total.cache_write_5m_tokens == 20
    assert turn.total.cache_write_1h_tokens == 10
    assert turn.total.cache_write_tokens == 30
    assert turn.total.input_tokens == 275
    assert turn.total.output_tokens == 23
    assert turn.total.estimated is False

    est_line = UsageLine(item="anthropic/claude-haiku-5-5", cls="output", quantity=4, source="estimated")
    mixed = r1.with_line(est_line)
    assert mixed.estimated is True
    assert mixed.output_tokens == 19
