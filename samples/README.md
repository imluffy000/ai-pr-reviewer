# Sample pull requests

Two small, synthetic pull requests that show what CodeArmor does with a change
it should clear and a change it should block. All code here is invented for
the demo.

| File | Pull request | Expected verdict | Why |
|---|---|---|---|
| `clean-pr.diff` | Fix off-by-one in pagination | `clear` | A focused fix with tests; one low-severity note |
| `blocked-pr.diff` | Add user search endpoint | `blocked` | SQL injection, a removed route, and a destructive migration |

They are used in two places:

1. **Sample reports before sign-in.** `backend/app/scripts/build_sample_reports.py`
   runs both diffs through the real integration analysers, merge gate, finding
   verification and report builder, and writes `frontend/src/samples/*.json`.
   Rerun it after changing the report shape:

   ```bash
   cd backend
   python -m app.scripts.build_sample_reports
   ```

2. **A public demo repository** that pilot users can review for real.

## Publishing the demo repository

This needs a GitHub account, so it is not automated. Use a public repository,
for example `<you>/codearmor-demo`.

```bash
mkdir codearmor-demo && cd codearmor-demo && git init -b main

# Base state: the files as they were before each pull request.
mkdir -p app/routes migrations tests
cat > app/pagination.py <<'PY'
"""Page arithmetic for list endpoints."""


def page_bounds(page: int, per_page: int, total: int) -> tuple[int, int]:
    """Return the [start, end) slice for a 1-based page number."""
    if page < 1 or per_page < 1:
        raise ValueError("page and per_page must be positive")
    start = page * per_page
    end = start + per_page
    return start, end
PY
cat > app/routes/users.py <<'PY'
from fastapi import APIRouter

from app.db import db

router = APIRouter()


@router.get("/users/{user_id}")
def get_user(user_id: int):
    return db.fetch_one("SELECT id, name FROM users WHERE id = ?", (user_id,))


@router.post("/users")
def create_user(payload: dict):
    return db.insert("users", payload)
PY
git add . && git commit -m "Initial demo code"
git remote add origin https://github.com/<you>/codearmor-demo.git
git push -u origin main

# One branch per pull request, each applying one sample diff.
git checkout -b fix/pagination main
git apply /path/to/CodeArmor/samples/clean-pr.diff
git add . && git commit -m "Fix off-by-one in pagination" && git push -u origin fix/pagination

git checkout -b feature/search main
git apply /path/to/CodeArmor/samples/blocked-pr.diff
git add . && git commit -m "Add user search endpoint" && git push -u origin feature/search
```

Then open one pull request from each branch into `main` on GitHub. If
`git apply` reports whitespace differences in the base files, recreate them
exactly from the context lines in the diffs.

A live review of the demo will not match the sample JSON word for word: the
samples use fixed findings, while a live review uses the model. The verdicts
should match, because both blocking conditions in `blocked-pr.diff` (the
removed route and the destructive migration) are caught by the deterministic
gate, without the model.
