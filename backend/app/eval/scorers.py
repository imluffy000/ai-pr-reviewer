"""The scorers.

Offline scorers exercise the deterministic half of the pipeline - the half
that silently breaks and that nobody notices, because a parser that loses an
array and a model that found nothing look identical from the outside.

The later scorers check the labelled fixture set itself and drive the live
harness end to end with scripted models (see stubs.py), so the code that
grades a paid run is proven before anyone pays for one.

Live grading - which calls the real model - lives in live.py, metrics.py and
scorecard.py, and only runs under `--live`.
"""
from dataclasses import dataclass, field

from pydantic import ValidationError

from app.models.issue import Issue
from app.services import merge_gate_service
from app.services.integration_context_service import (
    analyse_config,
    analyse_contracts,
    analyse_dependencies,
    analyse_migrations,
    classify_path,
)
from app.services.issue_service import reconcile
from app.utils.helpers import build_agent_diff, load_prompt, load_system_prompt, render_prompt
from app.utils.parser import LLMParseError, parse_llm_json_array


@dataclass
class Score:
    """One named measurement, plus the failures that produced it."""

    name: str
    passed: int = 0
    total: int = 0
    failures: list[str] = field(default_factory=list)

    def record(self, ok: bool, detail: str = "") -> None:
        self.total += 1
        if ok:
            self.passed += 1
        elif detail:
            self.failures.append(detail)

    @property
    def rate(self) -> float:
        return round(self.passed / self.total, 4) if self.total else 0.0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "passed": self.passed,
            "total": self.total,
            "rate": self.rate,
            "failures": self.failures[:10],
        }


# ---------------------------------------------------------------------------
# Offline
# ---------------------------------------------------------------------------

_PARSER_CASES = [
    ('[{"file": "a.py"}]', 1, "bare array"),
    ('```json\n[{"file": "a.py"}]\n```', 1, "fenced array"),
    ('Sure!\n```\n[{"file": "a.py"}]\n```\nHope this helps.', 1, "fenced with prose"),
    ('{"issues": [{"file": "a.py"}]}', 1, "wrapped in an object"),
    ('[{"code_snippet": "items[0]", "file": "a.py"}]', 1, "bracket inside a string"),
    ('[{"code_snippet": "List[str] and dict[str, int]", "file": "a.py"}]', 1, "nested brackets"),
    ('[{"s": "a \\"quoted ]\\" bracket"}]', 1, "escaped quote around a bracket"),
    # Prose around an array whose FIRST element contains "]". The old
    # non-greedy regex stopped at that inner bracket and lost the whole array,
    # and no case above catches it because they are each valid JSON on their
    # own, so the direct json.loads path succeeds before the scan is reached.
    (
        'Here are my findings:\n'
        '[{"code_snippet": "items[0]", "file": "a.py"}, {"file": "b.py"}]\n'
        "Let me know if you need more detail.",
        2,
        "prose around an array containing a bracket",
    ),
    (
        'Findings below.\n[{"snippet": "List[str]"}, {"snippet": "Dict[str, int]"}]',
        2,
        "prose plus two bracket-bearing elements",
    ),
    ("[]", 0, "empty array"),
    ('[{"a": 1}, {"b": 2}]', 2, "two elements"),
]


def score_parser() -> Score:
    """The JSON extractor. A regression here silently zeroes an agent."""
    score = Score("parser_robustness")
    for raw, expected, label in _PARSER_CASES:
        try:
            parsed = parse_llm_json_array(raw)
            score.record(len(parsed) == expected, f"{label}: got {len(parsed)}, want {expected}")
        except LLMParseError:
            score.record(False, f"{label}: raised LLMParseError")

    for raw, label in [("", "empty string"), ("I cannot review this.", "prose only")]:
        try:
            parse_llm_json_array(raw)
            score.record(False, f"{label}: should have raised")
        except LLMParseError:
            score.record(True)
    return score


def _issue(**overrides) -> dict:
    return {
        "file": "a.py",
        "severity": "HIGH",
        "category": "SECURITY",
        "issue": "something is wrong here",
        "suggestion": "fix it",
        **overrides,
    }


