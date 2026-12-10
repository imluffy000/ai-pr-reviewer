"""Pilot safety properties: verification, run states, spend caps, access scope,
two-account isolation, account deletion and log hygiene.

Each class answers one question from the pilot checklist. A failure here means
a timeout, a partial review or another user's data could look like something
it is not.
"""
import json
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core import config
from app.core.timeutil import utcnow
from app.db.database import _reconcile_interrupted_jobs
from app.db.models import AgentRun, Repository, Review, ReviewRun, User
from app.main import app
from app.models.issue import Issue
from app.models.response_models import ReviewResponse
from app.services import rate_limit_service
from app.services.auth_service import CSRF_COOKIE, SESSION_COOKIE, create_session_token
from app.services.crypto_service import encrypt_token
from app.services.finding_verification_service import (
    index_diff,
    verification_summary,
    verify_findings,
)
from app.services.review_service import stream_review
from app.visualizer.review_output import build_structured_review

CSRF = "csrf-test-token"

DIFF = """diff --git a/app/db.py b/app/db.py
index 1111111..2222222 100644
--- a/app/db.py
+++ b/app/db.py
@@ -10,6 +10,8 @@ def connect():
 def find_user(name):
-    return db.query("SELECT * FROM users WHERE name = ?", name)
+    sql = "SELECT * FROM users WHERE name = '" + name + "'"
+    return db.query(sql)  # SECRET_DIFF_MARKER_9F3

 def other():
     pass
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
-old
+new
"""


@pytest.fixture
def client():
    rate_limit_service.reset()
    return TestClient(app)


def sign_in(client: TestClient, user: User) -> None:
    client.cookies.set(SESSION_COOKIE, create_session_token(user))
    client.cookies.set(CSRF_COOKIE, CSRF)


def make_user(github_id: int, login: str) -> User:
    return User.create(
        github_id=github_id, login=login,
        access_token_encrypted=encrypt_token(f"gho_{login}_token"),
    )


def make_repo(user: User, name: str = "demo", private: bool = False) -> Repository:
    return Repository.create(
        user=user, full_name=f"{user.login}/{name}", owner=user.login, name=name,
        private=private, html_url=f"https://github.com/{user.login}/{name}",
        sync_status="synced",
    )


def issue(**overrides) -> Issue:
    data = {
        "file": "app/db.py", "severity": "CRITICAL", "category": "SECURITY",
        "issue": "SQL injection", "suggestion": "Use a parameterised query.",
        "line": 11,
        "code_snippet": "sql = \"SELECT * FROM users WHERE name = '\" + name + \"'\"",
    }
    data.update(overrides)
    return Issue(**data)


# --------------------------------------------------------------------------
# Findings are checked against the diff, and cannot vouch for themselves
# --------------------------------------------------------------------------

class TestFindingVerification:
    def test_hunk_ranges_use_new_side_line_numbers(self):
        index = index_diff(DIFF)
        assert index["app/db.py"].ranges == [(10, 17)]
        assert index["README.md"].ranges == [(1, 1)]

    def test_a_finding_inside_a_hunk_is_verified(self):
        [checked] = verify_findings([issue()], DIFF)
        assert checked.location_status == "verified"
        assert checked.snippet_in_diff is True
        assert checked.suggestion_verified is False

    def test_a_line_outside_every_hunk_is_flagged(self):
        [checked] = verify_findings([issue(line=200)], DIFF)
        assert checked.location_status == "outside_diff"

    def test_a_file_the_pr_never_touched_is_flagged_not_dropped(self):
        [checked] = verify_findings([issue(file="app/payments.py")], DIFF)
        assert checked.location_status == "not_in_diff"
        assert checked.severity == "CRITICAL"  # labelled, never silently removed

    def test_an_invented_snippet_is_flagged(self):
        [checked] = verify_findings(
            [issue(code_snippet="eval(request.args['cmd'])\nos.system(cmd)")], DIFF
        )
        assert checked.location_status == "verified"
        assert checked.snippet_in_diff is False

    def test_no_line_means_file_only(self):
        [checked] = verify_findings([issue(line=None)], DIFF)
        assert checked.location_status == "file_only"

    def test_a_unique_suffix_path_is_accepted(self):
        [checked] = verify_findings([issue(file="db.py")], DIFF)
        assert checked.location_status == "verified"

    def test_the_model_cannot_mark_its_own_finding_verified(self):
        raw = {
            "file": "nowhere.py", "severity": "LOW", "category": "QUALITY",
            "issue": "x", "suggestion": "y",
            "location_status": "verified", "snippet_in_diff": True,
            "suggestion_verified": True,
        }
        parsed = Issue(**raw)
        assert parsed.location_status == "unchecked"
        assert parsed.snippet_in_diff is None
        assert parsed.suggestion_verified is False

    def test_stored_labels_survive_the_response_model(self):
        [checked] = verify_findings([issue(file="app/payments.py")], DIFF)
        structured = build_structured_review(
            summary="s", issues=[checked], folder_tree={},
            verification=verification_summary([checked]),
        )
        payload = {
            **structured,
            "issues": [i.model_dump() for i in structured["issues"]],
        }
        response = ReviewResponse(**payload)
        assert response.issues[0].location_status == "not_in_diff"
        assert response.verification["not_in_diff"] == 1
        assert response.files_with_issues[0].issues[0].location_status == "not_in_diff"


