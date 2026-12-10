"""What this deployment is allowed to touch on GitHub.

The pilot reviews public repositories only (see ALLOW_PRIVATE_REPOS). Checked
at connect time and again before every review and publish, because a
repository connected under an older, broader grant must not keep working.
"""
from fastapi import HTTPException

from app.core import config
from app.db.models import Repository

PRIVATE_REPOS_DISABLED = (
    "Private repositories are not supported yet. CodeArmor currently reviews "
    "public repositories only."
)

POSTING_DISABLED = (
    "Posting reviews to GitHub is turned off on this deployment. "
    "Use Copy report and paste it into the pull request yourself."
)


def ensure_repo_allowed(repo: Repository) -> None:
    if repo.private and not config.ALLOW_PRIVATE_REPOS:
        raise HTTPException(status_code=403, detail=PRIVATE_REPOS_DISABLED)


def ensure_posting_allowed() -> None:
    if not config.ALLOW_GITHUB_POSTING:
        raise HTTPException(status_code=403, detail=POSTING_DISABLED)