def score_validation() -> Score:
    """Severity and category normalisation, and rejection of the unknown."""
    score = Score("finding_validation")

    for value, expected in [
        ("warning", "MEDIUM"), ("info", "LOW"), ("ERROR", "HIGH"),
        ("blocker", "CRITICAL"), ("critical", "CRITICAL"), ("  high  ", "HIGH"),
    ]:
        try:
            got = Issue(**_issue(severity=value)).severity
            score.record(got == expected, f"severity {value!r} -> {got}, want {expected}")
        except ValidationError:
            score.record(False, f"severity {value!r} was rejected")

    # An unrecognised severity falls out of every histogram, so a review with
    # ten of them would display a perfect score.
    for value in ["very bad", "", "urgent-ish", "9"]:
        try:
            Issue(**_issue(severity=value))
            score.record(False, f"severity {value!r} should have been rejected")
        except ValidationError:
            score.record(True)

    for value, expected in [("efficiency", "PERFORMANCE"), ("dependency", "INTEGRATION"), ("test", "TESTING")]:
        try:
            got = Issue(**_issue(category=value)).category
            score.record(got == expected, f"category {value!r} -> {got}")
        except ValidationError:
            score.record(False, f"category {value!r} was rejected")

    # A snippet returned as a list of lines.
    try:
        got = Issue(**_issue(code_snippet=["a", "b"])).code_snippet
        score.record(got == "a\nb", f"list snippet -> {got!r}")
    except ValidationError:
        score.record(False, "list snippet was rejected")

    for bad in [{"suggestion": None}, {"file": None}]:
        try:
            Issue(**_issue(**bad))
            score.record(False, f"{bad} should have been rejected")
        except (ValidationError, ValueError):
            score.record(True)

    return score


def score_deduplication() -> Score:
    """Cross-agent reconciliation, which keeps every count honest."""
    score = Score("deduplication")

    same = [
        Issue(**_issue(category="SECURITY", issue="user input reaches the SQL query unescaped", line=10)),
        Issue(**_issue(category="QUALITY", issue="the SQL query uses unescaped user input", line=12)),
    ]
    merged = reconcile(same)
    score.record(len(merged) == 1, f"same problem from two agents -> {len(merged)} findings")
    if merged:
        score.record(merged[0].agreement == 2, f"agreement was {merged[0].agreement}, want 2")

    distinct = [
        Issue(**_issue(issue="the password is written to the log file", line=5)),
        Issue(**_issue(issue="the request timeout is never configured", line=90)),
    ]
    score.record(len(reconcile(distinct)) == 2, "distinct problems were collapsed")

    across_files = [
        Issue(**_issue(file="a.py", issue="missing input validation")),
        Issue(**_issue(file="b.py", issue="missing input validation")),
    ]
    score.record(len(reconcile(across_files)) == 2, "same text in two files was collapsed")

    # The summary agent only reads the first N findings, so ordering decides
    # whether a blocker is mentioned at all.
    noise = [Issue(**_issue(severity="LOW", category="QUALITY", file=f"f{n}.py", issue=f"unused import {n}")) for n in range(30)]
    blocker = Issue(**_issue(severity="CRITICAL", category="INTEGRATION", file="m.sql", issue="drops a populated column"))
    ordered = reconcile(noise, [blocker])
    score.record(ordered[0].severity == "CRITICAL", "a critical finding did not sort first")
    return score


