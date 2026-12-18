from agentbus.harness.compaction import (
    MAX_CONSECUTIVE_COMPACT_FAILURES,
    MAX_TOOL_OUTPUT_TOKENS,
    AutoCompact,
    MicroCompact,
    estimate_tokens,
)
from agentbus.schemas.harness import ConversationTurn


async def test_microcompact_truncates_large_tool_output():
    compact = MicroCompact(max_tool_output_tokens=100)
    large_output = "x" * 500
    messages = [
        ConversationTurn(role="tool_result", content=large_output, token_count=200),
    ]

    compacted = await compact.compact(messages)

    assert "tool output truncated" in compacted[0].content


async def test_autocompact_circuit_breaker_stops_after_three_failures():
    calls = 0

    async def failing_summary(messages):
        nonlocal calls
        calls += 1
        raise RuntimeError("nope")

    compact = AutoCompact(failing_summary)
    messages = [ConversationTurn(role="user", content="hello", token_count=1)]

    for _ in range(MAX_CONSECUTIVE_COMPACT_FAILURES + 2):
        result = await compact.compact(messages)
        assert result.compacted is False

    assert calls == MAX_CONSECUTIVE_COMPACT_FAILURES
    assert compact.breaker.is_open


async def test_microcompact_keeps_start_and_end_within_budget():
    compact = MicroCompact()
    output = "START" + "x" * 100_000 + "END"
    [turn] = await compact.compact([ConversationTurn(role="tool_result", content=output)])

    assert turn.content.startswith("START")
    assert turn.content.endswith("END")
    assert 0.9 * MAX_TOOL_OUTPUT_TOKENS < estimate_tokens(turn.content) <= MAX_TOOL_OUTPUT_TOKENS
    assert await compact.compact([turn]) == [turn]  # already within budget


async def test_autocompact_drops_provider_blocks_bound_to_the_old_history():
    async def summarize(messages):
        return "summary"

    turn = ConversationTurn(role="assistant", content="", provider_blocks=[{"type": "thinking"}])
    result = await AutoCompact(summarize).compact([turn])
    assert result.messages[-1].provider_blocks is None
