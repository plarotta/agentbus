"""BrowseComp-Plus as an Inspect AI task: queries, BM25 search tool and LLM judge.

The prompt templates, search-tool behaviour and judge parsing are ported from
texttron/browsecomp-plus, commit 0469490, MIT licence (the upstream paths are cited next to each
port). Upstream ran pyserini BM25 behind an MCP server and judged with the OpenAI Responses API;
here the same pieces are an Inspect `@tool` and `@scorer`.

Optional dependencies for a real run (not needed for the tests, which inject fakes):
`pip install pyserini transformers` plus a Java runtime for pyserini's Lucene.
"""

import json
import re
from pathlib import Path
from typing import Any

from inspect_ai import Task, task
from inspect_ai.agent import react
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import GenerateConfig, Model, get_model
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Target, accuracy, scorer, stderr
from inspect_ai.solver import Solver, TaskState
from inspect_ai.tool import Tool, tool

# Copied verbatim from search_agent/prompts.py (QUERY_TEMPLATE_NO_GET_DOCUMENT, lines 12-21).
QUERY_TEMPLATE_NO_GET_DOCUMENT = """
You are a deep research agent. You need to answer the given question by interacting with a search engine, using the search tool provided. Please perform reasoning and use the tool step by step, in an interleaved manner. You may use the search tool multiple times.

Question: {Question}

Your response should be in the following format:
Explanation: {{your explanation for your final answer. For this explanation section only, you should cite your evidence documents inline by enclosing their docids in square brackets [] at the end of sentences. For example, [20].}}
Exact Answer: {{your succinct, final answer}}
Confidence: {{your confidence score between 0% and 100% for your answer}}
""".strip()

# Copied verbatim from search_agent/prompts.py (GRADER_TEMPLATE, lines 46-67).
GRADER_TEMPLATE = """
Judge whether the following [response] to [question] is correct or not based on the precise and unambiguous [correct_answer] below.

[question]: {question}

[response]: {response}

Your judgement must be in the format and criteria specified below:

extracted_final_answer: The final exact answer extracted from the [response]. Put the extracted answer as 'None' if there is no exact, final answer to extract from the response.

[correct_answer]: {correct_answer}

reasoning: Explain why the extracted_final_answer is correct or incorrect based on [correct_answer], focusing only on if there are meaningful differences between [correct_answer] and the extracted_final_answer. Do not comment on any background to the problem, do not attempt to solve the problem, do not argue for any answer different than [correct_answer], focus only on whether the answers match.

correct: Answer 'yes' if extracted_final_answer matches the [correct_answer] given above, or is within a small margin of error for numerical problems. Answer 'no' otherwise, i.e. if there if there is any inconsistency, ambiguity, non-equivalency, or if the extracted answer is incorrect.


confidence: The extracted confidence score between 0|\\%| and 100|\\%| from [response]. Put 100 if there is no confidence score available.
""".strip()

TOKENIZER_NAME = "Qwen/Qwen3-0.6B"  # searcher/tools.py line 15
JUDGE_MAX_TOKENS = 1024  # scripts_evaluation/evaluate_with_openai.py --max_output_tokens default


def load_samples(
    path: str | Path, limit: int | None = None, ids: list[str] | None = None
) -> list[Sample]:
    """Read the decrypted query JSONL (scripts_build_index/decrypt_dataset.py output; fields
    `query_id`, `query`, `answer`, as in evaluate_with_openai.py::load_ground_truth)."""
    wanted = {str(i) for i in ids} if ids is not None else None
    samples = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        qid = str(obj["query_id"])
        if wanted is not None and qid not in wanted:
            continue
        samples.append(
            Sample(
                id=qid,
                input=QUERY_TEMPLATE_NO_GET_DOCUMENT.format(Question=obj["query"]),
                target=obj["answer"],
                metadata={"question": obj["query"]},
            )
        )
        if limit is not None and len(samples) >= limit:
            break
    return samples


