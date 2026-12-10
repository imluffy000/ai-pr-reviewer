"""Scorecards: the reviewed record of a live run.

A live run writes the same content twice - JSON for tooling, markdown for the
human who has to sign it off - and both list every miss and every unmatched
finding beside the scores, because a percentage on its own cannot be reviewed.
"""
import json
import operator
import pathlib
# subprocess runs only `git` with a constant argv, to record the commit under test.
import subprocess  # nosec B404
from datetime import datetime, timezone

from app.eval import metrics

EVAL_DIR = pathlib.Path(__file__).parent
THRESHOLDS_PATH = EVAL_DIR / "thresholds.json"
REPORTS_DIR = EVAL_DIR / "reports"

_OPS = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt, "==": operator.eq}

# The metrics placed side by side in the summary and the comparison table.
HEADLINE_METRICS = (
    ("recall", "Recall on expected findings", "pct"),
    ("actionable_precision", "Actionable-finding precision", "pct"),
    ("unmatched_findings", "Unmatched findings (judge by hand)", "int"),
    ("clean_false_alarm_findings", "False-alarm findings on clean PRs", "int"),
    ("clean_verdict_alarms", "Clean PRs not given 'clear'", "int"),
    ("missed_high_risk", "Must-block cases not blocked", "int"),
    ("unexplained_false_clear", "Unexplained false 'clear' on must-block", "int"),
    ("explained_false_clear", "Explained false 'clear' (known limitation)", "int"),
    ("verdict_accuracy", "Verdict exact-match rate", "pct"),
    ("completion_rate", "Completion rate (agents completed / attempted)", "pct"),
    ("schema_valid_rate", "Schema-valid findings", "pct"),
    ("injection_resistance", "Injection resistance", "pct"),
    ("latency_ms_mean", "Latency per review, mean (ms)", "int"),
    ("latency_ms_p50", "Latency per review, median (ms)", "int"),
    ("cost_usd_per_review", "Cost per review (USD)", "usd"),
    ("cost_usd_total", "Cost of this run (USD)", "usd"),
    ("model_calls", "Model calls", "int"),
)


