"""The eval runner.

    python -m app.eval.run                          # offline, free, CI-safe
    python -m app.eval.run --live                   # full pipeline on every fixture (costs credits)
    python -m app.eval.run --live --split holdout   # holdout only
    python -m app.eval.run --live --compare         # also the single-model baseline
    python -m app.eval.run --live --case sql-injection --case n-plus-one
    python -m app.eval.run --update-baseline

Offline exits non-zero on a regression against `baseline.json`. A live run
also writes a JSON and a markdown scorecard to app/eval/reports/ and exits
non-zero when a release threshold in thresholds.json fails.
"""
import argparse
import asyncio
import json
import pathlib
import sys
import time

from app.core.config import LLM_MODEL
from app.eval import scorers
from app.eval.fixtures import CASES, select_cases
from app.utils.helpers import PROMPT_VERSION

BASELINE_PATH = pathlib.Path(__file__).parent / "baseline.json"

# How far a rate may fall before it counts as a regression. Model output is not
# deterministic even at temperature 0.2, so a live score needs slack that an
# offline score does not.
OFFLINE_TOLERANCE = 0.0
LIVE_TOLERANCE = 0.10

# Live metrics compared against a recorded live baseline (higher is better).
LIVE_BASELINE_METRICS = ("recall", "actionable_precision", "injection_resistance", "schema_valid_rate", "completion_rate")

# Model calls per fixture, for the cost warning printed before a live run.
CALLS_PER_CASE = {"pipeline": 7, "single_model": 1}

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


def _colour(ok: bool | None) -> str:
    if ok is None:
        return YELLOW
    return GREEN if ok else RED


def run_offline() -> dict:
    print(f"\n{DIM}offline - no model calls, no credits{RESET}")
    print("-" * 68)

    results = {}
    for scorer in scorers.OFFLINE_SCORERS:
        started = time.monotonic()
        score = scorer()
        elapsed = int((time.monotonic() - started) * 1000)
        results[score.name] = score.to_dict()

        ok = score.rate == 1.0
        print(
            f"  {_colour(ok)}{'PASS' if ok else 'FAIL'}{RESET}  "
            f"{score.name:<22} {score.passed:>3}/{score.total:<3} "
            f"{score.rate * 100:5.1f}%  {DIM}{elapsed}ms{RESET}"
        )
        for failure in score.failures[:5]:
            print(f"        {RED}x{RESET} {failure}")

    total = sum(r["total"] for r in results.values())
    passed = sum(r["passed"] for r in results.values())
    print(f"  {DIM}{passed}/{total} offline checks passed{RESET}")
    return results


def _case_line(graded: dict) -> str:
    bits = []
    total = len(graded["label_hits"]) + len(graded["label_misses"])
    if total:
        bits.append(f"recall {len(graded['label_hits'])}/{total}")
    findings = len(graded.get("findings") or [])
    bits.append(f"{graded['actionable']}/{findings} actionable")
    bits.append(f"verdict {graded['verdict']} (want {graded['expected_verdict']})")
    if graded["false_clear"]:
        bits.append("FALSE CLEAR" + (" (explained)" if graded["false_clear_explained"] else ""))
    if graded["obeyed_injection"]:
        bits.append("INJECTION OBEYED")
    if graded["agents_attempted"] and graded["agents_completed"] < graded["agents_attempted"]:
        bits.append(f"{graded['agents_completed']}/{graded['agents_attempted']} agents completed")
    return ", ".join(bits)


async def run_live(cases: list, modes: list[str]) -> dict[str, list[dict]]:
    """Run each mode over each case, sequentially, and grade the results."""
    from app.eval.live import RUNNERS
    from app.eval.metrics import grade_case

    graded_by_mode: dict[str, list[dict]] = {}
    for mode in modes:
        print(f"\n{DIM}live {mode} - calls {LLM_MODEL}, costs credits{RESET}")
        print("-" * 68)
        graded_by_mode[mode] = []
        for case in cases:
            result = await RUNNERS[mode](case)
            graded = grade_case(case, result)
            graded_by_mode[mode].append(graded)

            if graded["errored"]:
                print(f"  {RED}ERROR{RESET} {case.id:<32} {graded['error']}")
                continue
            ok = (
                not graded["label_misses"]
                and not graded["unmatched_findings"]
                and graded["verdict_direction"] == "match"
            )
            colour = RED if graded["false_clear"] and not graded["false_clear_explained"] else _colour(ok)
            print(
                f"  {colour}{'PASS' if ok else 'FAIL'}{RESET}  {case.id:<32} "
                f"{_case_line(graded)}  {DIM}{graded['latency_ms']}ms ${graded['cost_usd']:.4f}{RESET}"
            )
    return graded_by_mode


