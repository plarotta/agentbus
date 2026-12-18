import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from agentbus.harness.providers import Chunk, ToolSchema


def _format_messages(messages: list[dict]) -> list[dict]:
    """Convert generic harness dicts to Ollama's chat format.

    Unlike OpenAI's, tool-call arguments are an object rather than a JSON
    string, and a result names its tool rather than its call id.
    """
    result: list[dict] = []
    tool_names: dict[str, str] = {}
    for msg in messages:
        role = msg["role"]
        content = msg.get("content", "")
        tool_calls = msg.get("tool_calls") or []

        if role == "tool_result":
            name = tool_names.get(msg.get("tool_call_id") or "", "")
            result.append({"role": "tool", "tool_name": name, "content": content})
        elif role == "assistant" and tool_calls:
            tool_names |= {tc["id"]: tc["name"] for tc in tool_calls}
            result.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": tc["arguments"]},
                        }
                        for tc in tool_calls
                    ],
                }
            )
        else:
            result.append({"role": role, "content": content})
    return result


class OllamaProvider:
    """Async Ollama provider.

    The implementation imports httpx lazily so the package remains importable
    without the optional provider extra installed.
    """

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434",
        context_window: int = 32_768,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self._context_window = context_window

    @property
    def context_window(self) -> int:
        return self._context_window

    def count_tokens(self, messages: list[Any]) -> int:
        return sum(max(1, len(json.dumps(message, default=str)) // 4) for message in messages)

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
            import httpx
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "OllamaProvider requires the optional 'ollama' extra (httpx)"
            ) from exc

        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens is not None:
            options["num_predict"] = max_tokens
        if stop:
            options["stop"] = stop
        payload = {
            "model": self.model,
            "messages": _format_messages(messages),
            "stream": True,
            "options": options,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in tools
            ],
        }

        async with (
            httpx.AsyncClient(base_url=self.base_url, timeout=60.0) as client,
            client.stream("POST", "/api/chat", json=payload) as response,
        ):
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line:
                    continue
                data = json.loads(line)
                message = data.get("message", {})
                if message.get("content"):
                    yield Chunk(text=message["content"])
                for tool_call in message.get("tool_calls", []):
                    function = tool_call.get("function", {})
                    yield Chunk(
                        # Ollama's documented format has no call id.
                        tool_call_id=tool_call.get("id") or str(uuid4()),
                        tool_name=function.get("name"),
                        tool_arguments=function.get("arguments", "{}"),
                    )