class _LuceneBM25:
    """The searcher half of searcher/searchers/bm25_searcher.py::BM25Searcher (lines 22-52)."""

    def __init__(self, index_path: str):
        try:
            from pyserini.search.lucene import LuceneSearcher
        except ImportError as e:
            raise ImportError(
                "bm25_search needs pyserini (and a Java runtime): pip install pyserini"
            ) from e
        self._searcher = LuceneSearcher(index_path)

    def search(self, query: str, k: int) -> list[dict[str, Any]]:
        results = []
        for hit in self._searcher.search(query, k):
            raw = json.loads(hit.lucene_document.get("raw"))
            results.append({"docid": hit.docid, "score": hit.score, "text": raw["contents"]})
        return results


def _load_tokenizer() -> Any:
    try:
        from transformers import AutoTokenizer
    except ImportError as e:
        raise ImportError(
            "bm25_search needs transformers for snippet truncation: pip install transformers"
        ) from e
    return AutoTokenizer.from_pretrained(TOKENIZER_NAME)


@tool(name="search")
def bm25_search(
    index_path: str | None = None,
    k: int = 5,
    snippet_max_tokens: int = 512,
    searcher: Any = None,
    tokenizer: Any = None,
) -> Tool:
    """Search tool over a BM25 index, mirroring searcher/tools.py::register_tools.

    `searcher` (`.search(query, k) -> [{"docid", "score", "text"}]`) and `tokenizer`
    (`.encode(text, add_special_tokens=False)`, `.decode(tokens, skip_special_tokens=True)`)
    default to the real pyserini and Qwen3-0.6B ones; pass fakes in tests.
    """
    if searcher is None:
        searcher = _LuceneBM25(str(index_path))
    if tokenizer is None and snippet_max_tokens > 0:
        tokenizer = _load_tokenizer()

    async def execute(query: str) -> str:
        # Description is searcher/searchers/base.py::search_description(k), set below.
        candidates = searcher.search(query, k)
        results = []
        for cand in candidates:
            text = cand["text"]
            if tokenizer is not None:
                tokens = tokenizer.encode(text, add_special_tokens=False)
                if len(tokens) > snippet_max_tokens:
                    text = tokenizer.decode(tokens[:snippet_max_tokens], skip_special_tokens=True)
            if cand.get("score") is None:
                results.append({"docid": cand["docid"], "snippet": text})
            else:
                results.append({"docid": cand["docid"], "score": cand["score"], "snippet": text})
        return json.dumps(results)

    execute.__doc__ = (
        f"Perform a search on a knowledge source. Returns top-{k} hits with docid, score, and "
        "snippet. The snippet contains the document's contents (may be truncated based on token "
        "limits).\n\nArgs:\n    query: Search query string\n"
    )
    return execute


def create_judge_prompt(question: str, response: str, correct_answer: str) -> str:
    """scripts_evaluation/evaluate_with_openai.py lines 33-36."""
    return GRADER_TEMPLATE.format(
        question=question, response=response, correct_answer=correct_answer
    )


def _first(patterns: list[str], text: str, flags: int) -> re.Match[str] | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags)
        if match:
            return match
    return None


