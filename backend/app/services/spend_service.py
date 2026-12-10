"""Spend caps and the kill switch for LLM-backed work.

The per-review cost ceiling bounds one review; the hourly rate limit bounds how
often a user can start one. Neither bounds the bill: twenty capped reviews an
hour per user, times every user, is still unbounded. These caps are.

Spend is summed over ReviewRun rows from the last 24 hours, so failed,
abandoned and interrupted attempts count - they cost money too. A run still in
progress has not reported its cost yet, so it is counted at the per-review
ceiling: without that reservation, ten reviews started at once would all pass
the check before any of them recorded a cent.
"""
from datetime import timedelta

from fastapi import HTTPException
from peewee import fn

from app.core import config
from app.core.logging import audit
from app.core.timeutil import utcnow
from app.db.models import ReviewRun, User

WINDOW = timedelta(hours=24)

PAUSED_MESSAGE = (
    "New reviews are paused on this deployment. Saved reviews are still "
    "available. Please try again later."
)


def _spent_since(since, user: User | None = None) -> float:
    base = ReviewRun.select().where(ReviewRun.started_at >= since)
    if user is not None:
        base = base.where(ReviewRun.user == user)

    finished = (
        base.where(ReviewRun.status != "running")
        .select(fn.COALESCE(fn.SUM(ReviewRun.cost_usd), 0.0))
        .scalar()
    ) or 0.0
    running = base.where(ReviewRun.status == "running").count()
    return float(finished) + running * config.REVIEW_COST_CEILING_USD


def spend_status(user: User) -> dict:
    """What the client shows: this user's spend and what is left today."""
    since = utcnow() - WINDOW
    user_spent = _spent_since(since, user)
    user_limit = config.USER_DAILY_SPEND_LIMIT_USD
    return {
        "paused": config.REVIEWS_PAUSED,
        "user_spent_usd": round(user_spent, 4),
        "user_limit_usd": user_limit or None,
        "user_remaining_usd": (
            round(max(0.0, user_limit - user_spent), 4) if user_limit > 0 else None
        ),
    }


def ensure_can_spend(user: User, action: str = "review") -> None:
    """Raise unless `user` may start more LLM work right now.

    503 for the deployment-wide stops (kill switch, total cap) because they are
    not the caller's doing; 429 for the per-user cap.
    """
    if config.REVIEWS_PAUSED:
        audit("spend.paused_refusal", user_id=user.id, action=action)
        raise HTTPException(status_code=503, detail=PAUSED_MESSAGE)

    since = utcnow() - WINDOW

    total_limit = config.TOTAL_DAILY_SPEND_LIMIT_USD
    if total_limit > 0 and _spent_since(since) >= total_limit:
        audit("spend.total_cap_reached", user_id=user.id, action=action)
        raise HTTPException(
            status_code=503,
            detail=(
                "This deployment has reached its daily review budget. "
                "Saved reviews are still available; new reviews resume within 24 hours."
            ),
        )

    user_limit = config.USER_DAILY_SPEND_LIMIT_USD
    if user_limit > 0 and _spent_since(since, user) >= user_limit:
        audit("spend.user_cap_reached", user_id=user.id, action=action)
        raise HTTPException(
            status_code=429,
            detail=(
                f"You have used today's review budget (${user_limit:.2f} in 24 hours). "
                "Saved reviews are still available."
            ),
        )
