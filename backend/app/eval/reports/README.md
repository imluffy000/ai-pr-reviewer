# Eval scorecards

`python -m app.eval.run --live` writes two files here for every run, plus a
copy of the newest pair:

| File | What it is |
|---|---|
| `scorecard-<UTC timestamp>-<split>.json` | Every metric, per split and per mode, and every graded case with its findings. For tooling and for diffing two runs. |
| `scorecard-<UTC timestamp>-<split>.md` | The same run for a human: run metadata, the release thresholds and whether they passed, the scores table, then every must-block outcome, missed expected finding, unmatched finding, clean-PR false alarm, verdict mismatch, agent failure and injection result. |
| `latest.json`, `latest.md` | Copies of the newest pair. |

Each scorecard records the model, the prompt version (`PROMPT_VERSION`), the
git commit (and whether the working tree was dirty), the split, the sample size
and the UTC timestamp, so a score can always be tied back to what produced it.
With `--compare` it also records the single-model prompt version and a
pipeline-versus-single-model table.

## Reading one

Read the lists, not just the percentages. An *unmatched* finding has no label;
it may be noise or it may be a real problem the labels missed. Judge each one,
and if it is real, add a label to the fixture (on a `tune` case) rather than
arguing with the score.

A scorecard is **release eligible** only when it covers a whole split (no
`--case` filter) and every threshold in `../thresholds.json` passed rather
than being skipped. A tune-only run skips the holdout precision threshold, so
it is never release eligible.

## Committing

Generated scorecards are git-ignored (see `.gitignore`): they are large and
change on every run. The review rule is that a prompt or model change ships
with a scorecard a human has read, so attach the reviewed `.md` to that pull
request, or force-add it (`git add -f app/eval/reports/<file>.md`) when it
should stay in the repository as the new reference.
