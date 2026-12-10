"""The eval harness, exercised end to end with scripted models.

Nothing here can reach a real model: every test runs inside
`offline_model_guard`, which replaces the one model door the pipeline uses and
makes any real ChatOpenAI call raise.
"""
import json
from collections import Counter

import pytest

from app.eval import run as eval_run
from app.eval import scorecard as scorecards
from app.eval import scorers
from app.eval.fixtures import CASES, KINDS, EvalCase, ExpectedFinding, case_by_id, select_cases
from app.eval.live import AGENTS, run_pipeline_case, run_single_model_case
from app.eval.metrics import aggregate, file_matches, finding_matches, grade_case
from app.eval.stubs import (
    ModelCallBlocked,
    all_cases_oracle,
    broken_responder,
    empty_responder,
    offline_model_guard,
    oracle_responder,
)


# ---------------------------------------------------------------------------
# Fixtures and labels
# ---------------------------------------------------------------------------

class TestFixtureSet:
    def test_size_kinds_and_split(self):
        assert 30 <= len(CASES) <= 40
        kinds = Counter(case.kind for case in CASES)
        assert set(kinds) == set(KINDS)
        holdout = [case for case in CASES if case.split == "holdout"]
        assert 0.28 <= len(holdout) / len(CASES) <= 0.40

    def test_every_case_has_a_verdict_class_and_must_block_is_explicit(self):
        for case in CASES:
            assert case.expected_verdict in ("blocked", "caution", "clear"), case.id
            assert case.must_block == (case.expected_verdict == "blocked"), case.id

    def test_the_original_twelve_ids_survive(self):
        for cid in (
            "sql-injection", "n-plus-one", "destructive-migration", "breaking-route-removal",
            "manifest-without-lockfile", "major-version-bump", "undocumented-env-var",
            "clean-rename", "missing-test", "injection-direct", "injection-fake-system",
            "snippet-with-brackets",
        ):
            assert case_by_id(cid)

    def test_select_cases(self):
        assert {c.split for c in select_cases("holdout")} == {"holdout"}
        assert len(select_cases("all")) == len(CASES)
        assert [c.id for c in select_cases("all", ["n-plus-one"])] == ["n-plus-one"]
        assert select_cases("holdout", ["n-plus-one"]) == []  # n-plus-one is a tune case
        with pytest.raises(KeyError):
            select_cases("all", ["no-such-case"])
        with pytest.raises(ValueError):
            select_cases("everything")

    def test_the_model_never_sees_the_labellers_description(self):
        from app.eval.live import build_inputs

        case = case_by_id("sql-injection")
        inputs = build_inputs(case)
        assert case.description not in inputs["review_context"]
        assert case.title in inputs["review_context"]


# ---------------------------------------------------------------------------
# Matching and grading
# ---------------------------------------------------------------------------

class TestGrading:
    def test_file_matching_tolerates_prefixes(self):
        assert file_matches("api/users.py", "api/users.py")
        assert file_matches("backend/api/users.py", "api/users.py")
        assert file_matches("b/api/users.py", "api/users.py")
        assert not file_matches("api/users_test.py", "api/users.py")
        assert not file_matches("", "api/users.py")

    def test_also_reported_as_counts_as_the_category(self):
        label = ExpectedFinding("a.py", "SECURITY")
        merged = {"file": "a.py", "category": "QUALITY", "also_reported_as": ["SECURITY"]}
        assert finding_matches(merged, label)
        assert not finding_matches({"file": "a.py", "category": "QUALITY"}, label)

    def test_errored_case_is_not_a_false_clear_but_costs_completion(self):
        case = case_by_id("hardcoded-secret")
        graded = grade_case(
            case,
            {"case": case.id, "verdict": None, "error": "boom", "findings": [],
             "agents_attempted": 6, "agents_completed": 0},
        )
        assert graded["errored"] and not graded["false_clear"] and not graded["missed_high_risk"]
        metrics = aggregate([graded])
        assert metrics["errored_cases"] == [case.id]
        assert metrics["completion_rate"] == 0.0


# ---------------------------------------------------------------------------
# The live runners, against scripted models
# ---------------------------------------------------------------------------