def parse_judge_response(judge_response: str) -> dict[str, Any]:
    """Port of evaluate_with_openai.py::parse_judge_response (lines 63-151): the same regexes,
    tried in the same order (bold `**x:**`, bold `**x**:`, plain `x:`)."""
    result: dict[str, Any] = {
        "extracted_final_answer": None,
        "reasoning": None,
        "correct": None,
        "confidence": None,
        "parse_error": False,
    }
    if not judge_response:
        result["parse_error"] = True
        return result

    ic = re.IGNORECASE
    answer = _first(
        [
            r"\*\*extracted_final_answer:\*\*\s*(.*?)(?=\n|$)",
            r"\*\*extracted_final_answer\*\*:\s*(.*?)(?=\n|$)",
            r"extracted_final_answer:\s*(.*?)(?=\n|$)",
        ],
        judge_response,
        ic | re.DOTALL,
    )
    if answer:
        result["extracted_final_answer"] = answer.group(1).strip()

    reasoning = _first(
        [
            r"\*\*reasoning:\*\*\s*(.*?)(?=\n\*\*correct:\*\*|\n\*\*correct\*\*:|\ncorrect:|$)",
            r"\*\*reasoning\*\*:\s*(.*?)(?=\n\*\*correct:\*\*|\n\*\*correct\*\*:|\ncorrect:|$)",
            r"reasoning:\s*(.*?)(?=\ncorrect:|$)",
        ],
        judge_response,
        ic | re.DOTALL,
    )
    if reasoning:
        result["reasoning"] = reasoning.group(1).strip()

    correct = _first(
        [r"\*\*correct:\*\*\s*(yes|no)", r"\*\*correct\*\*:\s*(yes|no)", r"correct:\s*(yes|no)"],
        judge_response,
        ic,
    )
    if correct:
        result["correct"] = correct.group(1).lower() == "yes"

    confidence = _first(
        [
            r"\*\*confidence:\*\*\s*(\d+(?:\.\d+)?)\s*%?",
            r"\*\*confidence\*\*:\s*(\d+(?:\.\d+)?)\s*%?",
            r"confidence:\s*(\d+(?:\.\d+)?)\s*%?",
        ],
        judge_response,
        ic,
    )
    if confidence:
        result["confidence"] = min(float(confidence.group(1)), 100)

    if result["correct"] is None:
        result["parse_error"] = True
    return result


@scorer(metrics=[accuracy(), stderr()])
def browsecomp_judge(judge_model: str | Model = "openai/gpt-4.1"):
    """LLM judge as in evaluate_with_openai.py: gpt-4.1, max 1024 output tokens, and no
    temperature or system prompt set upstream, so none is set here."""

    async def score(state: TaskState, target: Target) -> Score:
        model = get_model(judge_model, config=GenerateConfig(max_tokens=JUDGE_MAX_TOKENS))
        question = state.metadata["question"]
        completion = state.output.completion
        prompt = create_judge_prompt(question, completion, target.text)
        reply = (await model.generate(prompt)).completion
        parsed = parse_judge_response(reply)
        return Score(
            value=CORRECT if parsed["correct"] else INCORRECT,
            answer=completion,
            explanation=reply,
            metadata={
                "confidence": parsed["confidence"],
                "parse_error": parsed["parse_error"],
            },
        )

    return score


@task
def browsecomp_plus(
    data_path: str,
    index_path: str | None = None,
    limit: int | None = None,
    judge_model: str | Model = "openai/gpt-4.1",
    solver: Solver | None = None,
    message_limit: int | None = None,
    agent: str = "react",
) -> Task:
    """BrowseComp-Plus with a BM25 `search` tool (top-5, 512-token snippets).

    `agent` picks the system under test when no `solver` is given: "react" (Inspect's own tool
    loop) or "agentbus" (AgentBus's chat graph as it is today). Either gets the search tool.
    `solver` may be any Inspect solver or agent; it replaces both and must bring its own search
    tool. `message_limit` is None because the paper does not report a step or turn limit.
    """
    if solver is None:
        if agent == "agentbus":
            from omega_eval.inspect_agentbus import agentbus_agent

            solver = agentbus_agent(tools=[bm25_search(index_path)])
        elif agent == "react":
            solver = react(tools=[bm25_search(index_path)], submit=False)
        else:
            raise ValueError(f"unknown agent {agent!r}; expected 'react' or 'agentbus'")
    return Task(
        dataset=MemoryDataset(load_samples(data_path, limit=limit)),
        solver=solver,
        scorer=browsecomp_judge(judge_model),
        message_limit=message_limit,
    )
