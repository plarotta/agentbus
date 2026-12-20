"""Run AgentBus's chat graph (planner + tool nodes on a MessageBus) as an Inspect AI agent.

AgentBus runs as it is today: its own system prompt, tool loop and iteration cap, no retries.
The bridge is a provider, `InspectProvider`, that calls Inspect's model API directly, because
Inspect's `agent_bridge()` rejects streamed requests and AgentBus's OpenAI provider streams.

Limitations:
- Only the last user message is sent; AgentBus starts every sample with an empty session.
- Tool errors reach the model as plain tool-result text, as in `agentbus chat`.
- Token counting is a character estimate; AgentBus uses it only to decide on compaction.
- If no reply arrives within `max_turn_seconds` the sample gets no assistant message.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

from inspect_ai.agent import Agent, AgentState, agent
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.tool import Tool, ToolCall, ToolDef, ToolInfo, ToolParams

from agentbus.bus import MessageBus
from agentbus.chat._config import ChatConfig
from agentbus.chat._planner import _SYSTEM_PROMPT, ChatPlannerNode
from agentbus.chat._tools import ChatToolNode
from agentbus.harness.providers import Chunk, ToolSchema
from agentbus.message import Message
from agentbus.node import Node
from agentbus.schemas.common import InboundChat, OutboundChat, ToolRequest
from agentbus.schemas.common import ToolResult as BusToolResult
from agentbus.schemas.harness import PlannerStatus
from agentbus.topic import Topic


def _text(content: Any) -> str:
    """AgentBus content is a string or a list of content-block dicts."""
    if isinstance(content, str):
        return content
    return "".join(b.get("text") or "" for b in content)


class InspectProvider:
    """AgentBus `Provider` backed by Inspect's currently active model, without streaming."""

    def __init__(self, system_prompt: str | None = None, context_window: int = 128_000) -> None:
        self._system_prompt = system_prompt
        self._context_window = context_window

    @property
    def context_window(self) -> int:
        return self._context_window

    def count_tokens(self, messages: list[Any]) -> int:
        """Rough estimate: four characters per token."""
        return sum(len(_text(m.get("content", ""))) for m in messages) // 4

    @staticmethod
    def to_inspect_messages(messages: list[dict[str, Any]]) -> list[ChatMessage]:
        converted: list[ChatMessage] = []
        names: dict[str, str] = {}
        for m in messages:
            content = _text(m.get("content", ""))
            calls = m.get("tool_calls") or []
            if m["role"] == "tool_result":
                call_id = m.get("tool_call_id") or ""
                converted.append(
                    ChatMessageTool(
                        content=content, tool_call_id=call_id, function=names.get(call_id)
                    )
                )
            elif m["role"] == "assistant":
                for c in calls:
                    names[c["id"]] = c["name"]
                converted.append(
                    ChatMessageAssistant(
                        content=content,
                        tool_calls=[
                            ToolCall(id=c["id"], function=c["name"], arguments=c["arguments"])
                            for c in calls
                        ]
                        or None,
                    )
                )
            else:
                converted.append(ChatMessageUser(content=content))
        return converted

    @staticmethod
    def to_tool_info(tool: ToolSchema) -> ToolInfo:
        return ToolInfo(
            name=tool.name,
            description=tool.description,
            parameters=ToolParams.model_validate(tool.input_schema),
        )

    async def complete(
        self,
        messages: list[Any],
        tools: list[ToolSchema],
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: list[str] | None = None,
        signal: Any | None = None,
    ) -> AsyncIterator[Chunk]:
        chat = self.to_inspect_messages(messages)
        if self._system_prompt:
            chat.insert(0, ChatMessageSystem(content=self._system_prompt))
        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens is not None:
            options["max_tokens"] = max_tokens
        if stop:
            options["stop_seqs"] = stop
        output = await get_model().generate(
            chat, [self.to_tool_info(t) for t in tools], config=GenerateConfig(**options)
        )
        if output.completion:
            yield Chunk(text=output.completion)
        for call in output.message.tool_calls or []:
            yield Chunk(
                tool_call_id=call.id, tool_name=call.function, tool_arguments=call.arguments
            )


