import json
from collections.abc import AsyncIterator
from typing import Any

from agentbus.harness.providers import Chunk, SystemPrompt, ToolSchema


class OpenAIProvider:
    """OpenAI-compatible provider with optional custom base URL support."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        context_window: int = 128_000,
        system_prompt: SystemPrompt | None = None,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self._context_window = context_window
        self.system_prompt = system_prompt

    @property
    def context_window(self) -> int:
        return self._context_window

    def count_tokens(self, messages: list[Any]) -> int:
        return sum(max(1, len(json.dumps(message, default=str)) // 4) for message in messages)

    def _format_messages(self, messages: list[dict]) -> list[dict]:
        """Convert generic harness message dicts to OpenAI's chat format.

        OpenAI requires:
          - assistant tool calls → role "assistant" with "tool_calls" list (function format)
          - tool results         → role "tool" with "tool_call_id"
        """
        result: list[dict] = []
        for msg in messages:
            role = msg["role"]
            content = msg.get("content", "")
            tool_calls = msg.get("tool_calls") or []
            tool_call_id = msg.get("tool_call_id")

            if role == "tool_result":
                result.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id or "",
                        "content": content,
                    }
                )
            elif role == "assistant" and tool_calls:
                result.append(
                    {
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": (
                                        json.dumps(tc["arguments"])
                                        if isinstance(tc["arguments"], dict)
                                        else tc["arguments"]
                                    ),
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                )
            else:
                result.append({"role": role, "content": content})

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
            from openai import AsyncOpenAI
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "OpenAIProvider requires the optional 'openai' extra"
            ) from exc

        client = AsyncOpenAI(api_key=self.api_key, base_url=self.base_url)
        formatted = self._format_messages(messages)
        if self.system_prompt:
            formatted.insert(0, {"role": "system", "content": self.system_prompt.render_plain()})
        # Options left unset are omitted: some models reject any explicit value.
        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens is not None:
            options["max_tokens"] = max_tokens
        if stop:
            options["stop"] = stop
        if tools:
            options["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in tools
            ]
        stream = await client.chat.completions.create(
            model=self.model, messages=formatted, stream=True, **options
        )
        # Only the first delta of a tool call carries its id; later argument
        # fragments identify the call by index.
        call_ids: dict[int, str] = {}
        async for chunk in stream:
            for choice in chunk.choices:
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                if getattr(delta, "content", None):
                    yield Chunk(text=delta.content)
                for tool_call in getattr(delta, "tool_calls", []) or []:
                    function = getattr(tool_call, "function", None)
                    if tool_call.id:
                        call_ids[tool_call.index] = tool_call.id
                    yield Chunk(
                        tool_call_id=call_ids.get(tool_call.index),
                        tool_name=getattr(function, "name", None),
                        tool_arguments=getattr(function, "arguments", None),
                    )
