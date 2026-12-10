"""Build the sample reports shown to visitors before they sign in.

    python -m app.scripts.build_sample_reports

Reads the two synthetic pull requests in samples/*.diff and runs them through
the same deterministic code a real review uses: the integration analysers, the
merge gate, finding verification and the report builder. Only two things are
supplied by hand, because they would otherwise need GitHub and a model:

* the GitHub facts (mergeable, CI passing, up to date with base), and
* the findings, written as the agents would return them.

So the verdicts, gates, verification labels and stats in the samples are what
the product computes for these diffs, not a mock-up. Rerun this after changing
the report shape, and commit the regenerated JSON.
"""
import json
import re
from pathlib import Path

from app.models.issue import Issue
from app.services import merge_gate_service
from app.services.finding_verification_service import verification_summary, verify_findings
from app.services.integration_context_service import (
    analyse_config,
    analyse_contracts,
    analyse_dependencies,
    analyse_migrations,
)
from app.services.issue_service import reconcile
from app.visualizer.folder_tree import build_folder_tree
from app.visualizer.review_output import build_structured_review

ROOT = Path(__file__).resolve().parents[3]
SAMPLES = ROOT / "samples"
OUTPUT = ROOT / "frontend" / "src" / "samples"

_HEADER = re.compile(r"^diff --git a/(?P<old>.+?) b/(?P<new>.+)$")


def files_from_diff(diff: str) -> list[dict]:
    """GitHub-style file entries (filename, status, patch) from a unified diff."""
    files: list[dict] = []
    current: dict | None = None
    for line in diff.splitlines():
        header = _HEADER.match(line)
        if header:
            current = {"filename": header.group("new"), "status": "modified", "patch": []}
            files.append(current)
            continue
        if current is None:
            continue
        if line.startswith("new file mode"):
            current["status"] = "added"
        elif line.startswith("deleted file mode"):
            current["status"] = "removed"
        elif line.startswith("@@") or (current["patch"] and not line.startswith(("---", "+++", "index "))):
            current["patch"].append(line)
    for entry in files:
        patch = "\n".join(entry["patch"])
        entry["patch"] = patch
        entry["additions"] = sum(1 for l in patch.splitlines() if l.startswith("+"))
        entry["deletions"] = sum(1 for l in patch.splitlines() if l.startswith("-"))
    return files


def context_for(files: list[dict]) -> dict:
    return {
        "merge_state": {"mergeable": True, "mergeable_state": "clean"},
        "ci": {"state": "passing", "passed_count": 3},
        "base_drift": {"behind_by": 0, "overlapping_files": []},
        "dependencies": analyse_dependencies(files),
        "migrations": analyse_migrations(files),
        "contracts": analyse_contracts(files),
        "config": analyse_config(files),
    }


