"""The evaluation harness.

Without this, every prompt edit is an unmeasured change to product behaviour:
you cannot tell whether a rewrite found more real problems or just more
problems. That is the difference between a tool you can tune and one you
change on vibes.

Two tiers, because they have very different costs:

**Offline** (`python -m app.eval.run`) needs no model call and no credits, so
it runs in CI on every push. It scores the deterministic half of the pipeline
(JSON parsing, finding validation, severity normalisation, deduplication, the
integration fact extractors, the merge gate, diff budgeting, prompt assembly),
validates the labelled fixture set, and drives the whole live harness with
scripted models so the grading code is proven before a paid run.

**Live** (`python -m app.eval.run --live`) runs the real review pipeline - all
six specialist agents, the summary fan-in and the merge gate - over every
fixture and scores findings and verdicts against the labels. `--compare` adds
a single-model, single-prompt baseline over the same fixtures. A live run
writes a JSON and a markdown scorecard and fails when a release threshold in
`thresholds.json` fails. It costs credits, so it is opt-in.

See README.md in this directory for how to run each tier and what every
metric means.
"""