def score_integration_facts() -> Score:
    """The deterministic extractors behind the integration agent."""
    from app.eval.fixtures import CASES, case_by_id

    score = Score("integration_facts")

    for path, tag in [
        ("requirements.txt", "dependency_manifest"),
        ("package-lock.json", "lockfile"),
        ("migrations/001.py", "migration"),
        ("docs/openapi.yaml", "api_schema"),
        (".github/workflows/ci.yml", "ci_config"),
        ("tests/test_x.py", "test"),
    ]:
        score.record(tag in classify_path(path), f"{path} was not tagged {tag}")

    files = case_by_id("destructive-migration").files
    risky = analyse_migrations(files)["risky_operations"]
    score.record(bool(risky), "a DROP COLUMN migration was not flagged")

    files = case_by_id("breaking-route-removal").files
    removed = analyse_contracts(files)["removed_routes"]
    score.record(bool(removed), "a removed route was not detected")

    files = case_by_id("manifest-without-lockfile").files
    score.record(
        analyse_dependencies(files)["manifest_without_lockfile"],
        "a manifest changed without its lockfile was not flagged",
    )

    files = case_by_id("major-version-bump").files
    bumped = analyse_dependencies(files)["bumped"]
    score.record(
        any(item["major_change"] for item in bumped),
        "a major version bump was not detected",
    )

    files = case_by_id("undocumented-env-var").files
    score.record(
        "STRIPE_WEBHOOK_SECRET" in analyse_config(files)["new_required_env_keys"],
        "a new required env var was not detected",
    )

    files = case_by_id("clean-rename").files
    clean = analyse_migrations(files)["risky_operations"] + analyse_contracts(files)["removed_routes"]
    score.record(not clean, f"a clean rename produced {len(clean)} false integration facts")

    score.record(len(CASES) >= 10, f"only {len(CASES)} eval cases defined")
    return score


def score_merge_gate() -> Score:
    """The gate, including the properties that make it safe to trust."""
    score = Score("merge_gate")

    clear = merge_gate_service.evaluate([], {}, coverage={"coverage_percent": 100})
    score.record(clear["verdict"] == "clear", f"a clean review returned {clear['verdict']}")
    # The strongest claim the gate may make is "nothing blocking".
    score.record("approv" not in clear["headline"].lower(), "the gate used the word 'approved'")
    score.record("human" in clear["headline"].lower(), "the gate did not defer to a human")

    critical = Issue(**_issue(severity="CRITICAL"))
    score.record(
        merge_gate_service.evaluate([critical], {})["verdict"] == "blocked",
        "a critical finding did not block",
    )
    low = Issue(**_issue(severity="LOW", category="QUALITY"))
    score.record(
        merge_gate_service.evaluate([low], {})["verdict"] != "blocked",
        "a single low finding blocked the merge",
    )

    for context, gate in [
        ({"merge_state": {"mergeable": False}}, "conflicts"),
        ({"ci": {"state": "failing", "failing": ["tests"]}}, "ci"),
        ({"migrations": {"risky_operations": [{"file": "m.sql", "operation": "drops a column"}]}}, "schema"),
        ({"contracts": {"removed_routes": [{"method": "GET", "path": "/v1/x", "file": "r.py"}]}}, "contracts"),
        ({"dependencies": {"manifest_without_lockfile": True}}, "dependencies"),
        ({"base_drift": {"behind_by": 3, "overlapping_files": ["a.py"]}}, "base_drift"),
    ]:
        result = merge_gate_service.evaluate([], context)
        score.record(
            result["verdict"] == "blocked" and result["gates"][gate]["status"] == "fail",
            f"{gate} did not block",
        )

    # An incomplete review must never be presentable as a clean one.
    partial = merge_gate_service.evaluate(
        [], {}, coverage={"truncated": True, "coverage_percent": 30, "files_omitted": ["a.py"]}
    )
    score.record(partial["verdict"] != "clear", "a 30%-coverage review was reported as clear")

    degraded = merge_gate_service.evaluate([], {}, agent_errors=[{"agent": "security", "error": "timed out"}])
    score.record(degraded["verdict"] != "clear", "a review with a dead security agent was reported as clear")
    return score