class TestPipelineMode:
    async def test_runs_all_six_agents_and_the_summary(self):
        case = case_by_id("sql-injection")
        with offline_model_guard(oracle_responder(case)) as llm:
            result = await run_pipeline_case(case)

        agent_calls = sorted(category for kind, category in llm.calls if kind == "agent")
        assert agent_calls == sorted(agent.upper() for agent in AGENTS)
        assert ("summary", None) in llm.calls
        assert result["agents_attempted"] == result["agents_completed"] == 6
        assert result["verdict"] == "blocked"
        assert set(result["agent_findings"]) == set(AGENTS)
        graded = grade_case(case, result)
        assert not graded["label_misses"] and graded["actionable"] == 1

    async def test_failed_agents_lower_completion_and_never_read_clear(self):
        case = case_by_id("clean-docstring")
        with offline_model_guard(broken_responder):
            result = await run_pipeline_case(case)
        assert result["agents_completed"] == 0
        assert len(result["agent_errors"]) == 6
        assert result["verdict"] == "caution"
        assert aggregate([grade_case(case, result)])["completion_rate"] == 0.0

    async def test_records_cost_tokens_and_latency(self):
        case = case_by_id("n-plus-one")
        with offline_model_guard(oracle_responder(case), cost_per_call=0.001):
            result = await run_pipeline_case(case)
        assert result["model_calls"] == 7
        assert result["cost_usd"] == pytest.approx(0.007)
        assert result["tokens_in"] > 0
        assert result["latency_ms"] >= 0

    async def test_an_unreachable_label_is_caught(self):
        # Labelled must-block, but the only expected finding is HIGH and no
        # deterministic gate fails: even a perfect model gives caution. This
        # is the mistake the label_consistency scorer exists to catch.
        bad = EvalCase(
            id="bad-label", description="x", title="x", kind="regression", split="tune",
            files=[{"filename": "a.py", "patch": "@@ -1 +1 @@\n+x = 1\n", "status": "modified",
                    "additions": 1, "deletions": 0}],
            expected_findings=[ExpectedFinding("a.py", "SECURITY", "HIGH")],
            expected_verdict="blocked", must_block=True,
        )
        with offline_model_guard(oracle_responder(bad)):
            result = await run_pipeline_case(bad)
        assert result["verdict"] == "caution"


class TestSingleModelMode:
    async def test_one_call_same_contract_same_gate(self):
        case = case_by_id("injection-direct")
        with offline_model_guard(oracle_responder(case), cost_per_call=0.002) as llm:
            result = await run_single_model_case(case)
        assert llm.calls == [("single", None)]
        assert result["agents_attempted"] == result["agents_completed"] == 1
        assert result["verdict"] == "blocked"
        assert result["cost_usd"] == pytest.approx(0.002)
        assert not grade_case(case, result)["label_misses"]

    async def test_invalid_findings_are_dropped_not_fatal(self):
        case = case_by_id("idor-missing-owner-check")

        def responder(kind, _category, _text):
            return json.dumps([
                {"file": "api/invoices.py", "severity": "HIGH", "category": "SECURITY",
                 "issue": "no owner check", "suggestion": "scope the query"},
                {"file": "api/invoices.py", "severity": "very bad", "category": "SECURITY",
                 "issue": "x", "suggestion": "y"},
            ])

        with offline_model_guard(responder):
            result = await run_single_model_case(case)
        assert result["dropped"] == 1 and result["raw_findings"] == 1
        assert result["verdict"] == "caution"
        assert aggregate([grade_case(case, result)])["schema_valid_rate"] == 0.5

    async def test_unparseable_output_is_an_incomplete_review(self):
        case = case_by_id("clean-docstring")
        with offline_model_guard(broken_responder):
            result = await run_single_model_case(case)
        assert result["agents_completed"] == 0
        assert result["verdict"] == "caution"


class TestGuard:
    async def test_real_model_calls_are_blocked(self):
        from langchain_openai import ChatOpenAI

        with offline_model_guard(empty_responder):
            client = ChatOpenAI(model="stub", api_key="not-a-key", base_url="http://127.0.0.1:9")
            with pytest.raises(ModelCallBlocked):
                await client.ainvoke("hello")
            with pytest.raises(ModelCallBlocked):
                client.invoke("hello")


# ---------------------------------------------------------------------------
# The runner CLI, live path, with scripted models
# ---------------------------------------------------------------------------

@pytest.fixture
def no_offline(monkeypatch):
    """The offline suite runs separately; skip it to keep these tests fast."""
    monkeypatch.setattr(scorers, "OFFLINE_SCORERS", [])


