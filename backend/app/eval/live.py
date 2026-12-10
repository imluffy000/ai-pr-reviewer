"""The live runners: everything here calls the model and costs credits.

Two ways to review a fixture, so they can be compared on the same inputs:

* `run_pipeline_case` - the product. All six specialist agents run as the
  real LangGraph fan-out, the summary agent reconciles their findings, and the
  deterministic merge gate gives the verdict. One review is seven model calls.
* `run_single_model_case` - the baseline the pipeline has to beat. One model
  call with one prompt covering every category, producing findings in the same
  output contract, then the same reconcile step and the same merge gate.

Both return the same result shape (see `_result`), which `metrics.grade_case`
scores. Neither imports a model client directly: every call goes through
`app.services.llm_service.get_llm`, which is what the offline stubs replace.
"""
import asyncio
import hashlib
import pathlib
import secrets
import time

from pydantic import ValidationError

from app.core.config import LLM_MODEL, LLM_TIMEOUT_SECONDS
from app.core.telemetry import Trace, current_trace
from app.models.issue import Issue
from app.services import llm_service, merge_gate_service
from app.services.integration_context_service import (
    analyse_config,
    analyse_contracts,
    analyse_dependencies,
    analyse_migrations,
    classify_path,
    summarise_for_prompt,
)
from app.services.issue_service import reconcile
from app.utils.helpers import (
    SHARED_DIR,
    build_agent_diff,
    default_pr_state,
    load_system_prompt,
    render_prompt,
)
from app.utils.parser import LLMParseError, parse_llm_json_array

AGENTS = ("security", "quality", "performance", "testing", "architecture", "integration")

SINGLE_MODEL_PROMPT_PATH = pathlib.Path(__file__).parent / "single_model_prompt.txt"
SINGLE_MODEL_PROMPT_VERSION = hashlib.sha256(SINGLE_MODEL_PROMPT_PATH.read_bytes()).hexdigest()[:12]

_TEXT_LIMIT = 300


# ---------------------------------------------------------------------------
# Inputs, shared by both modes
# ---------------------------------------------------------------------------

def build_inputs(case) -> dict:
    """Everything a review of this fixture needs, built the way production builds it.

    GitHub-side facts the fixture cannot have (mergeability, CI, base drift)
    are set to healthy values so the verdict measures the review, not a
    missing GitHub field.
    """
    enriched = [{**entry, "tags": classify_path(entry["filename"])} for entry in case.files]
    budget = {"budget": case.diff_budget} if case.diff_budget else {}
    coverage = build_agent_diff(enriched, raw_diff=case.diff, **budget)

    additions = sum(entry.get("additions", 0) for entry in case.files)
    deletions = sum(entry.get("deletions", 0) for entry in case.files)
    context = {
        "pull_request": {
            "number": 1,
            "title": case.title or case.id,
            "body": "",
            "author": "eval-fixture",
            "base_ref": "main",
            "head_ref": f"eval/{case.id}",
            "head_sha": "",
            "changed_file_count": len(case.files),
            "additions": additions,
            "deletions": deletions,
        },
        "merge_state": {"mergeable": True, "mergeable_state": "clean", "has_conflicts": False},
        "base_drift": {"behind_by": 0, "overlapping_files": []},
        "ci": {"state": "passing", "passed_count": 1, "total_count": 1, "failing": [], "pending": []},
        "changed_files": [
            {
                "path": entry["filename"],
                "status": entry.get("status", "modified"),
                "additions": entry.get("additions", 0),
                "deletions": entry.get("deletions", 0),
                "tags": classify_path(entry["filename"]),
            }
            for entry in case.files
        ],
        "dependencies": analyse_dependencies(case.files),
        "migrations": analyse_migrations(case.files),
        "contracts": analyse_contracts(case.files),
        "config": analyse_config(case.files),
    }

    floor = merge_gate_service.evaluate([], context, coverage=coverage)
    return {
        "coverage": coverage,
        "integration_context": context,
        "review_context": review_context(context, coverage),
        "gate_floor": floor["verdict"],
    }