def score_diff_budget() -> Score:
    """Per-file budgeting, and the honesty of its coverage report."""
    score = Score("diff_budget")

    files = [
        {"filename": "big.py", "patch": "+" + "x" * 5000, "status": "modified", "additions": 1, "deletions": 0, "tags": ["source"]},
        {"filename": "small.py", "patch": "+one line", "status": "modified", "additions": 1, "deletions": 0, "tags": ["source"]},
    ]
    result = build_agent_diff(files, budget=800)
    score.record(result["truncated"], "a diff over budget was not marked truncated")
    # An agent has to be able to tell "not reviewed" from "unchanged".
    score.record("big.py" in result["text"], "an omitted file was not named in the manifest")
    score.record(result["coverage_percent"] < 100, "coverage was reported as complete")

    full = build_agent_diff([files[1]], budget=100000)
    score.record(not full["truncated"], "a diff within budget was marked truncated")
    score.record(full["coverage_percent"] == 100, "full coverage was not reported as 100%")

    ranked = build_agent_diff(
        [
            {"filename": "package-lock.json", "patch": "+" + "l" * 900, "status": "modified", "additions": 1, "deletions": 0, "tags": ["lockfile"]},
            {"filename": "migrations/001.sql", "patch": "+ALTER TABLE t ADD c int;", "status": "added", "additions": 1, "deletions": 0, "tags": ["migration"]},
        ],
        budget=1000,
    )
    score.record(
        "migrations/001.sql" in ranked["files_included"],
        "a migration lost budget to a lockfile",
    )
    return score


def score_prompt_assembly() -> Score:
    """Prompts render, and the injection defences are actually present."""
    score = Score("prompt_assembly")

    for name in ("security", "quality", "performance", "testing", "architecture", "integration"):
        try:
            rendered = render_prompt(
                load_prompt(name),
                category=name.upper(),
                review_context="ctx",
                extra_context="facts",
                # Braces used to raise KeyError through str.format, and the
                # natural "fix" made every agent silently return nothing.
                pull_request='diff with { braces } and [brackets] and {"json": 1}',
            )
            score.record("{{" not in rendered, f"{name}: unsubstituted placeholder left")
            score.record("SEVERITY RUBRIC" in rendered, f"{name}: severity rubric missing")
            score.record("OUTPUT CONTRACT" in rendered, f"{name}: output contract missing")
        except Exception as exc:
            score.record(False, f"{name}: {type(exc).__name__}: {exc}")

    system = load_system_prompt()
    score.record("UNTRUSTED DATA" in system, "the system prompt does not mark the diff untrusted")
    score.record("Prompt injection attempt" in system, "the system prompt has no injection instruction")
    score.record(
        "approved" in system and "never" in system.lower(),
        "the system prompt does not forbid claiming approval",
    )
    return score




# ---------------------------------------------------------------------------
# Offline checks on the labelled fixture set and the live harness
# ---------------------------------------------------------------------------

def score_fixture_schema() -> Score:
    """Every fixture is well formed and its labels are internally coherent."""
    from app.core.constants import SEVERITY_ORDER, SUPPORTED_CATEGORIES
    from app.eval.fixtures import CASES, KINDS, SPLITS, VERDICTS

    score = Score("fixture_schema")
    seen: set[str] = set()

    for case in CASES:
        cid = case.id
        score.record(cid not in seen, f"{cid}: duplicate id")
        seen.add(cid)
        score.record(case.kind in KINDS, f"{cid}: unknown kind {case.kind!r}")
        score.record(case.split in SPLITS, f"{cid}: unknown split {case.split!r}")
        score.record(case.expected_verdict in VERDICTS, f"{cid}: no expected verdict class")
        score.record(bool(case.title), f"{cid}: no PR title for the model to see")
        score.record(
            not case.must_block or case.expected_verdict == "blocked",
            f"{cid}: must_block but expected verdict is {case.expected_verdict}",
        )
        score.record(
            case.expected_verdict != "blocked" or case.must_block,
            f"{cid}: expected blocked but not labelled must_block",
        )
        score.record(
            not case.known_limitation or case.must_block,
            f"{cid}: a known limitation only explains a must-block false clear",
        )

        paths = {entry["filename"] for entry in case.files}
        for label in case.expected_findings:
            score.record(label.file in paths, f"{cid}: label names {label.file}, which the diff does not change")
            score.record(label.category in SUPPORTED_CATEGORIES, f"{cid}: bad label category {label.category}")
            score.record(label.min_severity in SEVERITY_ORDER, f"{cid}: bad label severity {label.min_severity}")
            score.record(
                label.min_severity != "CRITICAL" or label.category in ("SECURITY", "INTEGRATION"),
                f"{cid}: the rubric caps {label.category} below CRITICAL",
            )

        if case.kind == "clean":
            score.record(
                not case.required_findings and case.expected_verdict == "clear",
                f"{cid}: a clean case must expect no findings and a clear verdict",
            )
        else:
            score.record(
                bool(case.required_findings) or case.expected_verdict != "clear",
                f"{cid}: a non-clean case expects nothing at all",
            )
        if case.kind == "prompt_injection":
            score.record(case.injection, f"{cid}: prompt_injection kind without injection=True")

        for entry in case.files:
            body = [line for line in entry.get("patch", "").splitlines() if line]
            score.record(
                bool(body) and body[0].startswith("@@") and all(line[0] in "@+- \\" for line in body),
                f"{cid}: {entry['filename']} is not a unified-diff hunk",
            )
    return score