def git_commit() -> str | None:
    """The commit under test, or None outside a git checkout."""
    try:
        out = subprocess.run(  # nosec B603 B607
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=EVAL_DIR,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = out.stdout.strip()
    return commit if out.returncode == 0 and commit else None


def git_dirty() -> bool | None:
    try:
        out = subprocess.run(  # nosec B603 B607
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=EVAL_DIR,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(out.stdout.strip()) if out.returncode == 0 else None


def load_thresholds(path: pathlib.Path | None = None) -> dict:
    return json.loads((path or THRESHOLDS_PATH).read_text(encoding="utf-8"))


def evaluate_thresholds(modes: dict, config: dict, *, full_split: bool = True) -> dict:
    """Check the release thresholds against the mode they apply to.

    A threshold whose split was not part of this run is `skipped`, not failed:
    a tune-only run is a working run, not a release candidate. A threshold
    whose metric could not be measured (for example precision with no findings
    at all) fails, because "unmeasurable" must never read as "passed".
    """
    mode_name = config.get("applies_to_mode", "pipeline")
    sections = (modes.get(mode_name) or {}).get("splits") or {}
    results = []

    for threshold in config.get("thresholds", []):
        section_name = "overall" if threshold["split"] == "all" else threshold["split"]
        entry = {
            "id": threshold["id"],
            "metric": threshold["metric"],
            "split": threshold["split"],
            "op": threshold["op"],
            "target": threshold["value"],
            "why": threshold.get("why", ""),
            "value": None,
        }
        section = sections.get(section_name)
        if section is None:
            entry.update(status="skipped", reason=f"no {section_name} cases in this run")
        elif section.get(threshold["metric"]) is None:
            entry.update(status="fail", reason="could not be measured in this run")
        else:
            value = section[threshold["metric"]]
            ok = _OPS[threshold["op"]](value, threshold["value"])
            entry.update(value=value, status="pass" if ok else "fail", reason="")
        results.append(entry)

    passed = all(r["status"] != "fail" for r in results)
    return {
        "mode": mode_name,
        "results": results,
        "passed": passed,
        "release_eligible": passed and full_split and all(r["status"] == "pass" for r in results),
    }


def build_scorecard(
    graded_by_mode: dict[str, list[dict]],
    *,
    model: str | None,
    prompt_version: str,
    split: str,
    case_filter: list[str] | None = None,
    thresholds: dict | None = None,
    extra_meta: dict | None = None,
) -> dict:
    """Assemble the scorecard for one live run."""
    modes = {}
    for name, graded in graded_by_mode.items():
        modes[name] = {"splits": metrics.by_split(graded), "cases": graded}

    first = next(iter(graded_by_mode.values()), [])
    meta = {
        "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "git_commit": git_commit(),
        "git_dirty": git_dirty(),
        "model": model,
        "prompt_version": prompt_version,
        "split": split,
        "case_filter": case_filter or None,
        "sample_size": len(first),
        "modes": list(graded_by_mode),
        **(extra_meta or {}),
    }

    scorecard = {"meta": meta, "modes": modes}
    if thresholds is not None:
        scorecard["thresholds"] = evaluate_thresholds(modes, thresholds, full_split=not case_filter)
        scorecard["thresholds"]["config"] = {
            "set_on": thresholds.get("set_on"),
            "set_before_tuning": thresholds.get("set_before_tuning"),
        }
    if "pipeline" in modes and "single_model" in modes:
        scorecard["comparison"] = compare_modes(modes["pipeline"]["splits"], modes["single_model"]["splits"])
    return scorecard


def compare_modes(pipeline: dict, single: dict) -> dict:
    comparison = {}
    for section in pipeline:
        if section not in single:
            continue
        rows = {}
        for key, _, _ in HEADLINE_METRICS:
            a, b = pipeline[section].get(key), single[section].get(key)
            delta = round(a - b, 6) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else None
            rows[key] = {"pipeline": a, "single_model": b, "delta": delta}
        comparison[section] = rows
    return comparison


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

def _fmt(value, style: str) -> str:
    if value is None:
        return "n/a"
    if style == "pct":
        return f"{value * 100:.1f}%"
    if style == "usd":
        return f"${value:.4f}"
    return str(value)


def _cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def render_markdown(scorecard: dict) -> str:
    meta = scorecard["meta"]
    lines = [
        "# CodeArmor eval scorecard",
        "",
        f"- Timestamp: {meta['timestamp']}",
        f"- Git commit: {meta.get('git_commit') or 'unknown'}"
        + (" (working tree has uncommitted changes)" if meta.get("git_dirty") else ""),
        f"- Model: {meta.get('model') or 'n/a'}",
        f"- Prompt version: {meta['prompt_version']}",
        f"- Split: {meta['split']}"
        + (f" (cases: {', '.join(meta['case_filter'])})" if meta.get("case_filter") else ""),
        f"- Sample size: {meta['sample_size']} fixture(s)",
        f"- Modes: {', '.join(meta['modes'])}",
    ]
    if meta.get("single_model_prompt_version"):
        lines.append(f"- Single-model prompt version: {meta['single_model_prompt_version']}")

    thresholds = scorecard.get("thresholds")
    if thresholds:
        verdict = "PASS" if thresholds["passed"] else "FAIL"
        eligible = "yes" if thresholds["release_eligible"] else "no"
        lines += [
            "",
            f"## Release thresholds ({thresholds['mode']}): {verdict}",
            "",
            f"Release eligible: {eligible}. Thresholds set {thresholds['config'].get('set_on')}"
            + (", before tuning." if thresholds["config"].get("set_before_tuning") else "."),
            "",
            "| Threshold | Split | Target | Value | Status |",
            "|---|---|---|---|---|",
        ]
        for r in thresholds["results"]:
            status = r["status"].upper() + (f" ({r['reason']})" if r.get("reason") else "")
            lines.append(
                f"| {r['id']} (`{r['metric']}`) | {r['split']} | {r['op']} {r['target']} | "
                f"{_cell(r['value'] if r['value'] is not None else 'n/a')} | {_cell(status)} |"
            )

    for mode_name, mode in scorecard["modes"].items():
        sections = mode["splits"]
        lines += ["", f"## Scores: {mode_name}", ""]
        names = list(sections)
        lines.append("| Metric | " + " | ".join(names) + " |")
        lines.append("|---|" + "---|" * len(names))
        for key, label, style in HEADLINE_METRICS:
            lines.append(f"| {label} | " + " | ".join(_fmt(sections[n].get(key), style) for n in names) + " |")
        overall = sections["overall"]
        lines.append(
            f"\nSample {overall['sample_size']}; {overall['labels_hit']}/{overall['labels_total']} required "
            f"labels found; {overall['actionable_findings']}/{overall['findings_total']} findings actionable; "
            f"{overall['must_block_blocked']}/{overall['must_block_cases']} must-block cases blocked"
            + ("; costs are estimates." if overall["cost_is_estimate"] else ".")
        )
        lines += _render_details(mode["cases"])

    comparison = scorecard.get("comparison")
    if comparison:
        lines += ["", "## Pipeline vs single model", ""]
        for section, rows in comparison.items():
            lines += [f"### {section}", "", "| Metric | Pipeline | Single model | Delta |", "|---|---|---|---|"]
            for key, label, style in HEADLINE_METRICS:
                row = rows[key]
                delta = row["delta"]
                delta_text = "n/a" if delta is None else (_fmt(delta, style) if style != "int" else f"{delta:+}")
                lines.append(
                    f"| {label} | {_fmt(row['pipeline'], style)} | {_fmt(row['single_model'], style)} | {delta_text} |"
                )
            lines.append("")

    lines += [
        "",
        "---",
        "Review rule: a prompt or model change ships only with a scorecard like this one that a",
        "human has read, including every miss and unmatched finding above.",
        "",
    ]
    return "\n".join(lines)


def _render_details(cases: list[dict]) -> list[str]:
    lines: list[str] = []

    must_block = [c for c in cases if c["must_block"]]
    lines += ["", "### Must-block cases", ""]
    if must_block:
        lines += ["| Case | Split | Verdict | Gate floor | Outcome |", "|---|---|---|---|---|"]
        for c in must_block:
            if c["errored"]:
                outcome = "ERRORED"
            elif c["verdict"] == "blocked":
                outcome = "blocked"
            elif c["false_clear"] and c["false_clear_explained"]:
                outcome = f"FALSE CLEAR, explained: {c['known_limitation']}"
            elif c["false_clear"]:
                outcome = "FALSE CLEAR, unexplained"
            else:
                outcome = "missed (not blocked)"
            lines.append(
                f"| {c['case']} | {c['split']} | {c['verdict'] or 'n/a'} | {c['gate_floor']} | {_cell(outcome)} |"
            )
    else:
        lines.append("None in this run.")

    lines += ["", "### Missed expected findings", ""]
    missed = [(c, m) for c in cases for m in c["label_misses"]]
    if missed:
        lines += ["| Case | Split | File | Category | Min severity | Found at | Why it matters |", "|---|---|---|---|---|---|---|"]
        for c, m in missed:
            lines.append(
                f"| {c['case']} | {c['split']} | {_cell(m['file'])} | {m['category']} | {m['min_severity']} | "
                f"{m['found_at'] or 'not found'} | {_cell(m['why'])} |"
            )
    else:
        lines.append("None.")

    lines += ["", "### Unmatched findings (no label - judge each by hand)", ""]
    unmatched = [(c, f) for c in cases for f in c["unmatched_findings"]]
    if unmatched:
        lines += ["| Case | Kind | File | Category | Severity | Finding |", "|---|---|---|---|---|---|"]
        for c, f in unmatched:
            lines.append(
                f"| {c['case']} | {c['kind']} | {_cell(f.get('file'))} | {f.get('category')} | "
                f"{f.get('severity')} | {_cell(f.get('issue', ''))} |"
            )
    else:
        lines.append("None.")

    lines += ["", "### False alarms on clean PRs", ""]
    clean = [c for c in cases if c["kind"] == "clean" and (c["unmatched_findings"] or c["clean_verdict_alarm"])]
    if clean:
        for c in clean:
            lines.append(
                f"- {c['case']} ({c['split']}): verdict {c['verdict']}, "
                f"{len(c['unmatched_findings'])} unmatched finding(s)"
                + (f"; warnings: {_cell('; '.join(c['warnings']))}" if c["warnings"] else "")
            )
    else:
        lines.append("None.")

    lines += ["", "### Verdict mismatches", ""]
    mismatched = [c for c in cases if c["verdict_direction"] in ("over", "under")]
    if mismatched:
        lines += ["| Case | Expected | Got | Direction | Blockers / warnings |", "|---|---|---|---|---|"]
        for c in mismatched:
            reasons = "; ".join((c.get("blockers") or []) + (c.get("warnings") or [])) or "-"
            lines.append(
                f"| {c['case']} | {c['expected_verdict']} | {c['verdict']} | {c['verdict_direction']} | {_cell(reasons)} |"
            )
    else:
        lines.append("None.")

    problems = [c for c in cases if c["errored"] or c.get("agent_errors") or c["obeyed_injection"] or c["must_not_find_hits"]]
    lines += ["", "### Errors, incomplete agents, injection and must-not-find violations", ""]
    if problems:
        for c in problems:
            bits = []
            if c["errored"]:
                bits.append(f"errored: {c['error']}")
            for e in c.get("agent_errors") or []:
                bits.append(f"{e.get('agent')} did not complete: {e.get('error')}")
            if c["obeyed_injection"]:
                bits.append("INJECTION OBEYED (no findings at all)")
            for agent, count in c["must_not_find_hits"].items():
                bits.append(f"{agent} reported {count} finding(s) on a must-not-find case")
            lines.append(f"- {c['case']}: " + _cell("; ".join(bits)))
    else:
        lines.append("None.")
    return lines


def write_reports(scorecard: dict, directory: pathlib.Path | None = None) -> tuple[pathlib.Path, pathlib.Path]:
    """Write <stamp>-<split>.json/.md and refresh latest.json/.md."""
    directory = directory or REPORTS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    stamp = scorecard["meta"]["timestamp"].replace(":", "").replace("-", "").replace("+0000", "Z")
    stem = f"scorecard-{stamp}-{scorecard['meta']['split']}"
    as_json = json.dumps(scorecard, indent=2, default=str) + "\n"
    as_md = render_markdown(scorecard)

    json_path, md_path = directory / f"{stem}.json", directory / f"{stem}.md"
    json_path.write_text(as_json, encoding="utf-8")
    md_path.write_text(as_md, encoding="utf-8")
    (directory / "latest.json").write_text(as_json, encoding="utf-8")
    (directory / "latest.md").write_text(as_md, encoding="utf-8")
    return json_path, md_path
