import json
from collections.abc import AsyncIterator
from typing import Any

from agentbus.harness.providers import (
    Chunk,
    SystemPrompt,
    ToolSchema,
    parse_tool_arguments,
)

# Includes thinking, which current models always do; 1024 cut replies short.
DEFAULT_MAX_TOKENS = 8192


class AnthropicProvider:
    """Anthropic streaming provider."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        context_window: int = 200_000,
        system_prompt: SystemPrompt | None = None,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self._context_window = context_window
        self.system_prompt = system_prompt

    @property
    def context_window(self) -> int:
        return self._context_window

    def count_tokens(self, messages: list[Any]) -> int:
        return sum(max(1, len(json.dumps(message, default=str)) // 4) for message in messages)

    def _format_messages(self, messages: list[dict]) -> list[dict]:
        """Convert generic harness message dicts to Anthropic's content-block format.

        Anthropic requires:
          - assistant tool calls  → content blocks of type "tool_use"
          - tool results          → role "user" with content blocks of type "tool_result"
                                    (consecutive results are grouped into one user message)
          - thinking blocks       → returned unmodified for the tool loop in progress;
                                    turns before the latest user message omit them
        """
        latest_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
        result: list[dict] = []
        i = 0
        while i < len(messages):
            msg = messages[i]
            role = msg["role"]

            if role == "tool_result":
                # Collect all consecutive tool_result turns into one user message.
                tool_result_blocks: list[dict] = []
                while i < len(messages) and messages[i]["role"] == "tool_result":
                    m = messages[i]
                    tool_result_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": m.get("tool_call_id", ""),
                            "content": m.get("content", ""),
                        }
                    )
                    i += 1
                result.append({"role": "user", "content": tool_result_blocks})

            elif role == "assistant":
                content = msg.get("content", "")
                tool_calls = msg.get("tool_calls") or []
                if msg.get("provider_blocks") and i > latest_user:
                    result.append({"role": "assistant", "content": msg["provider_blocks"]})
                elif tool_calls:
                    blocks: list[dict] = []
                    if content:
                        blocks.append({"type": "text", "text": content})
                    for tc in tool_calls:
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc["id"],
                                "name": tc["name"],
                                "input": tc["arguments"],
                            }
                        )
                    result.append({"role": "assistant", "content": blocks})
                else:
                    result.append({"role": "assistant", "content": content})
                i += 1

            else:  # user
                result.append({"role": "user", "content": msg.get("content", "")})
                i += 1

        return result

    async def complete(
        self,
        messages: list[Any],
        tools: list[ToolSchema],
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: list[str] | None = None,
        signal: Any | None = None,
    ) -> AsyncIterator[Chunk]:
        try:
            import anthropic
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "AnthropicProvider requires the optional 'anthropic' extra"
            ) from exc

        client = anthropic.AsyncAnthropic(api_key=self.api_key)
        formatted = self._format_messages(messages)
        # Options left unset are omitted: current models reject sampling parameters.
        options: dict[str, Any] = {}
        if self.system_prompt:
            options["system"] = self.system_prompt.render()
        if temperature is not None:
            options["temperature"] = temperature
        if stop:
            options["stop_sequences"] = stop
        if tools:
            options["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in tools
            ]
        stream = await client.messages.create(
            model=self.model,
            messages=formatted,
            max_tokens=max_tokens or DEFAULT_MAX_TOKENS,
            stream=True,
            **options,
        )

        # Rebuild each content block from its stream:
        #   content_block_start  → the block's fixed fields (tool input is {})
        #   content_block_delta  → text, thinking, signature or input fragments
        #   content_block_stop   → signals the block is complete
        blocks: dict[int, dict[str, Any]] = {}
        tool_json: dict[int, str] = {}

        async with stream as events:
            async for event in events:
                if event.type == "content_block_start":
                    blocks[event.index] = event.content_block.to_dict()
                elif event.type == "content_block_delta":
                    delta, block = event.delta, blocks[event.index]
                    if delta.type == "text_delta":
                        block["text"] += delta.text
                        yield Chunk(text=delta.text)
                    elif delta.type == "thinking_delta":
                        block["thinking"] += delta.thinking
                    elif delta.type == "signature_delta":
                        block["signature"] = delta.signature
                    elif delta.type == "input_json_delta":
                        tool_json[event.index] = tool_json.get(event.index, "") + delta.partial_json
                elif event.type == "content_block_stop":
                    block = blocks[event.index]
                    if block["type"] == "tool_use":
                        call = Chunk(
                            tool_call_id=block["id"],
                            tool_name=block["name"],
                            tool_arguments=tool_json.get(event.index, ""),
                        )
                        block["input"] = parse_tool_arguments(call.tool_arguments)
                        yield call

        if any(b["type"] in ("thinking", "redacted_thinking") for b in blocks.values()):
            yield Chunk(provider_blocks=[blocks[i] for i in sorted(blocks)])