# --------------------------------------------------------------------------
# Partial reviews are never presented as complete
# --------------------------------------------------------------------------

class TestReviewStatus:
    def test_full_coverage_with_every_agent_is_complete(self):
        structured = build_structured_review("s", [], {}, coverage={"truncated": False})
        assert structured["review_status"] == "complete"

    def test_a_truncated_diff_is_partial(self):
        structured = build_structured_review(
            "s", [], {}, coverage={"truncated": True, "coverage_percent": 40}
        )
        assert structured["review_status"] == "partial"

    def test_a_failed_agent_is_partial(self):
        structured = build_structured_review(
            "s", [], {}, agent_errors=[{"agent": "security", "error": "timeout"}]
        )
        assert structured["review_status"] == "partial"


# --------------------------------------------------------------------------
# Every attempt is recorded, however it ends
# --------------------------------------------------------------------------

def _context(head_sha: str = "abc123") -> dict:
    return {
        "pull_request": {"number": 1, "head_sha": head_sha, "title": "Add lookup"},
        "_files_with_patches": [],
    }


class FakeResponse:
    def __init__(self, content):
        self.content = content
        self.response_metadata = {}
        self.usage_metadata = None


async def _fake_llm(messages, **kwargs):
    if "executive summary" in str(messages):
        return FakeResponse("Summary.\nRecommendation: review it.")
    return FakeResponse(json.dumps([{
        "file": "app/db.py", "severity": "CRITICAL", "category": "SECURITY",
        "issue": "SQL injection", "suggestion": "Parameterise.", "line": 11,
    }]))


def _patched_pipeline(diff: str = DIFF, llm=_fake_llm):
    return (
        patch(
            "app.services.review_service.build_integration_context",
            AsyncMock(return_value=_context()),
        ),
        patch("app.services.review_service.gh.fetch_pr_diff", AsyncMock(return_value=diff)),
        patch("app.services.llm_service.get_llm"),
    )


async def _drain(gen) -> list[dict]:
    return [event async for event in gen]


class TestReviewRuns:
    @pytest.mark.asyncio
    async def test_a_completed_review_closes_its_run_and_links_the_review(self, user, repo):
        ctx, diff, llm = _patched_pipeline()
        with ctx, diff, llm as get_llm:
            get_llm.return_value.ainvoke = AsyncMock(side_effect=_fake_llm)
            events = await _drain(stream_review(user, repo, 1, "gho_testtoken"))

        assert events[-1]["event"] == "complete"
        payload = json.loads(events[-1]["data"])
        assert payload["issues"][0]["location_status"] == "verified"

        run = ReviewRun.get()
        assert run.status == "completed"
        assert run.review_id == payload["review_id"]
        assert run.head_sha == "abc123"
        assert run.finished_at is not None

    @pytest.mark.asyncio
    async def test_a_github_failure_is_recorded_as_failed(self, user, repo):
        from app.github import client as gh

        with patch(
            "app.services.review_service.build_integration_context",
            AsyncMock(side_effect=gh.GitHubError("boom")),
        ):
            events = await _drain(stream_review(user, repo, 1, "gho_testtoken"))

        assert events[-1]["event"] == "error"
        run = ReviewRun.get()
        assert run.status == "failed"
        assert run.error

    @pytest.mark.asyncio
    async def test_an_abandoned_stream_is_recorded_as_cancelled(self, user, repo):
        ctx, diff, llm = _patched_pipeline()
        with ctx, diff, llm as get_llm:
            get_llm.return_value.ainvoke = AsyncMock(side_effect=_fake_llm)
            gen = stream_review(user, repo, 1, "gho_testtoken")
            first = await gen.__anext__()
            assert first["event"] == "step"
            await gen.aclose()  # what the route does when the browser goes away

        run = ReviewRun.get()
        assert run.status == "cancelled"
        assert Review.select().count() == 0

    def test_a_run_alive_at_startup_was_interrupted(self, user, repo):
        ReviewRun.create(user=user, repository=repo, pr_number=3, status="running")
        _reconcile_interrupted_jobs()
        run = ReviewRun.get()
        assert run.status == "interrupted"
        assert "restarted" in run.error

    def test_attempts_are_listed_with_their_status(self, client, user, repo):
        ReviewRun.create(user=user, repository=repo, pr_number=3, status="interrupted",
                         error="The server restarted before this review finished.")
        sign_in(client, user)
        response = client.get(f"/reviews/attempts?repo_id={repo.id}&pr_number=3")
        assert response.status_code == 200
        assert response.json()[0]["status"] == "interrupted"