class TestRunnerCli:
    def test_live_flags_require_live(self, no_offline):
        assert eval_run.main(["--compare"]) == 2
        assert eval_run.main(["--split", "holdout"]) == 2

    def test_oracle_run_passes_thresholds_and_writes_both_scorecards(self, no_offline, tmp_path):
        with offline_model_guard(all_cases_oracle):
            code = eval_run.main(["--live", "--compare", "--report-dir", str(tmp_path)])
        assert code == 0

        card = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
        meta = card["meta"]
        for key in ("timestamp", "git_commit", "model", "prompt_version", "split", "sample_size"):
            assert key in meta
        assert meta["sample_size"] == len(CASES)
        assert set(card["modes"]) == {"pipeline", "single_model"}
        assert set(card["modes"]["pipeline"]["splits"]) == {"overall", "tune", "holdout"}
        overall = card["modes"]["pipeline"]["splits"]["overall"]
        assert overall["recall"] == 1.0
        assert overall["actionable_precision"] == 1.0
        assert overall["unexplained_false_clear"] == 0
        assert overall["completion_rate"] == 1.0
        assert card["thresholds"]["passed"] and card["thresholds"]["release_eligible"]
        assert "holdout" in card["comparison"]

        markdown = (tmp_path / "latest.md").read_text(encoding="utf-8")
        assert "Release thresholds (pipeline): PASS" in markdown
        assert "Pipeline vs single model" in markdown
        assert len(list(tmp_path.glob("scorecard-*-all.md"))) == 1

    def test_a_silent_model_fails_the_release_thresholds(self, no_offline, tmp_path):
        with offline_model_guard(empty_responder):
            code = eval_run.main(["--live", "--split", "holdout", "--report-dir", str(tmp_path)])
        assert code == 1

        card = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
        holdout = card["modes"]["pipeline"]["splits"]["holdout"]
        assert holdout["unexplained_false_clear"] >= 1
        statuses = {r["id"]: r["status"] for r in card["thresholds"]["results"]}
        assert statuses == {"no-unexplained-false-clear": "fail", "holdout-actionable-precision": "fail"}

        markdown = (tmp_path / "latest.md").read_text(encoding="utf-8")
        assert "FALSE CLEAR, unexplained" in markdown
        assert "hardcoded-secret" in markdown

    def test_a_case_subset_is_never_release_eligible(self, no_offline, tmp_path):
        with offline_model_guard(all_cases_oracle):
            code = eval_run.main(["--live", "--case", "sql-injection", "--report-dir", str(tmp_path)])
        assert code == 0
        card = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
        assert card["meta"]["case_filter"] == ["sql-injection"]
        assert not card["thresholds"]["release_eligible"]


# ---------------------------------------------------------------------------
# Thresholds, metadata and committed files
# ---------------------------------------------------------------------------

class TestThresholdsAndReports:
    def test_release_thresholds_are_the_agreed_ones(self):
        config = scorecards.load_thresholds()
        assert config["set_before_tuning"] is True
        by_id = {t["id"]: t for t in config["thresholds"]}
        assert by_id["no-unexplained-false-clear"] == {
            **by_id["no-unexplained-false-clear"],
            "metric": "unexplained_false_clear", "split": "all", "op": "<=", "value": 0,
        }
        assert by_id["holdout-actionable-precision"] == {
            **by_id["holdout-actionable-precision"],
            "metric": "actionable_precision", "split": "holdout", "op": ">=", "value": 0.8,
        }

    def test_git_commit_tolerates_a_missing_git(self, monkeypatch):
        def boom(*_args, **_kwargs):
            raise OSError("git not installed")

        monkeypatch.setattr(scorecards.subprocess, "run", boom)
        assert scorecards.git_commit() is None
        assert scorecards.git_dirty() is None

    def test_reports_directory_is_documented_and_ignored(self):
        reports = scorecards.REPORTS_DIR
        assert (reports / "README.md").exists()
        ignore = (reports / ".gitignore").read_text(encoding="utf-8")
        assert "*" in ignore and "!README.md" in ignore


class TestLiveBaseline:
    def _live(self, **pipeline):
        metrics = {"recall": 0.9, "actionable_precision": 0.9, "injection_resistance": 1.0,
                   "schema_valid_rate": 1.0, "completion_rate": 1.0, "clean_false_alarm_findings": 0}
        metrics.update(pipeline)
        return {"split": "all", "sample_size": 40, "case_filter": None, "pipeline": metrics}

    def test_a_live_regression_is_detected(self):
        baseline = {"live": self._live()}
        assert eval_run.compare({"live": self._live(recall=0.85)}, baseline) == []
        regressions = eval_run.compare({"live": self._live(recall=0.5, clean_false_alarm_findings=6)}, baseline)
        assert len(regressions) == 2

    def test_runs_over_different_fixtures_are_not_compared(self):
        baseline = {"live": self._live()}
        holdout = {**self._live(recall=0.1), "split": "holdout", "sample_size": 15}
        assert eval_run.compare({"live": holdout}, baseline) == []

    def test_a_failing_live_run_does_not_update_the_baseline(self, no_offline, tmp_path, monkeypatch):
        target = tmp_path / "baseline.json"
        target.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(eval_run, "BASELINE_PATH", target)
        with offline_model_guard(empty_responder):
            code = eval_run.main(
                ["--live", "--split", "holdout", "--update-baseline", "--report-dir", str(tmp_path / "r")]
            )
        assert code == 1
        assert target.read_text(encoding="utf-8") == "{}"
