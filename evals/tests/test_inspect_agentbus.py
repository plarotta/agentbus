import asyncio

import pytest
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import read_eval_log
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model import init_active_model
from inspect_ai.scorer import includes
from inspect_ai.solver import Solver
from inspect_ai.tool import tool
from omega_eval.importers import import_inspect_log
from omega_eval.inspect_agentbus import InspectProvider, agentbus_agent
from omega_eval.pricing import Price

from agentbus.harness.providers import ToolSchema


@pytest.fixture(autouse=True)
def offline_token_count(monkeypatch):
    # mockllm counts tokens with tiktoken, which downloads its vocabulary on first use.
    monkeypatch.setattr(
        "inspect_ai.model._model.count_text_tokens", lambda text: len(text) // 4 + 1
    )


@tool
def add():
    async def execute(a: int, b: int):
        """Add two numbers.

        Args:
            a: First number.
            b: Second number.
        """
        return a + b

    return execute


@tool
def boom():
    async def execute(x: str):
        """Always fails.

        Args:
            x: Anything.
        """
        raise RuntimeError("kaboom")

    return execute


def run(tmp_path, outputs, target="5", **agent_kwargs):
    """Run one sample through the agent with scripted mock outputs; return the log, and the
    inputs each model call saw."""
    seen = []

    def script(input, tools, tool_choice, config):
        seen.append((input, tools))
        return outputs[len(seen) - 1]

    task = Task(
        dataset=[Sample(input="What is 2+3?", target=target, id="q1")],
        solver=_agent_solver(**agent_kwargs),
        scorer=includes(),
    )
    [log] = eval(
        task,
        model=get_model("mockllm/model", custom_outputs=script),
        log_dir=str(tmp_path),
        display="none",
    )
    assert log.status == "success", log.error
    return log, seen


def _agent_solver(**kwargs) -> Solver:
    from inspect_ai.agent import as_solver

    return as_solver(agentbus_agent(**kwargs))


def text(s):
    return ModelOutput.from_content(model="mockllm/model", content=s)


def test_plain_answer_scores_and_records_usage(tmp_path):
    log, seen = run(tmp_path, [text("The answer is 5.")])
    sample = log.samples[0]
    assert sample.scores["includes"].value == "C"
    assert sample.messages[-1].text == "The answer is 5."
    assert "mockllm/model" in sample.model_usage
    # AgentBus's own system prompt and the question were what the model saw.
    first = seen[0][0]
    assert first[0].role == "system" and "helpful AI assistant" in first[0].text
    assert first[-1].text == "What is 2+3?"


def test_tool_round_trip(tmp_path):
    call = ModelOutput.for_tool_call("mockllm/model", "add", {"a": 2, "b": 3}, tool_call_id="c1")
    log, seen = run(tmp_path, [call, text("2+3 = 5")], tools=[add()])
    assert log.samples[0].scores["includes"].value == "C"
    assert [t.name for t in seen[0][1]] == ["add"]
    second = seen[1][0]
    assistant = next(m for m in second if isinstance(m, ChatMessageAssistant))
    assert assistant.tool_calls[0].function == "add"
    result = next(m for m in second if isinstance(m, ChatMessageTool))
    assert result.text == "5" and result.tool_call_id == "c1" and result.function == "add"


def test_tool_exception_reaches_model_and_run_finishes(tmp_path):
    call = ModelOutput.for_tool_call("mockllm/model", "boom", {"x": "y"}, tool_call_id="c1")
    log, seen = run(tmp_path, [call, text("it failed 5")], tools=[boom()])
    result = next(m for m in seen[1][0] if isinstance(m, ChatMessageTool))
    assert "kaboom" in result.text
    assert log.samples[0].scores["includes"].value == "C"


def test_provider_conversion_and_chunks():
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "thinking"}],
            "tool_calls": [{"id": "c1", "name": "add", "arguments": {"a": 1, "b": 2}}],
        },
        {"role": "tool_result", "content": "3", "tool_call_id": "c1"},
    ]
    user, assistant, result = InspectProvider.to_inspect_messages(messages)
    assert isinstance(user, ChatMessageUser) and user.text == "hi"
    assert assistant.text == "thinking"
    assert assistant.tool_calls[0].function == "add"
    assert assistant.tool_calls[0].arguments == {"a": 1, "b": 2}
    assert result.tool_call_id == "c1" and result.function == "add" and result.text == "3"

    schema = ToolSchema(
        name="add",
        description="Add.",
        input_schema={
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "required": ["a"],
        },
    )
    info = InspectProvider.to_tool_info(schema)
    assert info.name == "add" and info.parameters.required == ["a"]
    assert InspectProvider(context_window=10).context_window == 10
    assert InspectProvider().count_tokens([{"content": "x" * 40}]) == 10


def test_provider_yields_text_then_tool_calls():
    output = ModelOutput.for_tool_call(
        "mockllm/model", "add", {"a": 1, "b": 2}, tool_call_id="c9", content="calling"
    )
    seen = {}

    def script(input, tools, tool_choice, config):
        seen["config"] = config
        seen["input"] = input
        return output

    async def collect():
        model = get_model("mockllm/model", custom_outputs=script)
        init_active_model(model, model.config)
        provider = InspectProvider(system_prompt="sys")
        messages = [{"role": "user", "content": "q"}]
        return [c async for c in provider.complete(messages, [], temperature=0.0, stop=["END"])]

    chunks = asyncio.run(collect())
    assert [c.text for c in chunks] == ["calling", None]
    assert (chunks[1].tool_call_id, chunks[1].tool_name, chunks[1].tool_arguments) == (
        "c9",
        "add",
        {"a": 1, "b": 2},
    )
    assert seen["input"][0].text == "sys"
    assert seen["config"].temperature == 0.0 and seen["config"].stop_seqs == ["END"]
    assert seen["config"].max_tokens is None


def test_import_inspect_log_gives_attempts(tmp_path):
    run(tmp_path, [text("The answer is 5.")])
    [path] = tmp_path.glob("*.eval")
    log = read_eval_log(str(path))
    assert log.eval.model == "mockllm/model"
    attempts = import_inspect_log(
        path,
        arm="agentbus",
        harness="agentbus-chat",
        run_set="screening",
        prices={"mockllm/model": Price(1.0, 2.0)},
    )
    [a] = attempts
    assert (a.arm, a.harness, a.run_set, a.passed, a.task_id) == (
        "agentbus",
        "agentbus-chat",
        "screening",
        True,
        "q1",
    )
    assert a.cost_usd is not None
    usage = log.samples[0].model_usage["mockllm/model"]
    assert a.input_tokens == usage.input_tokens