SAMPLE_PRS = {
    "blocked": {
        "diff": "blocked-pr.diff",
        "repo": "codearmor-demo/sample-api",
        "number": 2,
        "title": "Add user search endpoint",
        "head_sha": "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b",
        "summary": (
            "Not ready to merge: the new search endpoint builds SQL from user input, "
            "and the migration drops a column and tightens another in one step.\n"
            "- The name parameter is interpolated into a LIKE clause, so any caller can read or alter the users table.\n"
            "- GET /users/{user_id} was removed; existing clients of that route will start receiving 404s.\n"
            "- legacy_email is dropped in the same release that starts depending on email being non-null.\n"
            "Recommendation: parameterise the query, keep the old route until callers move, and split the migration."
        ),
        "findings": [
            {
                "file": "app/routes/users.py", "line": 11, "severity": "CRITICAL",
                "category": "SECURITY",
                "issue": "SQL injection: `name` is interpolated into the query string, so a value like `%' OR '1'='1` returns every user, and a crafted value can run arbitrary SQL.",
                "suggestion": "Pass the search term as a bound parameter and add the wildcards to the value, not the SQL.",
                "code_snippet": "query = f\"SELECT id, name, email FROM users WHERE name LIKE '%{name}%'\"",
                "suggestion_snippet": "query = \"SELECT id, name, email FROM users WHERE name LIKE ?\"\nreturn db.fetch_all(query, (f\"%{name}%\",))",
            },
            {
                "file": "app/routes/users.py", "line": 10, "severity": "HIGH",
                "category": "INTEGRATION",
                "issue": "GET /users/{user_id} was removed in the same change that adds /users/search. Any client still calling the old route breaks on deploy.",
                "suggestion": "Keep the old route (or a redirect) until every caller has moved, and remove it in a later release.",
                "code_snippet": "@router.get(\"/users/search\")",
            },
            {
                "file": "app/routes/users.py", "line": 11, "severity": "MEDIUM",
                "category": "SECURITY",
                "issue": "The search response now includes `email` for every matching user, to any caller of an unauthenticated endpoint.",
                "suggestion": "Return only the fields the search UI needs, and require authentication for any field that identifies a person.",
            },
            {
                "file": "migrations/0007_drop_legacy_email.sql", "line": 2, "severity": "HIGH",
                "category": "INTEGRATION",
                "issue": "DROP COLUMN and SET NOT NULL in one migration: the old application version still reads legacy_email during a rolling deploy, and existing rows with a null email make the migration fail.",
                "suggestion": "Expand and contract: backfill email first, deploy code that no longer reads legacy_email, then drop it in a later migration.",
                "code_snippet": "ALTER TABLE users DROP COLUMN legacy_email;",
            },
            {
                "file": "tests/test_users.py", "severity": "MEDIUM", "category": "TESTING",
                "issue": "No test covers the new search endpoint, including the injection case that a parameterised query should make harmless.",
                "suggestion": "Add a test that searches for `%' OR '1'='1` and asserts it matches no users.",
            },
        ],
    },
    "clean": {
        "diff": "clean-pr.diff",
        "repo": "codearmor-demo/sample-api",
        "number": 1,
        "title": "Fix off-by-one in pagination",
        "head_sha": "8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d",
        "summary": (
            "Nothing blocking was found. The fix makes page numbers 1-based and clamps the last page, "
            "and the new tests cover both edges.\n"
            "- page_bounds now returns (0, per_page) for page 1, matching how the API documents pages.\n"
            "- The end of the last page is clamped to total, so a short final page no longer overruns.\n"
            "Recommendation: have a human review it; consider whether callers relied on the old 0-based behaviour."
        ),
        "findings": [
            {
                "file": "app/pagination.py", "line": 10, "severity": "LOW",
                "category": "QUALITY",
                "issue": "A page past the end now returns start > end (for example (100, 95)), which slices to an empty list silently.",
                "suggestion": "Either document that an out-of-range page is empty, or raise so callers can return 404.",
                "code_snippet": "end = min(start + per_page, total)",
            },
        ],
    },
}


def build(name: str, spec: dict) -> dict:
    diff = (SAMPLES / spec["diff"]).read_text(encoding="utf-8")
    files = files_from_diff(diff)
    context = context_for(files)

    issues = reconcile([Issue(**finding) for finding in spec["findings"]])
    readiness = merge_gate_service.evaluate(
        issues, context, coverage={"coverage_percent": 100, "truncated": False}
    )
    issues = verify_findings(issues, diff)
    structured = build_structured_review(
        summary=spec["summary"],
        issues=issues,
        folder_tree=build_folder_tree(issues),
        merge_readiness=readiness,
        coverage={
            "coverage_percent": 100,
            "truncated": False,
            "files_included": [f["filename"] for f in files],
            "files_omitted": [],
        },
        verification=verification_summary(issues),
    )
    return {
        **structured,
        "issues": [issue.model_dump() for issue in structured["issues"]],
        "review_id": None,
        "repo_full_name": spec["repo"],
        "pr_number": spec["number"],
        "pr_title": spec["title"],
        "head_sha": spec["head_sha"],
        "created_at": None,
        "cached": False,
        "sample": True,
    }


def main() -> int:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for name, spec in SAMPLE_PRS.items():
        report = build(name, spec)
        target = OUTPUT / f"{name}.json"
        # LF on every platform, so regenerating on Windows is not a diff.
        target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"{target.relative_to(ROOT)}: {report['merge_readiness']['verdict']}, "
              f"{report['stats']['total_issues']} finding(s), verification {report['verification']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