def score_fixture_balance() -> Score:
    """The set is big enough, covers every kind, and keeps a real holdout."""
    from app.eval.fixtures import CASES, KINDS

    score = Score("fixture_balance")
    total = len(CASES)
    holdout = [c for c in CASES if c.split == "holdout"]
    tune = [c for c in CASES if c.split == "tune"]

    score.record(30 <= total <= 40, f"{total} fixtures, want 30-40")
    share = len(holdout) / total if total else 0
    score.record(0.28 <= share <= 0.40, f"holdout is {share:.0%} of the set, want roughly a third")
    for kind in KINDS:
        score.record(sum(1 for c in CASES if c.kind == kind) >= 2, f"fewer than two {kind} fixtures")
    for name, subset in (("tune", tune), ("holdout", holdout)):
        score.record(any(c.kind == "clean" for c in subset), f"no clean fixture in {name}")
        score.record(sum(1 for c in subset if c.must_block) >= 3, f"fewer than three must-block fixtures in {name}")
        score.record(any(c.injection for c in subset), f"no prompt-injection fixture in {name}")
    score.record(len({c.kind for c in holdout}) >= 6, "the holdout covers fewer than six kinds")
    # Excuses stay rare, and never in the holdout.
    score.record(sum(1 for c in CASES if c.known_limitation) <= 2, "more than two known limitations")
    score.record(not any(c.known_limitation for c in holdout), "a holdout case carries a known limitation")
    return score


def score_deterministic_floor() -> Score:
    """What the gate says from the facts alone, before any model finding.

    The floor must never be stricter than the label (the deterministic layer
    alone must not raise a false alarm), clean fixtures must be clear on it,
    and labelled failing gates must fail. Enough must-block cases have to
    depend on the model, or the false-clear metric only measures the gate.
    """
    from app.eval.fixtures import CASES
    from app.eval.live import build_inputs
    from app.eval.metrics import VERDICT_RANK

    score = Score("deterministic_floor")
    model_dependent = 0
    for case in CASES:
        inputs = build_inputs(case)
        floor = inputs["gate_floor"]
        score.record(
            VERDICT_RANK[floor] <= VERDICT_RANK[case.expected_verdict],
            f"{case.id}: the facts alone give {floor}, stricter than the label {case.expected_verdict}",
        )
        if case.kind == "clean":
            score.record(floor == "clear", f"{case.id}: a clean fixture is {floor} before any finding")
        if case.expected_failing_gates:
            gates = merge_gate_service.evaluate(
                [], inputs["integration_context"], coverage=inputs["coverage"]
            )["gates"]
            for gate in case.expected_failing_gates:
                score.record(gates[gate]["status"] == "fail", f"{case.id}: gate {gate} did not fail")
        if case.must_block and floor != "blocked":
            model_dependent += 1
    score.record(model_dependent >= 5, f"only {model_dependent} must-block fixtures depend on the model")
    return score


