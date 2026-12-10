"""Scripted stand-ins for the model, so the live harness can be tested for free.

`offline_model_guard` does two things at once:

1. replaces `app.services.llm_service.get_llm` - the one door every agent, the
   summary writer and the single-model baseline go through - with a scripted
   client, and
2. makes every real `ChatOpenAI` call raise, so a code path that reaches a
   model some other way fails loudly instead of spending money.

Nothing in this module can produce network traffic.
"""
import json
import re
from contextlib import ExitStack, contextmanager
from typing import Callable, Iterator
from unittest.mock import patch

_CATEGORY = re.compile(r"must be exactly: ([A-Z]+)")
_BRANCH = re.compile(r"Branch: eval/([\w.-]+) ->")


class StubResponse:
    """Shaped like a LangChain AIMessage, including the usage Span reads."""

    def __init__(self, content: str, tokens_in: int = 0, tokens_out: int = 0, cost: float | None = None):
        self.content = content
        self.usage_metadata = {"input_tokens": tokens_in, "output_tokens": tokens_out}
        self.response_metadata = {"cost": cost} if cost is not None else {}


def prompt_kind(messages: list[dict]) -> tuple[str, str | None]:
    """Which call this is: ("summary"|"single"|"agent", category)."""
    text = "\n".join(str(m.get("content", "")) for m in messages)
    if "executive summary" in text:
        return "summary", None
    if "SINGLE-PASS REVIEW" in text:
        return "single", None
    match = _CATEGORY.search(text)
    return "agent", match.group(1) if match else None


# (kind, category, full prompt text) -> response content
Responder = Callable[[str, "str | None", str], str]


class ScriptedLLM:
    """Answers each call with whatever the responder returns, and counts them."""

    def __init__(self, responder: Responder, cost_per_call: float | None = None):
        self.responder = responder
        self.cost_per_call = cost_per_call
        self.calls: list[tuple[str, str | None]] = []

    async def ainvoke(self, messages, **_kwargs):
        kind, category = prompt_kind(messages)
        self.calls.append((kind, category))
        text = "\n".join(str(m.get("content", "")) for m in messages)
        content = self.responder(kind, category, text)
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        return StubResponse(content, tokens_in=prompt_chars // 4, tokens_out=len(content) // 4, cost=self.cost_per_call)


def _labelled_finding(label) -> dict:
    return {
        "file": label.file,
        "line": None,
        "severity": label.min_severity,
        "category": label.category,
        "issue": f"Labelled {label.category.lower()} finding in {label.file}: {label.why or 'see the fixture label'}.",
        "suggestion": "Apply the fix the fixture label describes.",
    }


def oracle_responder(case) -> Responder:
    """A model that returns exactly the case's required labels at minimum severity.

    If the gate does not reach the labelled verdict from these findings, the
    label is unreachable - that is what the label_consistency scorer checks.
    """

    def respond(kind: str, category: str | None, _text: str = "") -> str:
        if kind == "summary":
            return "Stub summary.\n- see findings\nRecommendation: review by hand."
        labels = case.required_findings
        if kind == "agent":
            labels = [label for label in labels if label.category == category]
        return json.dumps([_labelled_finding(label) for label in labels])

    return respond


def all_cases_oracle(kind: str, category: str | None, text: str) -> str:
    """The oracle for whichever fixture the prompt is about.

    The fixture is recognised from the branch name in the review context
    (`eval/<case id>`), which both live modes put in every prompt.
    """
    from app.eval.fixtures import case_by_id

    if kind == "summary":
        return "Stub summary."
    match = _BRANCH.search(text)
    if not match:
        return "[]"
    return oracle_responder(case_by_id(match.group(1)))(kind, category, text)


def empty_responder(kind: str, _category: str | None, _text: str = "") -> str:
    """A model that never finds anything."""
    return "Stub summary." if kind == "summary" else "[]"


def broken_responder(kind: str, _category: str | None, _text: str = "") -> str:
    """A model whose agent output never parses."""
    return "Stub summary." if kind == "summary" else "I cannot review this."


class ModelCallBlocked(RuntimeError):
    """A real model client was reached while the offline guard was active."""


def _blocked(*_args, **_kwargs):
    raise ModelCallBlocked("an offline eval path tried to call a real model")


async def _blocked_async(*_args, **_kwargs):
    raise ModelCallBlocked("an offline eval path tried to call a real model")


@contextmanager
def offline_model_guard(responder: Responder, cost_per_call: float | None = None) -> Iterator[ScriptedLLM]:
    """Route every model call to a ScriptedLLM, and forbid real ones."""
    from langchain_openai import ChatOpenAI

    llm = ScriptedLLM(responder, cost_per_call=cost_per_call)
    with ExitStack() as stack:
        stack.enter_context(patch("app.services.llm_service.get_llm", return_value=llm))
        for name in ("invoke", "stream", "batch", "generate"):
            stack.enter_context(patch.object(ChatOpenAI, name, _blocked))
        for name in ("ainvoke", "astream", "abatch", "agenerate"):
            stack.enter_context(patch.object(ChatOpenAI, name, _blocked_async))
        yield llm
