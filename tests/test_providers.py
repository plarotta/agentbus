"""Provider request/stream tests.

These drive the real provider code (and the real OpenAI / Anthropic SDKs)
against a local HTTP server that records each request body and replies with a
canned stream, so they cover what actually goes over the wire.
"""

import asyncio
import json

import pytest

from agentbus.harness import Harness, Session
from agentbus.harness.providers import SystemPrompt, ToolSchema
from agentbus.schemas.harness import ToolResult

TOOLS = [ToolSchema("bash", "Run a command", {"type": "object", "properties": {}})]


class FakeAPI:
    """Minimal HTTP server: pops one canned response body per request."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[str] = []
        self.url = ""

    async def handle(self, reader, writer) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
        length = int(head.split("content-length:")[1].split("\r\n")[0])
        self.requests.append(json.loads(await reader.readexactly(length)))
        body = self.responses.pop(0).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n"
            + f"content-length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()


@pytest.fixture
async def api(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    fake = FakeAPI()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", fake.url)
    yield fake
    server.close()


async def run_tool_loop(provider, tmp_path) -> tuple[list, str]:
    calls = []

    async def execute(call):
        calls.append(call)
        return ToolResult(tool_call_id=call.id, output="file.txt")

    harness = Harness(
        provider=provider, tool_executor=execute, tools=TOOLS, session=Session(root_dir=tmp_path)
    )
    return calls, await harness.run("list files")


# ── OpenAI ────────────────────────────────────────────────────────────────────


def openai_stream(*deltas: dict) -> str:
    chunks = [
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": d, "finish_reason": None}],
        }
        for d in deltas
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def openai_call(index: int, arguments: str, **first) -> dict:
    function = {"arguments": arguments, **({"name": first["name"]} if first else {})}
    call = {"index": index, "function": function}
    if first:
        call |= {"id": first["id"], "type": "function"}
    return {"tool_calls": [call]}


async def test_openai_reassembles_streamed_tool_arguments(api, tmp_path):
    from agentbus.harness.providers.openai import OpenAIProvider

    # Only the first delta of each call carries an id; the rest carry an index.
    api.responses = [
        openai_stream(
            openai_call(0, "", id="call_a", name="bash"),
            openai_call(0, '{"command":'),
            openai_call(1, "", id="call_b", name="bash"),
            openai_call(0, '"ls"}'),
            openai_call(1, '{"command":"pwd"}'),
        ),
        openai_stream({"content": "done"}),
    ]
    provider = OpenAIProvider("m", api_key="test", base_url=api.url)
    calls, answer = await run_tool_loop(provider, tmp_path)

    assert [(c.id, c.arguments) for c in calls] == [
        ("call_a", {"command": "ls"}),
        ("call_b", {"command": "pwd"}),
    ]
    assert answer == "done"


async def test_openai_sends_system_prompt_and_omits_unset_options(api, tmp_path):
    from agentbus.harness.providers.openai import OpenAIProvider

    api.responses = [openai_stream({"content": "hi"})]
    provider = OpenAIProvider(
        "m", api_key="test", base_url=api.url, system_prompt=SystemPrompt("Be brief.")
    )
    async for _ in provider.complete([{"role": "user", "content": "hi"}], []):
        pass

    body = api.requests[0]
    assert body["messages"][0] == {"role": "system", "content": "Be brief."}
    assert body.keys() == {"model", "messages", "stream"}


def test_chat_can_build_an_openai_provider(monkeypatch):
    from agentbus.chat._config import ChatConfig
    from agentbus.chat._planner import _make_provider

    provider = _make_provider(ChatConfig(provider="openai", model="m"))
    assert provider.system_prompt is not None


def test_swarm_gives_openai_agents_their_system_prompt():
    from agentbus.chat._config import ChatConfig
    from agentbus.swarm import _make_swarm_provider

    provider = _make_swarm_provider(ChatConfig(provider="openai", model="m"), "You review code.")
    assert provider.system_prompt.render_plain() == "You review code."


# ── Anthropic ─────────────────────────────────────────────────────────────────


def anthropic_stream(*blocks: tuple[dict, list[dict]]) -> str:
    events: list[dict] = [
        {
            "type": "message_start",
            "message": {
                "id": "m",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        }
    ]
    for i, (start, deltas) in enumerate(blocks):
        events.append({"type": "content_block_start", "index": i, "content_block": start})
        events += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        events.append({"type": "content_block_stop", "index": i})
    events.append({"type": "message_stop"})
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


THINKING = (
    {"type": "thinking", "thinking": "", "signature": ""},
    [
        {"type": "thinking_delta", "thinking": "List "},
        {"type": "thinking_delta", "thinking": "first."},
        {"type": "signature_delta", "signature": "sig=="},
    ],
)
REDACTED = ({"type": "redacted_thinking", "data": "opaque"}, [])
TOOL_USE = (
    {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {}},
    [
        {"type": "input_json_delta", "partial_json": '{"command":'},
        {"type": "input_json_delta", "partial_json": '"ls"}'},
    ],
)


def text_block(text: str) -> tuple[dict, list[dict]]:
    return {"type": "text", "text": ""}, [{"type": "text_delta", "text": text}]


async def test_anthropic_omits_unset_options(api):
    from agentbus.harness.providers.anthropic import AnthropicProvider

    api.responses = [anthropic_stream(text_block("hi"))]
    async for _ in AnthropicProvider("m", api_key="test").complete(  # pragma: allowlist secret
        [{"role": "user", "content": "hi"}], []
    ):
        pass

    assert api.requests[0].keys() == {"model", "messages", "max_tokens", "stream"}


async def test_harness_sends_no_temperature_unless_asked(api, tmp_path):
    from agentbus.harness.providers.anthropic import AnthropicProvider

    api.responses = [anthropic_stream(text_block("hi"))] * 2
    for kwargs in ({}, {"temperature": 0.5}):
        harness = Harness(
            provider=AnthropicProvider("m", api_key="test"),
            tool_executor=lambda call: None,
            session=Session(root_dir=tmp_path),
            **kwargs,
        )
        await harness.run("hi")

    assert "temperature" not in api.requests[0]
    assert api.requests[1]["temperature"] == 0.5


async def test_anthropic_returns_thinking_blocks_unmodified_during_tool_use(api, tmp_path):
    from agentbus.harness.providers.anthropic import AnthropicProvider

    api.responses = [
        anthropic_stream(THINKING, REDACTED, text_block("Looking."), TOOL_USE),
        anthropic_stream(text_block("done")),
        anthropic_stream(text_block("bye")),
    ]
    provider = AnthropicProvider("m", api_key="test")
    session = Session(root_dir=tmp_path)
    calls = []

    async def execute(call):
        calls.append(call)
        return ToolResult(tool_call_id=call.id, output="file.txt")

    harness = Harness(provider=provider, tool_executor=execute, tools=TOOLS, session=session)
    assert await harness.run("list files") == "done"
    assert calls[0].arguments == {"command": "ls"}
    assert api.requests[1]["messages"][1]["content"] == [
        {"type": "thinking", "thinking": "List first.", "signature": "sig=="},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "text", "text": "Looking."},
        {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": "ls"}},
    ]

    # Once the turn is over the thinking is dropped, including after a reload.
    harness.session = Session.load(session.session_id, root_dir=tmp_path)
    await harness.run("thanks")
    sent = [b["type"] for b in api.requests[2]["messages"][1]["content"]]
    assert sent == ["text", "tool_use"]


# ── Ollama ────────────────────────────────────────────────────────────────────


async def test_ollama_tool_round_trip(api, tmp_path):
    from agentbus.harness.providers.ollama import OllamaProvider

    call = {"function": {"name": "bash", "arguments": {"command": "ls"}}}  # no id
    api.responses = [
        json.dumps({"message": {"role": "assistant", "content": "", "tool_calls": [call, call]}}),
        json.dumps({"message": {"role": "assistant", "content": "done"}}),
    ]
    calls, answer = await run_tool_loop(OllamaProvider("m", base_url=api.url), tmp_path)

    assert [c.arguments for c in calls] == [{"command": "ls"}] * 2
    assert answer == "done"
    first, second = api.requests
    assert first["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": "Run a command",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    assert "temperature" not in first["options"]
    _, assistant, result, _ = second["messages"]
    assert assistant["tool_calls"][0]["function"]["arguments"] == {"command": "ls"}
    assert (result["role"], result["tool_name"]) == ("tool", "bash")