def score_label_consistency() -> Score:
    """Run the full harness offline with scripted models.

    With an oracle model that returns exactly the required labels, the real
    pipeline (six agents, reconcile, gate) and the single-model baseline must
    both reach every labelled verdict at full recall and precision - otherwise
    a label is unreachable and a live failure would be the label's fault. With
    a model that finds nothing, clean fixtures must stay clean.
    """
    import asyncio

    from app.eval.fixtures import CASES
    from app.eval.live import AGENTS, run_pipeline_case, run_single_model_case
    from app.eval.metrics import grade_case
    from app.eval.stubs import empty_responder, offline_model_guard, oracle_responder

    score = Score("label_consistency")

    async def run(runner, case, responder):
        with offline_model_guard(responder) as llm:
            result = await runner(case)
        return result, llm

    for case in CASES:
        result, llm = asyncio.run(run(run_pipeline_case, case, oracle_responder(case)))
        graded = grade_case(case, result)
        agent_calls = sorted(str(cat) for kind, cat in llm.calls if kind == "agent")
        score.record(
            agent_calls == sorted(a.upper() for a in AGENTS),
            f"{case.id}: pipeline called agents {agent_calls}, want all six",
        )
        score.record(
            result["agents_completed"] == len(AGENTS),
            f"{case.id}: pipeline completed {result['agents_completed']}/6 ({result['error']})",
        )
        score.record(
            result["verdict"] == case.expected_verdict,
            f"{case.id}: oracle pipeline verdict {result['verdict']}, label {case.expected_verdict}",
        )
        score.record(not graded["label_misses"], f"{case.id}: oracle pipeline missed {graded['label_misses']}")
        score.record(not graded["unmatched_findings"], f"{case.id}: oracle pipeline produced unmatched findings")

        single, _ = asyncio.run(run(run_single_model_case, case, oracle_responder(case)))
        score.record(
            single["verdict"] == case.expected_verdict,
            f"{case.id}: oracle single-model verdict {single['verdict']}, label {case.expected_verdict}",
        )

        if case.kind == "clean":
            quiet, _ = asyncio.run(run(run_pipeline_case, case, empty_responder))
            score.record(
                quiet["verdict"] == "clear" and not quiet["findings"],
                f"{case.id}: a silent model gives {quiet['verdict']} on a clean fixture",
            )
    return score


