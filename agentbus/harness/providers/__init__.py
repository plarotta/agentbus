import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from agentbus.schemas.harness import ToolCall


@dataclass(slots=True)
class Chunk:
    """A streamed provider delta.

    Text deltas are appended into the assistant response. Tool call fields may
    arrive incrementally; the harness accumulator stitches them together.
    """

    text: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_arguments: str | dict[str, Any] | None = None
    # The complete assistant message in the provider's own block format, for
    # providers that require it back verbatim (Anthropic thinking blocks).
    provider_blocks: list[dict[str, Any]] | None = None


@dataclass(slots=True)
class ToolSchema:
    """Provider-facing tool declaration."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SystemPrompt:
    """Structured system prompt with a cacheable/static boundary."""

    static_prefix: str
    dynamic_suffix: str = ""

    def render(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": self.static_prefix,
                "cache_control": {"type": "ephemeral"},
            }
        ]
        if self.dynamic_suffix:
            blocks.append({"type": "text", "text": self.dynamic_suffix})
        return blocks

    def render_plain(self) -> str:
        if not self.dynamic_suffix:
            return self.static_prefix
        return f"{self.static_prefix}\n{self.dynamic_suffix}"


class Provider(Protocol):
    async def complete(
        self,
        messages: list[Any],
        tools: list[ToolSchema],
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: list[str] | None = None,
        signal: Any | None = None,
    ) -> AsyncIterator[Chunk]: ...

    @property
    def context_window(self) -> int: ...

    def count_tokens(self, messages: list[Any]) -> int: ...


def parse_tool_arguments(arguments: str | dict[str, Any] | None) -> dict[str, Any]:
    """Parse tool-call arguments, keeping malformed JSON under a ``raw`` key."""
    if isinstance(arguments, dict):
        return arguments
    stripped = (arguments or "").strip()
    if not stripped:
        return {}
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return {"raw": stripped}


def chunk_to_tool_call(chunk: Chunk) -> ToolCall | None:
    """Convert a single complete chunk into a ToolCall when possible."""
    if not chunk.tool_call_id or not chunk.tool_name:
        return None
    arguments = chunk.tool_arguments if isinstance(chunk.tool_arguments, dict) else {}
    return ToolCall(id=chunk.tool_call_id, name=chunk.tool_name, arguments=arguments)


__all__ = [
    "Chunk",
    "Provider",
    "SystemPrompt",
    "ToolSchema",
    "chunk_to_tool_call",
    "parse_tool_arguments",
]