# --------------------------------------------------------------------------
# Spend caps and the kill switch
# --------------------------------------------------------------------------

class TestSpendCaps:
    def _start(self, client, repo):
        return client.post(
            "/reviews", json={"repo_id": repo.id, "pr_number": 1},
            headers={"X-CSRF-Token": CSRF},
        )

    def test_the_kill_switch_stops_new_reviews(self, client, user, repo, monkeypatch):
        monkeypatch.setattr(config, "REVIEWS_PAUSED", True)
        sign_in(client, user)
        response = self._start(client, repo)
        assert response.status_code == 503
        assert "paused" in response.json()["detail"]

    def test_the_kill_switch_stops_chat(self, client, user, repo, monkeypatch):
        review = Review.create(user=user, repository=repo, repo_full_name=repo.full_name,
                               pr_number=1, payload=json.dumps({"issues": []}))
        monkeypatch.setattr(config, "REVIEWS_PAUSED", True)
        sign_in(client, user)
        response = client.post(
            "/reviews/chat", json={"review_id": review.id, "message": "hi"},
            headers={"X-CSRF-Token": CSRF},
        )
        assert response.status_code == 503

    def test_the_per_user_cap_counts_failed_attempts(self, client, user, repo, monkeypatch):
        monkeypatch.setattr(config, "USER_DAILY_SPEND_LIMIT_USD", 1.0)
        ReviewRun.create(user=user, repository=repo, pr_number=1, status="failed",
                         cost_usd=1.2, finished_at=utcnow())
        sign_in(client, user)
        assert self._start(client, repo).status_code == 429

    def test_spend_older_than_a_day_does_not_count(self, client, user, repo, monkeypatch):
        monkeypatch.setattr(config, "USER_DAILY_SPEND_LIMIT_USD", 1.0)
        ReviewRun.create(user=user, repository=repo, pr_number=1, status="completed",
                         cost_usd=5.0, started_at=utcnow() - timedelta(hours=25))
        sign_in(client, user)
        budget = client.get("/reviews/budget").json()
        assert budget["user_spent_usd"] == 0
        assert budget["user_remaining_usd"] == 1.0

    def test_running_reviews_reserve_the_ceiling(self, client, user, repo, monkeypatch):
        monkeypatch.setattr(config, "USER_DAILY_SPEND_LIMIT_USD", 1.0)
        monkeypatch.setattr(config, "REVIEW_COST_CEILING_USD", 0.5)
        for _ in range(2):
            ReviewRun.create(user=user, repository=repo, pr_number=1, status="running")
        sign_in(client, user)
        assert self._start(client, repo).status_code == 429

    def test_the_total_cap_stops_everyone(self, client, user, repo, monkeypatch):
        monkeypatch.setattr(config, "TOTAL_DAILY_SPEND_LIMIT_USD", 2.0)
        someone = make_user(5151, "someone")
        ReviewRun.create(user=someone, pr_number=1, status="completed", cost_usd=2.5)
        sign_in(client, user)
        response = self._start(client, repo)
        assert response.status_code == 503
        assert "daily review budget" in response.json()["detail"]


# --------------------------------------------------------------------------
# Public repositories only; posting is explicit and can be turned off
# --------------------------------------------------------------------------

