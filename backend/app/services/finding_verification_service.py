"""Check every finding against the diff it claims to be about.

A model can name a file the pull request never touched, cite a line outside
any hunk, or quote code that does not exist. Those findings still reach the
reader looking exactly as authoritative as a correct one. This pass labels
each finding with what was actually confirmed, deterministically and from the
raw diff, so the report can say "location not verified" instead of implying it.

Findings are labelled, never dropped: an integration finding about a caller
outside the diff can be legitimate, and silently deleting a real CRITICAL is a
worse failure than showing an unverified one.
"""
import re
from dataclasses import dataclass, field

from app.models.issue import Issue

_FILE_HEADER = re.compile(r"^diff --git a/(?P<old>.+?) b/(?P<new>.+)$")
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")

# How much of a quoted snippet must appear in the file's diff to count as found.
# Not 1.0: models reflow whitespace and drop a closing brace often enough that
# an exact match would mark most honest quotes as invented.
_SNIPPET_MATCH_RATIO = 0.8
# Lines this short ("}", "end", "") match anywhere and prove nothing.
_MIN_SIGNIFICANT_LINE = 4


@dataclass
class _FileDiff:
    ranges: list[tuple[int, int]] = field(default_factory=list)  # new-side, inclusive
    lines: set[str] = field(default_factory=set)  # stripped content of every diff line


def index_diff(diff: str) -> dict[str, _FileDiff]:
    """Map each changed path (new name) to its hunk ranges and line contents."""
    files: dict[str, _FileDiff] = {}
    current: _FileDiff | None = None

    for raw in (diff or "").splitlines():
        header = _FILE_HEADER.match(raw)
        if header:
            current = files.setdefault(header.group("new").strip(), _FileDiff())
            continue
        if current is None:
            continue

        hunk = _HUNK_HEADER.match(raw)
        if hunk:
            start = int(hunk.group("start"))
            count = int(hunk.group("count")) if hunk.group("count") is not None else 1
            if count > 0:
                current.ranges.append((start, start + count - 1))
            continue

        if raw.startswith(("+++", "---")):
            continue
        if raw[:1] in ("+", "-", " "):
            text = raw[1:].strip()
            if text:
                current.lines.add(text)

    return files


def _normalise_path(path: str) -> str:
    path = (path or "").strip().replace("\\", "/")
    for prefix in ("a/", "b/", "./"):
        if path.startswith(prefix):
            path = path[len(prefix):]
    return path


def _find_file(index: dict[str, _FileDiff], path: str) -> tuple[str, _FileDiff] | None:
    wanted = _normalise_path(path)
    if wanted in index:
        return wanted, index[wanted]
    # Models sometimes drop a leading directory ("service.py" for
    # "app/service.py"). Accept a unique suffix match, never an ambiguous one.
    matches = [name for name in index if name.endswith("/" + wanted)]
    if len(matches) == 1:
        return matches[0], index[matches[0]]
    return None


def _snippet_in(snippet: str | None, file_diff: _FileDiff) -> bool | None:
    if not snippet or not snippet.strip():
        return None
    significant = [
        line.strip()
        for line in snippet.splitlines()
        if len(line.strip()) >= _MIN_SIGNIFICANT_LINE
    ]
    if not significant:
        return None
    found = sum(1 for line in significant if line in file_diff.lines)
    return found / len(significant) >= _SNIPPET_MATCH_RATIO


def verify_finding(issue: Issue, index: dict[str, _FileDiff]) -> Issue:
    located = _find_file(index, issue.file)
    if located is None:
        return issue.model_copy(
            update={"location_status": "not_in_diff", "snippet_in_diff": None}
        )

    _, file_diff = located
    if issue.line is None or issue.line == 0:
        status = "file_only"
    elif any(start <= issue.line <= end for start, end in file_diff.ranges):
        status = "verified"
    else:
        status = "outside_diff"

    return issue.model_copy(
        update={
            "location_status": status,
            "snippet_in_diff": _snippet_in(issue.code_snippet, file_diff),
            "suggestion_verified": False,
        }
    )


def verify_findings(issues: list[Issue], diff: str) -> list[Issue]:
    index = index_diff(diff)
    return [verify_finding(issue, index) for issue in issues]


def verification_summary(issues: list[Issue]) -> dict:
    """Counts for the report header: how much of this review was checkable."""
    counts = {"verified": 0, "file_only": 0, "outside_diff": 0, "not_in_diff": 0, "unchecked": 0}
    for issue in issues:
        counts[issue.location_status] = counts.get(issue.location_status, 0) + 1
    counts["snippet_mismatch"] = sum(1 for i in issues if i.snippet_in_diff is False)
    return counts
