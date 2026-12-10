"""Response bodies."""
from typing import Dict, List

from pydantic import BaseModel, model_validator

from app.models.issue import Issue, LocationStatus


class ReviewedIssue(Issue):
    """An issue read back from storage, verification labels included.

    Issue drops verification fields from input so a model cannot set them;
    a stored finding was labelled by the verifier, so they are kept here.
    """

    @model_validator(mode="before")
    @classmethod
    def _ignore_model_supplied_verification(cls, value: object) -> object:
        return value


class IssueDetail(BaseModel):
    severity: str
    category: str
    problem: str
    recommendation: str
    code_snippet: str | None = None
    suggestion_snippet: str | None = None
    line: int | None = None
    agreement: int = 1
    also_reported_as: List[str] = []
    location_status: LocationStatus = "unchecked"
    snippet_in_diff: bool | None = None
    suggestion_verified: bool = False


class FileReview(BaseModel):
    path: str
    issue_count: int
    issues: List[IssueDetail]


class ReviewStats(BaseModel):
    total_issues: int
    files_affected: int
    by_severity: Dict[str, int]
    by_category: Dict[str, int]
    blocking_issues: int = 0
    score: int = 100
    score_label: str = "Looks clean"


class Gate(BaseModel):
    status: str  # pass | warn | fail | unknown
    detail: str


class MergeReadiness(BaseModel):
    verdict: str = "clear"  # blocked | caution | clear
    headline: str = ""
    blockers: List[str] = []
    warnings: List[str] = []
    gates: Dict[str, Gate] = {}
    highest_severity: str | None = None


class Coverage(BaseModel):
    """How much of the diff this review actually read.

    Surfaced deliberately: a review of 4% of a large pull request that happens
    to find nothing must not be presentable as a clean result.
    """

    reviewed_percent: int = 100
    truncated: bool = False
    files_reviewed: List[str] = []
    files_not_reviewed: List[str] = []


class AgentError(BaseModel):
    agent: str
    error: str | None = None


class ReviewResponse(BaseModel):
    review_id: int | None = None
    repo_full_name: str | None = None
    pr_number: int | None = None
    head_sha: str | None = None
    created_at: str | None = None
    cached: bool = False
    duration_ms: int | None = None
    cost_usd: float | None = None

    # complete | partial. A partial review (diff truncated, or a reviewer did
    # not finish) must never be presented like a complete one.
    review_status: str = "complete"
    summary: str
    stats: ReviewStats
    files_with_issues: List[FileReview]
    folder_tree: Dict
    folder_view: str
    issues: List[ReviewedIssue]

    merge_readiness: MergeReadiness = MergeReadiness()
    coverage: Coverage = Coverage()
    agent_errors: List[AgentError] = []
    dropped_findings: int = 0
    # Counts of findings by location_status, plus snippet_mismatch.
    verification: Dict[str, int] = {}

    posted_to_github: bool = False
    github_error: str | None = None


class ReviewSummaryItem(BaseModel):
    """One row in the review history list."""

    review_id: int
    repo_id: int | None = None
    repo_full_name: str
    pr_number: int
    pr_title: str | None = None
    head_sha: str | None = None
    total_issues: int
    critical_issues: int
    score: int | None = None
    verdict: str | None = None
    review_status: str = "complete"
    posted_to_github: bool = False
    created_at: str
