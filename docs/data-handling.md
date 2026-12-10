# What happens to your code and data

This is the plain-language version, written for someone deciding whether to
try CodeArmor on their pull request.

## Before you sign in

The sample reports on the home page are built from two synthetic pull
requests stored in this repository. Opening them sends nothing anywhere.

## When you sign in

CodeArmor asks GitHub for `read:user` and `public_repo`. That lets it see your
public profile and read public repositories, and post a comment on a public
pull request if you ask it to. It cannot read private repositories, and it
refuses to connect one.

**Stored:** your GitHub user id, login, display name and avatar URL, and an
access token, encrypted at rest.

## When you connect a repository

**Stored:** its name, owner, default branch, description, language, star and
open pull request counts. Nothing from its files.

## When you run a review

**Sent outside CodeArmor:** the pull request's diff, its title and
description, and the list of changed files go to
[OpenRouter](https://openrouter.ai), which relays them to the provider of the
configured model. That happens once per reviewer, so six times, plus one
summary call that sees the findings rather than the diff. CodeArmor asks
OpenRouter to route only to providers that do not store or train on prompts
(`data_collection: deny`). You are shown this before your first review.

**Not stored:** the diff itself. It is held in memory while the review runs
and then discarded. It is never written to disk or to the logs.

**Stored:** the review: verdict, gates, summary, findings and the cost and
timing of each reviewer. **Findings quote short snippets of the code they are
about, and suggested fixes contain code**, so a saved review does contain
fragments of the pull request. They stay until you delete the review or your
account.

**Also stored:** a record of each attempt (started, finished, failed or
interrupted) and what it cost, used for the spending limits.

## When you post a review

Only if you click **Post as comment**. CodeArmor posts the report to the pull
request as a comment under your GitHub identity. It never approves or requests
changes. You can instead use **Copy report** and paste it yourself.

## Deleting things

- **A review:** delete it from the report. Its findings, snippets and trace go
  with it.
- **A repository:** disconnecting it deletes its reviews too.
- **Everything:** *Delete account* in the account menu revokes CodeArmor's
  GitHub access and deletes your user, repositories, reviews, traces and
  attempt records. It cannot be undone.
- **Access only:** revoke CodeArmor under GitHub → Settings → Applications →
  Authorized OAuth Apps at any time. Your next request to CodeArmor will ask
  you to sign in again.

## Logs

Server logs record request ids, timings, your user id and the ids of the
repositories and reviews involved, for debugging and abuse prevention. They do
not contain diffs, code, tokens or review text.

## Feedback

The feedback link opens a public GitHub issue form. Describe the problem in
words, and please do not paste code from a repository that is not public.
