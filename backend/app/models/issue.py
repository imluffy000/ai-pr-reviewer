"""The single finding type produced by every agent and static-analysis runner.

Severity and category are constrained enums. An LLM will reach for words like
"warning" or "info" no matter how firmly the prompt says otherwise, so the
validators normalise known synonyms instead of rejecting the finding - but
anything unrecognised is rejected, because an unknown severity silently falls
out of every histogram and score downstream.
"""
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.constants import (
    CATEGORY_ALIASES,
    SEVERITY_ALIASES,
    SEVERITY_ORDER,
    SUPPORTED_CATEGORIES,
    SUPPORTED_SEVERITIES,
)

Severity = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
Category = Literal[
    "SECURITY", "QUALITY", "PERFORMANCE", "TESTING", "ARCHITECTURE", "INTEGRATION"
]

LocationStatus = Literal["verified", "file_only", "outside_diff", "not_in_diff", "unchecked"]
VERIFICATION_FIELDS = frozenset({"location_status", "snippet_in_diff", "suggestion_verified"})

MAX_TEXT = 4000
MAX_SNIPPET = 8000


class Issue(BaseModel):
    file: str = Field(max_length=1024)
    severity: Severity
    category: Category
    issue: str = Field(max_length=MAX_TEXT)
    suggestion: str = Field(max_length=MAX_TEXT)
    code_snippet: str | None = Field(default=None, max_length=MAX_SNIPPET)
    suggestion_snippet: str | None = Field(default=None, max_length=MAX_SNIPPET)
    # Line in the PR's new file, when the agent could identify one. Needed for
    # inline PR comments and for location-based deduplication.
    line: int | None = Field(default=None, ge=0)
    # How many independent agents raised substantively the same finding.
    # 1 for a fresh finding; raised by the reconcile step.
    agreement: int = Field(default=1, ge=1)
    # Set by the reconcile step when several categories describe one problem.
    also_reported_as: list[Category] = Field(default_factory=list)

    # --- set by finding_verification_service, never by the model ---------
    # Whether `file` and `line` point at code this pull request changed:
    #   verified      the file is in the diff and the line is inside a hunk
    #   file_only     the file is in the diff; no line was given
    #   outside_diff  the file is in the diff but the line is not in any hunk
    #   not_in_diff   the file is not part of this pull request at all
    #   unchecked     verification did not run
    location_status: LocationStatus = "unchecked"
    # Whether the quoted code_snippet actually appears in the diff of that file.
    snippet_in_diff: bool | None = None
    # Suggested fixes are never compiled, run or tested, so they are always
    # presented as unverified. The field exists so a future checker can set it.
    suggestion_verified: bool = False

    @model_validator(mode="before")
    @classmethod
    def _ignore_model_supplied_verification(cls, value: object) -> object:
        """A model cannot vouch for its own finding.

        Model output is validated through this class, so without this a reply
        containing "location_status": "verified" would be believed. The
        verifier sets these fields with model_copy, which skips validation.
        """
        if isinstance(value, dict):
            return {
                key: item
                for key, item in value.items()
                if key not in VERIFICATION_FIELDS
            }
        return value

    @field_validator("severity", mode="before")
    @classmethod
    def _normalise_severity(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        text = value.strip().upper()
        if text in SEVERITY_ORDER:
            return text
        if text in SEVERITY_ALIASES:
            return SEVERITY_ALIASES[text]
        raise ValueError(
            f"severity must be one of {SUPPORTED_SEVERITIES}, got {value!r}"
        )

    @field_validator("category", mode="before")
    @classmethod
    def _normalise_category(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        text = value.strip().upper()
        if text in SUPPORTED_CATEGORIES:
            return text
        if text in CATEGORY_ALIASES:
            return CATEGORY_ALIASES[text]
        raise ValueError(
            f"category must be one of {SUPPORTED_CATEGORIES}, got {value!r}"
        )

    @field_validator("file", "issue", "suggestion", mode="before")
    @classmethod
    def _require_text(cls, value: object) -> object:
        if value is None:
            raise ValueError("field is required and cannot be null")
        if not isinstance(value, str):
            return str(value)
        return value.strip()

    @field_validator("code_snippet", "suggestion_snippet", mode="before")
    @classmethod
    def _coerce_optional_text(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, (list, tuple)):
            # Models sometimes return a snippet as a list of lines.
            return "\n".join(str(part) for part in value)
        if not isinstance(value, str):
            return str(value)
        return value

    @property
    def severity_rank(self) -> int:
        """Higher is worse. Used for ordering and for gating."""
        return SEVERITY_ORDER.get(self.severity, 0)

    @property
    def is_blocking(self) -> bool:
        return self.severity in ("HIGH", "CRITICAL")