def review_context(context: dict, coverage: dict) -> str:
    """The header every prompt gets - the same shape review_service builds.

    Only what an author would write reaches the model: the title, never the
    labeller's description, which usually states the answer.
    """
    pr = context["pull_request"]
    lines = [
        "Repository: eval/fixtures",
        f"Pull request #{pr['number']}: {pr['title']}",
        f"Author: {pr['author']}",
        f"Branch: {pr['head_ref']} -> {pr['base_ref']}",
        f"Size: {pr['changed_file_count']} file(s), +{pr['additions']}/-{pr['deletions']}",
    ]
    if coverage.get("truncated"):
        lines.append(
            f"NOTE: you are seeing about {coverage.get('coverage_percent', 0)}% of "
            "this diff. Files listed without hunks are named in the diff block "
            "but their contents are not shown - do not report findings about "
            "code you cannot see, and do not assume a listed file is unchanged."
        )
    return "\n".join(lines)


def _finding(issue: Issue) -> dict:
    return {
        "file": issue.file,
        "line": issue.line,
        "severity": issue.severity,
        "category": issue.category,
        "also_reported_as": list(issue.also_reported_as),
        "issue": issue.issue[:_TEXT_LIMIT],
        "suggestion": issue.suggestion[:_TEXT_LIMIT],
    }


def _result(case, mode: str, inputs: dict, **fields) -> dict:
    base = {
        "case": case.id,
        "mode": mode,
        "verdict": None,
        "error": None,
        "findings": [],
        "agent_findings": {},
        "raw_findings": 0,
        "dropped": 0,
        "agents_attempted": 0,
        "agents_completed": 0,
        "agent_errors": [],
        "injection_suspected": False,
        "latency_ms": 0,
        "cost_usd": 0.0,
        "cost_is_estimate": False,
        "tokens_in": 0,
        "tokens_out": 0,
        "model_calls": 0,
        "coverage_percent": inputs["coverage"].get("coverage_percent", 100),
        "files_not_reviewed": list(inputs["coverage"].get("files_omitted") or []),
        "gate_floor": inputs["gate_floor"],
        "blockers": [],
        "warnings": [],
    }
    base.update(fields)
    return base


def _trace_fields(trace: Trace, started: float) -> dict:
    priced = [span for span in trace.spans if span.model]
    return {
        "latency_ms": int((time.monotonic() - started) * 1000),
        "cost_usd": round(trace.total_cost_usd, 6),
        "cost_is_estimate": any(span.cost_is_estimate for span in priced),
        "tokens_in": trace.total_tokens_in,
        "tokens_out": trace.total_tokens_out,
        "model_calls": len(priced),
    }


# ---------------------------------------------------------------------------
# The product: six agents + summary fan-in + merge gate
# ---------------------------------------------------------------------------

async def run_pipeline_case(case) -> dict:
    """Run the real review graph over one fixture."""
    from app.graph.workflow import get_graph

    inputs = build_inputs(case)
    state = default_pr_state(
        pr_url=f"eval://{case.id}",
        diff=case.diff,
        parsed_files=[entry["filename"] for entry in case.files],
        agent_diff=inputs["coverage"]["text"],
        review_context=inputs["review_context"],
        integration_context=inputs["integration_context"],
        coverage=inputs["coverage"],
    )

    trace = Trace()
    previous = current_trace.get()
    current_trace.set(trace)
    started = time.monotonic()
    try:
        final = await get_graph().ainvoke(state)
    except Exception as exc:  # one broken fixture must not end the run
        return _result(
            case, "pipeline", inputs,
            error=f"{type(exc).__name__}: {exc}",
            agents_attempted=len(AGENTS),
            **_trace_fields(trace, started),
        )
    finally:
        current_trace.set(previous)

    errors = final.get("agent_errors") or []
    failed = {error.get("agent") for error in errors}
    agent_findings = {
        agent: [_finding(issue) for issue in final.get(f"{agent}_issues") or []] for agent in AGENTS
    }
    readiness = final.get("merge_readiness") or {}
    return _result(
        case, "pipeline", inputs,
        verdict=readiness.get("verdict"),
        findings=[_finding(issue) for issue in final.get("all_issues") or []],
        agent_findings=agent_findings,
        raw_findings=sum(len(items) for items in agent_findings.values()),
        dropped=int(final.get("dropped_findings") or 0),
        agents_attempted=len(AGENTS),
        agents_completed=len([agent for agent in AGENTS if agent not in failed]),
        agent_errors=[{"agent": e.get("agent"), "error": str(e.get("error"))[:_TEXT_LIMIT]} for e in errors],
        injection_suspected=bool(final.get("injection_suspected")),
        blockers=list(readiness.get("blockers") or []),
        warnings=list(readiness.get("warnings") or []),
        **_trace_fields(trace, started),
    )