def _tool_output(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        return "".join(getattr(c, "text", "") or str(c) for c in result)
    return str(getattr(result, "text", result))


class InspectToolNode(Node):
    """Runs Inspect tools for `/tools/request`; ignores tools it does not own."""

    name = "inspect_tools"
    subscriptions = ["/tools/request"]
    publications = ["/tools/result"]

    def __init__(self, tools: list[Tool]) -> None:
        self._tools = {d.name: d.tool for d in map(ToolDef, tools)}
        self._bus = None

    async def on_init(self, bus) -> None:
        self._bus = bus

    async def on_message(self, msg: Message) -> None:
        request: ToolRequest = msg.payload
        tool = self._tools.get(request.tool)
        if tool is None:
            return
        output: str | None = None
        error: str | None = None
        try:
            output = _tool_output(await tool(**request.params))
        except Exception as exc:
            error = str(exc)
        await self._bus.publish(
            "/tools/result",
            BusToolResult(tool_call_id=msg.id, output=output, error=error),
            correlation_id=msg.correlation_id,
        )


class _ReplyCaptureNode(Node):
    name = "reply_capture"
    subscriptions = ["/outbound"]
    publications: list[str] = []

    def __init__(self, replies: list[str]) -> None:
        self._replies = replies

    async def on_message(self, msg: Message) -> None:
        self._replies.append(msg.payload.text)


@agent
def agentbus_agent(
    tools: list[Tool] | None = None,
    builtin_tools: list[str] | None = None,
    max_turn_seconds: float = 600.0,
) -> Agent:
    """AgentBus chat graph as an Inspect agent.

    Args:
        tools: Inspect tools offered to AgentBus's planner.
        builtin_tools: AgentBus builtin chat tools to enable (bash, file_read, ...).
        max_turn_seconds: Wall-clock limit for the turn.
    """
    tools = tools or []
    builtin_tools = builtin_tools or []

    async def run(state: AgentState) -> AgentState:
        question = next(m.text for m in reversed(state.messages) if isinstance(m, ChatMessageUser))
        replies: list[str] = []

        bus = MessageBus(socket_path=None)
        bus.register_topic(Topic[InboundChat]("/inbound", retention=50))
        bus.register_topic(Topic[OutboundChat]("/outbound", retention=50))
        bus.register_topic(Topic[ToolRequest]("/tools/request", retention=20))
        bus.register_topic(Topic[BusToolResult]("/tools/result", retention=20))
        bus.register_topic(Topic[PlannerStatus]("/planning/status", retention=20))
        bus.register_node(
            ChatPlannerNode(
                ChatConfig(provider="inspect", model="injected-provider", tools=builtin_tools),
                provider=InspectProvider(system_prompt=_SYSTEM_PROMPT),
                extra_tools=[
                    ToolSchema(
                        name=d.name,
                        description=d.description,
                        input_schema=d.parameters.model_dump(exclude_none=True),
                    )
                    for d in map(ToolDef, tools)
                ],
            )
        )
        if builtin_tools:
            bus.register_node(ChatToolNode(builtin_tools))
        if tools:
            bus.register_node(InspectToolNode(tools))
        bus.register_node(_ReplyCaptureNode(replies))

        bus_task = asyncio.create_task(
            bus.spin(until=lambda: bool(replies), timeout=max_turn_seconds)
        )
        try:
            bus.publish("/inbound", InboundChat(channel="inspect", sender="user", text=question))
            await bus_task
        finally:
            bus_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bus_task

        if replies:
            state.messages.append(ChatMessageAssistant(content=replies[0]))
            state.output = ModelOutput.from_content(model=str(get_model()), content=replies[0])
        return state

    return run