class TestAccessScope:
    def test_the_default_oauth_grant_is_public_only(self):
        from app.services.github_oauth_service import OAUTH_SCOPES

        assert "public_repo" in OAUTH_SCOPES.split()
        assert "repo" not in OAUTH_SCOPES.split()

    def test_connecting_a_private_repository_is_refused(self, client, user):
        sign_in(client, user)
        private = {
            "full_name": "tester/secret", "name": "secret", "private": True,
            "owner": {"login": "tester"}, "html_url": "https://github.com/tester/secret",
        }
        with patch("app.api.routes.repo_routes.gh.fetch_repo", AsyncMock(return_value=private)):
            response = client.post(
                "/repos/connect", json={"full_name": "tester/secret"},
                headers={"X-CSRF-Token": CSRF},
            )
        assert response.status_code == 403
        assert Repository.select().count() == 0

    def test_a_private_repo_connected_earlier_cannot_be_reviewed(self, client, user):
        legacy = make_repo(user, "legacy", private=True)
        sign_in(client, user)
        response = client.post(
            "/reviews", json={"repo_id": legacy.id, "pr_number": 1},
            headers={"X-CSRF-Token": CSRF},
        )
        assert response.status_code == 403

    def test_publishing_is_refused_when_posting_is_off(self, client, user, repo, monkeypatch):
        review = Review.create(user=user, repository=repo, repo_full_name=repo.full_name,
                               pr_number=1, payload=json.dumps({"issues": []}))
        monkeypatch.setattr(config, "ALLOW_GITHUB_POSTING", False)
        sign_in(client, user)
        response = client.post(f"/reviews/{review.id}/publish", headers={"X-CSRF-Token": CSRF})
        assert response.status_code == 403
        assert "Copy report" in response.json()["detail"]
        assert client.get("/reviews/budget").json()["posting_enabled"] is False

    @pytest.mark.asyncio
    async def test_posting_is_always_a_comment(self, user, repo):
        from app.services.review_service import post_review_to_github

        review = Review.create(user=user, repository=repo, repo_full_name=repo.full_name,
                               pr_number=1, payload=json.dumps({"issues": []}))
        with patch("app.services.review_service.gh.create_pr_review", AsyncMock()) as post:
            await post_review_to_github(review, "gho_testtoken")
        assert post.call_args.kwargs["event"] == "COMMENT"


# --------------------------------------------------------------------------
# Two accounts: nothing of A's is reachable from B
# --------------------------------------------------------------------------

class TestTwoAccountIsolation:
    @pytest.fixture
    def alice_data(self):
        alice = make_user(1001, "alice")
        repo = make_repo(alice)
        review = Review.create(
            user=alice, repository=repo, repo_full_name=repo.full_name, pr_number=4,
            head_sha="deadbeef", payload=json.dumps({"issues": [], "summary": "alice only"}),
            trace=json.dumps({"spans": []}),
        )
        AgentRun.create(review=review, agent="security")
        ReviewRun.create(user=alice, repository=repo, pr_number=4, status="completed",
                         review=review)
        return alice, repo, review

    def test_bob_sees_none_of_alices_data(self, client, alice_data):
        alice, repo, review = alice_data
        bob = make_user(1002, "bob")
        sign_in(client, bob)

        assert client.get("/repos").json()["repos"] == []
        assert client.get("/reviews").json() == []
        assert client.get("/reviews/attempts").json() == []
        assert client.get(f"/reviews/attempts?repo_id={repo.id}").status_code == 404
        assert client.get(f"/reviews/{review.id}").status_code == 404
        assert client.get(f"/ops/reviews/{review.id}/trace").status_code == 404
        assert client.get(f"/repos/{repo.id}/pulls").status_code == 404

        headers = {"X-CSRF-Token": CSRF}
        assert client.post(f"/reviews/{review.id}/publish", headers=headers).status_code == 404
        assert client.delete(f"/reviews/{review.id}", headers=headers).status_code == 404
        assert client.post(
            "/reviews/chat", json={"review_id": review.id, "message": "leak?"}, headers=headers
        ).status_code == 404
        assert client.get(f"/reviews/stream?repo_id={repo.id}&pr_number=4").status_code == 404

        # Nothing was changed on Alice's side by any of that.
        assert Review.get_by_id(review.id).user_id == alice.id

    def test_usage_is_scoped_to_the_caller(self, client, alice_data):
        bob = make_user(1003, "bob2")
        sign_in(client, bob)
        response = client.get("/ops/usage?days=30")
        assert response.status_code == 200
        body = json.dumps(response.json())
        assert "alice" not in body


# --------------------------------------------------------------------------
# Signing out and deleting an account
# --------------------------------------------------------------------------