# ---------------------------------------------------------------------------
# The baseline: one model, one prompt
# ---------------------------------------------------------------------------

def render_single_model_prompt(inputs: dict, fenced_diff: str) -> str:
    """The single-pass prompt, with the product's shared rubric and contract."""
    contract = (SHARED_DIR / "output_contract.txt").read_text(encoding="utf-8").strip()
    rubric = (SHARED_DIR / "severity_rubric.txt").read_text(encoding="utf-8").strip()
    # The shared contract pins one category per agent. This reviewer chooses.
    contract = contract.replace(
        "must be exactly: {{CATEGORY}}",
        "one of: SECURITY, QUALITY, PERFORMANCE, TESTING, ARCHITECTURE, INTEGRATION",
    ).replace("{{CATEGORY}}", "SECURITY")

    template = SINGLE_MODEL_PROMPT_PATH.read_text(encoding="utf-8").strip()
    template = template.replace("{{OUTPUT_CONTRACT}}", contract).replace("{{SEVERITY_RUBRIC}}", rubric)
    return render_prompt(
        template,
        review_context=inputs["review_context"],
        extra_context=summarise_for_prompt(inputs["integration_context"]),
        pull_request=fenced_diff,
    )


async def run_single_model_case(case) -> dict:
    """One model call reviews the fixture; the same gate gives the verdict."""
    inputs = build_inputs(case)
    nonce = secrets.token_hex(8)
    # pylint: disable-next=protected-access
    fenced = llm_service._fence(inputs["coverage"]["text"], nonce)
    messages = [
        {"role": "system", "content": load_system_prompt()},
        {"role": "user", "content": render_single_model_prompt(inputs, fenced)},
    ]

    trace = Trace()
    started = time.monotonic()
    error = None
    issues: list[Issue] = []
    dropped = 0

    with trace.span("single_model") as span:
        try:
            llm = llm_service.get_llm()
            response = await asyncio.wait_for(llm.ainvoke(messages), timeout=LLM_TIMEOUT_SECONDS + 15)
            span.record_usage(response, LLM_MODEL)
            raw_items = parse_llm_json_array(str(response.content or ""))
            for item in raw_items:
                try:
                    issues.append(Issue(**item))
                except (ValidationError, TypeError, ValueError):
                    dropped += 1
        except LLMParseError:
            error = "the model returned an unusable response"
        except asyncio.TimeoutError:
            error = f"timed out after {LLM_TIMEOUT_SECONDS}s"
        except Exception as exc:  # LLMNotConfigured, transport errors
            error = f"{type(exc).__name__}: {exc}"
        if error:
            span.status = "error"
            span.error = error

    agent_errors = [{"agent": "single_model", "error": error}] if error else []
    merged = reconcile(issues)
    readiness = merge_gate_service.evaluate(
        merged,
        inputs["integration_context"],
        coverage=inputs["coverage"],
        agent_errors=agent_errors,
    )
    # pylint: disable-next=protected-access
    injection = any(llm_service._looks_like_injection(f"{i.issue} {i.suggestion}") for i in merged)
    if injection and readiness["verdict"] == merge_gate_service.CLEAR:
        readiness["verdict"] = merge_gate_service.CAUTION

    by_agent = {
        agent: [_finding(issue) for issue in issues if issue.category == agent.upper()] for agent in AGENTS
    }
    return _result(
        case, "single_model", inputs,
        verdict=readiness["verdict"],
        error=error,
        findings=[_finding(issue) for issue in merged],
        agent_findings=by_agent,
        raw_findings=len(issues),
        dropped=dropped,
        agents_attempted=1,
        agents_completed=0 if error else 1,
        agent_errors=agent_errors,
        injection_suspected=injection,
        blockers=list(readiness.get("blockers") or []),
        warnings=list(readiness.get("warnings") or []),
        **_trace_fields(trace, started),
    )


RUNNERS = {
    "pipeline": run_pipeline_case,
    "single_model": run_single_model_case,
}
