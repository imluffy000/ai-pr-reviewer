# Security policy

CodeArmor holds GitHub access tokens for its users and reads their pull
requests, so a vulnerability here can expose other people's code. Thank you
for reporting one privately.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting:
**Security → Advisories → Report a vulnerability** on this repository.

Please do not open a public issue, pull request or discussion for a security
problem, and do not include real tokens, private code or personal data in the
report. A minimal reproduction against your own test account is ideal.

You can expect an acknowledgement within 5 working days and an assessment
within 14. Fixes for confirmed issues are released before details are made
public, and reporters are credited unless they ask not to be.

## In scope

- The FastAPI backend in `backend/` and the React frontend in `frontend/`
- Authentication, sessions, CSRF and cross-user isolation
- Handling of GitHub tokens, including storage and revocation
- Prompt injection that changes what CodeArmor posts to GitHub or reports as a verdict
- Leakage of diffs, tokens or other users' data through logs, errors or responses

## Out of scope

- Findings or verdicts that are simply wrong. Those are product bugs; report
  them with the feedback form, describing the problem rather than pasting code.
- Denial of service through volume, and rate limits being reachable
- Vulnerabilities in GitHub, OpenRouter or model providers themselves
- Self-hosted deployments running with `ENVIRONMENT=development` or with the
  production safety checks removed

## Supported versions

Only the latest commit on `main` is supported.

## How the service is protected

The controls, the threat model and the current limitations are described in
[docs/security.md](docs/security.md). What happens to code and personal data
is in [docs/data-handling.md](docs/data-handling.md).
