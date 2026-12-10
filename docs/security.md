# Security model

CodeArmor signs people in with GitHub, reads their pull requests, sends the
diffs to a model provider, and can post a comment back. The asset worth
protecting is other people's source code and the GitHub access that reaches
it. This page states what is in place, what is deliberately limited for the
pilot, and what has to happen before the limits are lifted.

## Pilot scope: public repositories only

| Control | Setting | Where |
|---|---|---|
| OAuth scope | `read:user public_repo` | `GITHUB_OAUTH_SCOPES`, `github_oauth_service.py` |
| Private repositories | refused at connect, review and publish | `ALLOW_PRIVATE_REPOS=false`, `access_policy.py` |
| Posting to GitHub | explicit click, comment only, can be turned off | `ALLOW_GITHUB_POSTING`, `access_policy.py` |
| Spend | per-user and total 24h caps, kill switch | `USER_DAILY_SPEND_LIMIT_USD`, `TOTAL_DAILY_SPEND_LIMIT_USD`, `REVIEWS_PAUSED` |

`public_repo` still lets CodeArmor post a comment on a public pull request,
which is the only write it ever makes. It never submits `APPROVE` or
`REQUEST_CHANGES`: an approval can satisfy branch protection, and the text
that drives a review is written by whoever opened the pull request.

A repository connected under an older, broader grant is checked again before
every review and publish, so narrowing the scope takes effect for existing
connections too.

## Before accepting private repositories

The classic `repo` scope grants read **and write** on every repository a user
can reach, as a long-lived token stored by this service. That is too much to
hold. Private repositories wait for a GitHub App:

1. **Create a GitHub App** with only these repository permissions:
   - Contents: read
   - Pull requests: read and write (write only if posting stays enabled)
   - Metadata: read (mandatory)
   - Checks and Commit statuses: read (for the CI gate)
   No organisation or account permissions. Webhooks off unless needed.
2. **Per-repository installation.** Users install the app on chosen
   repositories; CodeArmor reads only those.
3. **Short-lived tokens.** Mint an installation token per review (1 hour
   lifetime) instead of storing a user token. Keep the user OAuth token only
   for identity, with `read:user` scope.
4. **Verify the permissions** in a test installation: call each endpoint the
   pipeline uses and confirm that a repository the app is not installed on
   returns 404, and that a write outside `pull_requests` is refused.
5. **Test uninstall and revocation:** uninstall the app and confirm reviews of
   that repository fail closed with a clear message; suspend it and confirm
   the same; revoke the user grant and confirm the session ends.
6. Only then set `ALLOW_PRIVATE_REPOS=true`.

## Authentication and sessions

- GitHub OAuth authorization-code flow with a signed, short-lived, single-use
  `state` cookie
- Session JWT in an `httpOnly`, `Secure` cookie; `iss`, `aud`, `iat` and `exp`
  required; algorithm pinned to HS256
- Signing out bumps the user's `session_version`, invalidating every cookie
  ever issued to them, not only the one in this browser
- Double-submit CSRF plus an `Origin` allowlist on every state-changing request
- Production refuses to start with a default or short `SESSION_SECRET`, a
  missing `TOKEN_ENCRYPTION_KEY`, an `http://` URL, a plaintext CORS origin,
  or `SameSite=None` without `Secure`

**Cross-site cookies.** When the frontend and API are on different sites (for
example `*.pages.dev` and an API host), the session cookie must be
`SameSite=None; Secure`, and browsers that block third-party cookies (Safari
by default) may drop it. Serving both from one registrable domain
(`app.example.com` and `api.example.com`) with `COOKIE_SAMESITE=lax` avoids
that and is the recommended production setup.

## Isolation between accounts

Every query is scoped to the signed-in user, and anything belonging to another
account answers 404 rather than 403. `tests/test_pilot_safety.py` signs in as
two users and checks that the second cannot list, read, stream, trace, chat
about, publish, delete or probe the freshness of the first one's
repositories, reviews and attempts.

## Tokens at rest

- GitHub tokens are encrypted with Fernet under `TOKEN_ENCRYPTION_KEY`,
  separate from `SESSION_SECRET`, so rotating one does not break the other
- `MultiFernet` rotation: set `TOKEN_ENCRYPTION_KEY_OLD`, run
  `python -m app.scripts.reencrypt_tokens`
- If ciphertext ever leaks (for example a committed database file), revoke the
  OAuth grant on GitHub first, rotate `GITHUB_CLIENT_SECRET`, `SESSION_SECRET`
  and `TOKEN_ENCRYPTION_KEY`, then run `python -m app.scripts.reset_exposed_tokens`.
  Re-encrypting is not a remedy: the attacker already has the old ciphertext.

## Prompt injection

- A system message states the instruction hierarchy, and agents report
  embedded directives as findings rather than follow them
- The diff goes in a user message inside a fence tagged with a per-request
  nonce the author cannot forge
- Suspected injection downgrades a `clear` verdict to `caution`
- Findings cannot mark themselves verified: verification fields are stripped
  from model output and set only by the deterministic verifier
- Posting is always a comment and always an explicit user action

## What the report claims

- The merge gate is deterministic. Missing coverage or a reviewer that did not
  finish is a warning, so such a review is never `clear`, and it is labelled
  `partial`
- Every finding is checked against the real diff: whether its file is in the
  pull request, whether its line is inside a changed hunk, and whether the
  quoted code exists. Unchecked findings are labelled, not hidden
- Suggested fixes are never compiled or run, and the report says so
- A saved review is of one commit; when the pull request has moved on, it is
  marked `stale`
- An attempt that ends without a report (failure, abandoned tab, server
  restart) is recorded and shown as such, with a safe retry

## Logs

Every log record passes a redaction filter for GitHub tokens, Fernet
ciphertext, `sk-` keys and `Authorization` headers. Diffs are never logged:
`tests/test_pilot_safety.py` runs a full review with a marker in the diff and
asserts that neither the marker, the code, nor the token reaches any log
record, before redaction, at debug level.

## Known limitations

- Reviews run in-process. A restart interrupts them; they are recorded as
  interrupted and can be rerun, but they are not resumed. Durable jobs come
  before opening sign-ups widely
- Rate limits are in-process and correct only for a single instance
- Chat messages are rate limited and stopped by the kill switch, but their
  cost is not yet counted toward the spend caps
