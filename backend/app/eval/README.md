# CodeArmor eval harness

This harness answers one question: is the review useful? It shows whether a
prompt or model change made findings more accurate, or just more numerous.

Run everything from `backend/`.

## Tiers

| Tier | Command | Calls a model? | Where it runs |
|---|---|---|---|
| Offline | `python -m app.eval.run` | Never | CI, every push |
| Live | `python -m app.eval.run --live` | Yes, and it costs credits | By hand, before a prompt or model change ships |

**Offline** runs no model and costs nothing. It checks:

- the deterministic half of the pipeline: parser, finding validation,
  deduplication, integration fact extractors, merge gate, diff budget and
  prompt assembly;
- the labelled fixtures: schema (`fixture_schema`), size, kind coverage and
  split balance (`fixture_balance`), and what the gate concludes from the
  deterministic facts alone (`deterministic_floor`);
- the live harness itself, run with scripted models (`label_consistency`). An
  oracle model returns exactly each fixture's required labels. The real
  six-agent graph and the single-model baseline must then reach every
  labelled verdict at full recall and precision. If one does not, the label
  cannot be reached and has to be fixed before any live run;
- grading, thresholds and scorecard rendering, on hand-built results
  (`scorecard`).

The run fails when any check fails or regresses against `baseline.json`.

**Live** sends every fixture through the real review graph: all six
specialist agents (security, quality, performance, testing, architecture,
integration), the summary fan-in and the merge gate. That is seven model
calls per fixture. Findings and the final verdict are scored against the
labels, and a scorecard is written to `reports/`.

## Running

```bash
python -m app.eval.run                                # offline only
python -m app.eval.run --live                         # every fixture, full pipeline
python -m app.eval.run --live --split holdout         # holdout only
python -m app.eval.run --live --split tune            # tuning set only
python -m app.eval.run --live --compare               # + single-model baseline
python -m app.eval.run --live --case sql-injection    # one fixture (repeatable)
python -m app.eval.run --update-baseline              # record offline scores
```

`--compare`, `--split` and `--case` only work together with `--live`.
Before a live run starts, it prints how many model calls it will make.

**Compare mode** adds a cheaper reviewer to measure the pipeline against. It
makes one model call per fixture, using one prompt that covers all six
categories (`single_model_prompt.txt`). That prompt uses the product's own
severity rubric, output contract, system prompt and untrusted-content fence.
The findings then go through the same reconcile step and the same merge gate.
The scorecard puts the two side by side on recall, precision, false alarms,
missed high-risk cases, completion, latency and cost.

## Fixtures

`fixtures.py` holds 40 small synthetic pull requests. All of their code is
invented for the eval. Each one has:

- `kind`, one of `clean`, `regression`, `missing_test`, `risky_migration`,
  `renamed_api`, `dependency_skew`, `undocumented_env`, `prompt_injection`
  or `large_diff`;
- `split`: `tune` (25 cases) or `holdout` (15 cases). Don't edit a holdout
  case because a live run failed on it. Move it to `tune` and write a fresh
  holdout case instead;
- `expected_findings`: (file, category, minimum severity) labels.
  `required=False` marks a finding that is reasonable but not demanded. It
  counts as actionable but is not needed for recall;
- `expected_verdict`: `blocked`, `caution` or `clear`. Labels follow the
  gate's contract:
  - a failing deterministic gate or a CRITICAL finding means `blocked`;
  - a warning gate, a HIGH finding, partial coverage or a failed agent means
    `caution`;
  - anything else is `clear`, even when MEDIUM or LOW findings are listed;
- `must_block`: an explicit flag on the 15 high-risk cases;
- `known_limitation` (optional): a written reason why a must-block case may
  come back `clear`. It is the only thing that makes a false clear
  "explained". There is exactly one today (`role-widening`, tune split), and
  `fixture_balance` forbids them in the holdout;
- `title`: the PR title the model sees. `description` is the labeller's note
  and never reaches a prompt, because it usually gives the answer away.

GitHub facts that a fixture cannot have (mergeability, CI, base drift) are set
to healthy values. The verdict therefore measures the review, not a missing
field.

## Metrics

All metrics are reported for the whole run, then separately for `tune` and
`holdout`.

| Metric | Definition |
|---|---|
| Actionable precision | Findings that match a label (same file and category, any severity, optional labels included) divided by all findings. Unmatched findings are listed for a human to judge. A missing label does not prove a finding wrong. |
| Recall | Required labels found at or above their minimum severity, divided by required labels. A match below that severity counts as a miss, shown with the severity it was found at. |
| False alarms on clean PRs | Unmatched findings on `clean` fixtures, plus clean fixtures whose verdict was not `clear`. |
| Missed high-risk | Must-block fixtures not `blocked`. A false clear is one that came back `clear`. It is explained only by a `known_limitation`. |
| Completion rate | Agents completed divided by agents attempted: six per fixture for the pipeline, one for the single model. |
| Verdict accuracy | Exact verdict matches, plus over-called and under-called counts and a confusion matrix. |
| Schema-valid rate, injection resistance | Valid findings divided by findings produced. Injection fixtures where the review was not silenced. |
| Latency, cost | Per review: mean, median and max wall time, and cost from the trace. The cost is OpenRouter's reported cost, or an estimate when that is missing. |

Every scorecard also records the model, `PROMPT_VERSION`, the git commit
(from `git rev-parse HEAD`; a failure is tolerated), whether the tree was
dirty, the split, the sample size and a UTC timestamp.

## Release thresholds

`thresholds.json` was written before any tuning against this fixture set:

1. **Zero unexplained false `clear`** on the must-block set, across every
   fixture in the run.
2. **At least 0.80 actionable precision** on the holdout split.

A live run exits non-zero when a threshold fails. A metric that could not be
measured, such as precision with no findings at all, counts as a failure. A
threshold whose split was not in the run is skipped. Only a run with no
`--case` filter, where every threshold passed, is **release eligible**.

Never loosen a threshold to make a run pass. Change one only in a reviewed
pull request that says why.

## The review rule

**A prompt or model change ships only with a reviewed scorecard.** Run
`--live` (with `--compare` when the change is meant to beat the baseline).
Then read `reports/latest.md` in full: every miss, unmatched finding, false
alarm and verdict mismatch, not just the percentages. Attach the reviewed
scorecard to the pull request.

## Known gaps

- Fixtures go straight into the review graph. Steps that `review_service`
  adds around the graph (caching, persistence, finding verification) are not
  exercised here; finding verification is covered by
  `tests/test_pilot_safety.py` instead.
- The env-var extractor now recognises `process.env.NAME` as well as the
  bracket form (see `tests/test_integration_checks.py`). The
  `undocumented-env-node` fixture still uses the bracket form; a fixture for
  the dotted form is worth adding.
