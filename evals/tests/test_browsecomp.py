import asyncio
import json

import pytest
from inspect_ai import eval as inspect_eval
from inspect_ai.agent import react
from inspect_ai.model import ModelOutput, ModelUsage, get_model
from omega_eval.browsecomp import (
    GRADER_TEMPLATE,
    QUERY_TEMPLATE_NO_GET_DOCUMENT,
    bm25_search,
    browsecomp_plus,
    create_judge_prompt,
    load_samples,
    parse_judge_response,
)


@pytest.fixture
def data_path(tmp_path):
    rows = [
        {"query_id": "7", "query": "Who wrote X?", "answer": "Alice"},
        {"query_id": "9", "query": "Where is Y?", "answer": "Paris"},
    ]
    path = tmp_path / "queries.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


class FakeSearcher:
    def __init__(self):
        self.calls = []

    def search(self, query, k):
        self.calls.append((query, k))
        docs = [
            {"docid": "d1", "score": 2.5, "text": "a b c d e f"},
            {"docid": "d2", "score": None, "text": "short"},
            {"docid": "d3", "score": 1.0, "text": "x"},
        ]
        return docs[:k]


class FakeTokenizer:
    """One token per whitespace-separated word."""

    def encode(self, text, add_special_tokens=False):
        return text.split()

    def decode(self, tokens, skip_special_tokens=True):
        return " ".join(tokens)


def test_load_samples(data_path):
    samples = load_samples(data_path)
    assert [s.id for s in samples] == ["7", "9"]
    assert samples[0].input == QUERY_TEMPLATE_NO_GET_DOCUMENT.format(Question="Who wrote X?")
    assert "Question: Who wrote X?" in samples[0].input
    assert samples[0].target == "Alice"
    assert samples[0].metadata == {"question": "Who wrote X?"}


def test_load_samples_limit_and_ids(data_path):
    assert [s.id for s in load_samples(data_path, limit=1)] == ["7"]
    assert [s.id for s in load_samples(data_path, ids=["9"])] == ["9"]


def test_bm25_search_shape_k_and_truncation():
    searcher = FakeSearcher()
    search = bm25_search(k=2, snippet_max_tokens=3, searcher=searcher, tokenizer=FakeTokenizer())
    out = json.loads(asyncio.run(search("hello")))
    assert searcher.calls == [("hello", 2)]
    assert out == [
        {"docid": "d1", "score": 2.5, "snippet": "a b c"},
        {"docid": "d2", "snippet": "short"},
    ]


def test_judge_prompt_matches_template():
    prompt = create_judge_prompt("Q?", "R", "A")
    assert prompt == GRADER_TEMPLATE.format(question="Q?", response="R", correct_answer="A")
    assert "[question]: Q?" in prompt and "[correct_answer]: A" in prompt


@pytest.mark.parametrize(
    "reply, correct, confidence, error",
    [
        (
            "**extracted_final_answer:** Alice\n**reasoning:** matches\n**correct:** yes\n"
            "**confidence:** 85%",
            True,
            85.0,
            False,
        ),
        (
            "**extracted_final_answer**: Bob\n**reasoning**: differs\n**correct**: no\n"
            "**confidence**: 70.5",
            False,
            70.5,
            False,
        ),
        (
            "extracted_final_answer: Alice\nreasoning: ok\ncorrect: Yes\nconfidence: 250%",
            True,
            100,
            False,
        ),
        ("extracted_final_answer: None\nreasoning: none given\ncorrect: no", False, None, False),
        ("I cannot decide.\nconfidence: 40%", None, 40.0, True),
        ("", None, None, True),
    ],
)
def test_parse_judge_response(reply, correct, confidence, error):
    parsed = parse_judge_response(reply)
    assert parsed["correct"] is correct
    assert parsed["confidence"] == confidence
    assert parsed["parse_error"] is error


def _mock(text):
    # Explicit usage stops mockllm estimating tokens with tiktoken, which downloads a vocabulary.
    output = ModelOutput.from_content("mockllm/model", text)
    output.usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    return get_model("mockllm/model", custom_outputs=[output])


def _run(data_path, tmp_path, judge_reply):
    agent = react(
        tools=[bm25_search(searcher=FakeSearcher(), tokenizer=FakeTokenizer())], submit=False
    )
    task = browsecomp_plus(str(data_path), limit=1, judge_model=_mock(judge_reply), solver=agent)
    (log,) = inspect_eval(
        task, model=_mock("Exact Answer: Alice"), display="none", log_dir=str(tmp_path / "logs")
    )
    assert log.status == "success"
    return log


def test_task_scores_correct(data_path, tmp_path):
    log = _run(
        data_path,
        tmp_path,
        "extracted_final_answer: Alice\nreasoning: same\ncorrect: yes\nconfidence: 90",
    )
    score = log.samples[0].scores["browsecomp_judge"]
    assert score.value == "C"
    assert score.metadata == {"confidence": 90.0, "parse_error": False}
    assert score.answer == log.samples[0].output.completion


def test_task_scores_incorrect(data_path, tmp_path):
    log = _run(
        data_path,
        tmp_path,
        "extracted_final_answer: Bob\nreasoning: differs\ncorrect: no\nconfidence: 90",
    )
    assert log.samples[0].scores["browsecomp_judge"].value == "I"


def test_task_parse_error_scores_incorrect(data_path, tmp_path):
    log = _run(data_path, tmp_path, "no verdict here")
    score = log.samples[0].scores["browsecomp_judge"]
    assert score.value == "I"
    assert score.metadata["parse_error"] is True


def test_unknown_agent_rejected(data_path):
    with pytest.raises(ValueError, match="unknown agent"):
        browsecomp_plus(str(data_path), agent="bogus")