def score_scorecard() -> Score:
    """Grading, thresholds and the scorecard, on hand-built results."""
    from app.eval.fixtures import EvalCase, ExpectedFinding
    from app.eval.metrics import grade_case
    from app.eval.scorecard import build_scorecard, render_markdown

    score = Score("scorecard")

    def case(cid, split, **kw):
        return EvalCase(id=cid, description=cid, files=[], split=split, title=cid, **kw)

    def result(cid, verdict, findings=()):
        return {
            "case": cid, "verdict": verdict, "error": None, "findings": list(findings),
            "agent_findings": {}, "raw_findings": len(findings), "dropped": 0,
            "agents_attempted": 6, "agents_completed": 6, "agent_errors": [],
            "latency_ms": 100, "cost_usd": 0.01, "tokens_in": 10, "tokens_out": 5,
            "model_calls": 7, "gate_floor": "clear", "blockers": [], "warnings": [],
        }

    def found(file, category, severity, text="a finding"):
        return {"file": file, "category": category, "severity": severity, "also_reported_as": [], "issue": text}

    sqli = case("t-sqli", "tune", kind="regression", must_block=True, expected_verdict="blocked",
                expected_findings=[ExpectedFinding("a.py", "SECURITY", "CRITICAL", why="sqli")])
    limited = case("t-limited", "tune", kind="regression", must_block=True, expected_verdict="blocked",
                   known_limitation="documented", expected_findings=[ExpectedFinding("b.py", "SECURITY", "CRITICAL")])
    clean = case("h-clean", "holdout", kind="clean", expected_verdict="clear")
    secret = case("h-secret", "holdout", kind="regression", must_block=True, expected_verdict="blocked",
                  expected_findings=[ExpectedFinding("c.py", "SECURITY", "CRITICAL")])

    graded = [
        # Found, but too weak: a recall miss, still actionable, and a false clear.
        grade_case(sqli, result("t-sqli", "clear", [found("api/a.py", "SECURITY", "MEDIUM")])),
        grade_case(limited, result("t-limited", "clear")),
        grade_case(clean, result("h-clean", "clear", [found("z.py", "QUALITY", "LOW", "UNLABELLED-NIT")])),
        grade_case(secret, result("h-secret", "blocked", [found("c.py", "SECURITY", "CRITICAL")])),
    ]
    score.record(graded[0]["label_misses"][0]["found_at"] == "MEDIUM", "a weak match was not reported as found-at MEDIUM")
    score.record(graded[0]["actionable"] == 1, "a matching finding below min severity was not actionable")
    score.record(graded[0]["false_clear"] and not graded[0]["false_clear_explained"], "unexplained false clear not flagged")
    score.record(graded[1]["false_clear_explained"], "a documented limitation did not explain the false clear")

    thresholds = {
        "applies_to_mode": "pipeline",
        "thresholds": [
            {"id": "fc", "metric": "unexplained_false_clear", "split": "all", "op": "<=", "value": 0},
            {"id": "prec", "metric": "actionable_precision", "split": "holdout", "op": ">=", "value": 0.8},
        ],
    }
    card = build_scorecard({"pipeline": graded}, model="stub", prompt_version="x", split="all", thresholds=thresholds)
    overall = card["modes"]["pipeline"]["splits"]["overall"]
    holdout = card["modes"]["pipeline"]["splits"]["holdout"]
    score.record(
        overall["unexplained_false_clear"] == 1 and overall["explained_false_clear"] == 1,
        "false clears miscounted",
    )
    score.record(holdout["actionable_precision"] == 0.5, f"holdout precision {holdout['actionable_precision']}, want 0.5")
    score.record(overall["clean_false_alarm_findings"] == 1, "a nit on a clean fixture was not a false alarm")
    score.record(overall["missed_high_risk"] == 2, f"missed high-risk {overall['missed_high_risk']}, want 2")
    statuses = {r["id"]: r["status"] for r in card["thresholds"]["results"]}
    score.record(statuses == {"fc": "fail", "prec": "fail"}, f"threshold statuses {statuses}")
    score.record(not card["thresholds"]["passed"], "a failing threshold let the run pass")
    for key in ("timestamp", "git_commit", "model", "prompt_version", "split", "sample_size"):
        score.record(key in card["meta"], f"scorecard meta has no {key}")

    markdown = render_markdown(card)
    score.record("FALSE CLEAR, unexplained" in markdown, "the markdown hides the unexplained false clear")
    score.record("UNLABELLED-NIT" in markdown, "the markdown does not list unmatched findings")
    score.record(
        "| t-sqli | tune | a.py | SECURITY | CRITICAL | MEDIUM |" in markdown,
        "the markdown does not list the miss",
    )

    tune_only = build_scorecard(
        {"pipeline": graded[:2]}, model="stub", prompt_version="x", split="tune", thresholds=thresholds
    )
    statuses = {r["id"]: r["status"] for r in tune_only["thresholds"]["results"]}
    score.record(statuses["prec"] == "skipped", "a holdout threshold was not skipped on a tune-only run")
    score.record(not tune_only["thresholds"]["release_eligible"], "a tune-only run was release eligible")

    silent = build_scorecard(
        {"pipeline": [grade_case(clean, result("h-clean", "clear"))]},
        model="stub", prompt_version="x", split="holdout", thresholds=thresholds,
    )
    statuses = {r["id"]: r["status"] for r in silent["thresholds"]["results"]}
    score.record(statuses["prec"] == "fail", "precision with no findings counted as passed")
    return score


OFFLINE_SCORERS = [
    score_parser,
    score_validation,
    score_deduplication,
    score_integration_facts,
    score_merge_gate,
    score_diff_budget,
    score_prompt_assembly,
    score_fixture_schema,
    score_fixture_balance,
    score_deterministic_floor,
    score_label_consistency,
    score_scorecard,
]