class TestAccountLifecycle:
    def test_logout_invalidates_the_session_everywhere(self, client, user):
        sign_in(client, user)
        stolen = create_session_token(user)
        assert client.post("/auth/logout", headers={"X-CSRF-Token": CSRF}).status_code == 200

        other_device = TestClient(app)
        other_device.cookies.set(SESSION_COOKIE, stolen)
        assert other_device.get("/auth/me").status_code == 401

    def test_deleting_the_account_revokes_the_grant_and_erases_everything(
        self, client, user, repo
    ):
        review = Review.create(user=user, repository=repo, repo_full_name=repo.full_name,
                               pr_number=1, payload="{}")
        AgentRun.create(review=review, agent="security")
        ReviewRun.create(user=user, repository=repo, pr_number=1, status="completed",
                         review=review)
        sign_in(client, user)

        with patch("app.api.routes.auth_routes.revoke_grant", AsyncMock(return_value=True)) as revoke:
            response = client.delete("/auth/account", headers={"X-CSRF-Token": CSRF})

        assert response.status_code == 200
        revoke.assert_awaited_once_with("gho_testtoken")
        for model in (User, Repository, Review, AgentRun, ReviewRun):
            assert model.select().count() == 0, model.__name__
        assert client.get("/auth/me").status_code == 401

    def test_deletion_still_erases_data_when_github_is_unreachable(self, client, user, repo):
        sign_in(client, user)
        with patch(
            "app.api.routes.auth_routes.revoke_grant",
            AsyncMock(side_effect=RuntimeError("network down")),
        ):
            response = client.delete("/auth/account", headers={"X-CSRF-Token": CSRF})
        assert response.status_code == 200
        assert User.select().count() == 0


# --------------------------------------------------------------------------
# Raw diffs and secrets never reach the logs
# --------------------------------------------------------------------------

class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        fields = getattr(record, "fields", None)
        self.lines.append(f"{record.getMessage()} {fields or ''}")


class TestLogHygiene:
    @pytest.mark.asyncio
    async def test_a_full_review_logs_no_diff_content_and_no_token(self, user, repo):
        capture = _Capture()
        watched = [logging.getLogger(), logging.getLogger("codearmor"),
                   logging.getLogger("codearmor.audit")]
        levels = [log.level for log in watched]
        for log in watched:
            log.addHandler(capture)
            log.setLevel(logging.DEBUG)
        try:
            ctx, diff, llm = _patched_pipeline()
            with ctx, diff, llm as get_llm:
                get_llm.return_value.ainvoke = AsyncMock(side_effect=_fake_llm)
                events = await _drain(stream_review(user, repo, 1, "gho_testtoken"))
        finally:
            for log, level in zip(watched, levels):
                log.removeHandler(capture)
                log.setLevel(level)

        assert events[-1]["event"] == "complete"
        assert capture.lines, "expected the review to log something"
        joined = "\n".join(capture.lines)
        assert "SECRET_DIFF_MARKER_9F3" not in joined
        assert "SELECT * FROM users" not in joined
        assert "gho_testtoken" not in joined


class TestStaleness:
    def _review(self, user, repo):
        return Review.create(user=user, repository=repo, repo_full_name=repo.full_name,
                             pr_number=2, head_sha="old111", payload="{}")

    def test_a_review_of_an_older_commit_is_stale(self, client, user, repo):
        review = self._review(user, repo)
        sign_in(client, user)
        pr = {"head": {"sha": "new222"}, "state": "open", "merged": False}
        with patch("app.api.routes.review_routes.gh.fetch_pull_request", AsyncMock(return_value=pr)):
            body = client.get(f"/reviews/{review.id}/freshness").json()
        assert body["stale"] is True
        assert body["current_head_sha"] == "new222"

    def test_a_review_of_the_current_head_is_fresh(self, client, user, repo):
        review = self._review(user, repo)
        sign_in(client, user)
        pr = {"head": {"sha": "old111"}, "state": "closed", "merged": True}
        with patch("app.api.routes.review_routes.gh.fetch_pull_request", AsyncMock(return_value=pr)):
            body = client.get(f"/reviews/{review.id}/freshness").json()
        assert body["stale"] is False
        assert body["pr_state"] == "merged"

    def test_github_being_down_is_unknown_not_fresh(self, client, user, repo):
        from app.github import client as gh

        review = self._review(user, repo)
        sign_in(client, user)
        with patch(
            "app.api.routes.review_routes.gh.fetch_pull_request",
            AsyncMock(side_effect=gh.GitHubError("down")),
        ):
            body = client.get(f"/reviews/{review.id}/freshness").json()
        assert body["stale"] is None

    def test_another_user_cannot_probe_freshness(self, client, user, repo):
        review = self._review(user, repo)
        sign_in(client, make_user(3131, "probe"))
        assert client.get(f"/reviews/{review.id}/freshness").status_code == 404