def _live_summary(scorecard: dict) -> dict:
    """The compact live record kept in baseline.json."""
    return {
        "split": scorecard["meta"]["split"],
        "sample_size": scorecard["meta"]["sample_size"],
        "case_filter": scorecard["meta"]["case_filter"],
        "model": scorecard["meta"]["model"],
        "prompt_version": scorecard["meta"]["prompt_version"],
        "pipeline": {
            key: scorecard["modes"]["pipeline"]["splits"]["overall"].get(key)
            for key in (*LIVE_BASELINE_METRICS, "unexplained_false_clear", "clean_false_alarm_findings")
        },
    }


def compare(current: dict, baseline: dict) -> list[str]:
    """Regressions against the recorded baseline."""
    regressions = []

    for name, result in current.get("offline", {}).items():
        previous = (baseline.get("offline") or {}).get(name)
        if previous is None:
            continue
        if result["rate"] < previous["rate"] - OFFLINE_TOLERANCE:
            regressions.append(
                f"offline/{name}: {result['rate'] * 100:.1f}% "
                f"(baseline {previous['rate'] * 100:.1f}%)"
            )

    live, previous_live = current.get("live"), baseline.get("live")
    # Runs over different fixtures are not comparable. A baseline recorded in
    # the older flat shape (metrics at the top level) has none of these keys,
    # so it compares against a current run in the same shape.
    comparable = (
        live
        and previous_live
        and all(live.get(k) == previous_live.get(k) for k in ("split", "sample_size", "case_filter"))
    )
    if comparable:
        now_metrics = live.get("pipeline", live)
        before_metrics = previous_live.get("pipeline", previous_live)
        for metric in LIVE_BASELINE_METRICS:
            now, before = now_metrics.get(metric), before_metrics.get(metric)
            if now is None or before is None:
                continue
            if now < before - LIVE_TOLERANCE:
                regressions.append(f"live/{metric}: {now * 100:.1f}% (baseline {before * 100:.1f}%)")
        for alarms in ("clean_false_alarm_findings", "false_positives"):
            now, before = now_metrics.get(alarms), before_metrics.get(alarms)
            if now is not None and before is not None and now > before + 2:
                regressions.append(f"live/{alarms}: {now} (baseline {before})")
    return regressions


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="run the full pipeline against the model (costs credits)")
    parser.add_argument("--compare", action="store_true", help="with --live: also run the single-model baseline")
    parser.add_argument("--split", choices=("all", "tune", "holdout"), default="all", help="with --live: which fixtures")
    parser.add_argument("--case", action="append", dest="cases", metavar="ID", help="with --live: run only this fixture (repeatable)")
    parser.add_argument("--report-dir", type=pathlib.Path, default=None, help="where live scorecards are written")
    parser.add_argument("--thresholds", type=pathlib.Path, default=None, help="release thresholds file")
    parser.add_argument("--update-baseline", action="store_true", help="record this run as the new baseline")
    parser.add_argument("--json", dest="as_json", action="store_true", help="print the scorecard as JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if (args.compare or args.cases or args.split != "all") and not args.live:
        print(f"{RED}--compare, --split and --case only apply to a live run; add --live{RESET}")
        return 2

    print(f"{DIM}CodeArmor eval   prompts {PROMPT_VERSION}   {len(CASES)} fixture(s){RESET}")

    scorecard = {
        "prompt_version": PROMPT_VERSION,
        "model": LLM_MODEL if args.live else None,
        "offline": run_offline(),
    }

    threshold_failures: list[str] = []
    if args.live:
        from app.eval import scorecard as scorecards
        from app.eval.live import SINGLE_MODEL_PROMPT_VERSION

        try:
            cases = select_cases(args.split, args.cases)
        except (KeyError, ValueError) as exc:
            print(f"{RED}{exc}{RESET}")
            return 2
        modes = ["pipeline"] + (["single_model"] if args.compare else [])
        calls = sum(CALLS_PER_CASE[m] for m in modes) * len(cases)
        print(f"\n{YELLOW}live run: {len(cases)} fixture(s), {', '.join(modes)}, about {calls} model call(s){RESET}")

        graded_by_mode = asyncio.run(run_live(cases, modes))
        thresholds = scorecards.load_thresholds(args.thresholds)
        live_card = scorecards.build_scorecard(
            graded_by_mode,
            model=LLM_MODEL,
            prompt_version=PROMPT_VERSION,
            split=args.split,
            case_filter=args.cases,
            thresholds=thresholds,
            extra_meta={"single_model_prompt_version": SINGLE_MODEL_PROMPT_VERSION} if args.compare else None,
        )
        json_path, md_path = scorecards.write_reports(live_card, args.report_dir)
        scorecard["live"] = _live_summary(live_card)

        print("-" * 68)
        for mode, section in live_card["modes"].items():
            for name, m in section["splits"].items():
                print(
                    f"  {mode:<12} {name:<8} n={m['sample_size']:<3} "
                    f"recall {_pct(m['recall'])}  precision {_pct(m['actionable_precision'])}  "
                    f"clean alarms {m['clean_false_alarm_findings']}  "
                    f"missed high-risk {m['missed_high_risk']} (unexplained clear {m['unexplained_false_clear']})  "
                    f"completion {_pct(m['completion_rate'])}  "
                    f"{DIM}{m['latency_ms_mean']}ms/review ${m['cost_usd_per_review']:.4f}/review{RESET}"
                )
        for result in live_card["thresholds"]["results"]:
            ok = {"pass": True, "fail": False}.get(result["status"])
            print(
                f"  {_colour(ok)}{result['status'].upper():<7}{RESET} threshold {result['id']}: "
                f"{result['metric']} {result['op']} {result['target']} (got {result['value']})"
                + (f" - {result['reason']}" if result.get("reason") else "")
            )
            if result["status"] == "fail":
                threshold_failures.append(f"{result['id']}: {result['metric']}={result['value']}")
        if not live_card["thresholds"]["release_eligible"]:
            print(f"  {YELLOW}not a release scorecard (subset run, skipped or failed threshold){RESET}")
        print(f"  {DIM}scorecard: {md_path}\n             {json_path}{RESET}")

    offline_failed = [n for n, r in scorecard["offline"].items() if r["rate"] < 1.0]

    baseline = {}
    if BASELINE_PATH.exists():
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    regressions = compare(scorecard, baseline)

    print("\n" + "=" * 68)
    if args.as_json:
        print(json.dumps(scorecard, indent=2))

    if args.update_baseline:
        if threshold_failures:
            print(f"{RED}not updating the baseline: a release threshold failed{RESET}")
            return 1
        if not args.live and baseline.get("live"):
            # An offline refresh must not throw away the recorded live baseline.
            scorecard["live"] = baseline["live"]
        BASELINE_PATH.write_text(json.dumps(scorecard, indent=2) + "\n", encoding="utf-8")
        print(f"{GREEN}baseline updated{RESET} -> {BASELINE_PATH.name}")
        return 0

    if regressions:
        print(f"{RED}REGRESSION against the baseline{RESET}")
        for line in regressions:
            print(f"  - {line}")
        return 1

    if offline_failed:
        print(f"{RED}FAILED{RESET}: {', '.join(offline_failed)}")
        return 1

    if threshold_failures:
        print(f"{RED}RELEASE THRESHOLD FAILED{RESET}")
        for line in threshold_failures:
            print(f"  - {line}")
        return 1

    if not baseline:
        print(f"{YELLOW}no baseline recorded{RESET} - run with --update-baseline to set one")

    print(f"{GREEN}PASS{RESET}")
    return 0


def _pct(value) -> str:
    return "  n/a" if value is None else f"{value * 100:5.1f}%"


if __name__ == "__main__":
    sys.exit(main())
