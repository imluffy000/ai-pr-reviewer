import subprocess
from pathlib import Path

# defusedxml, not xml.etree: the report is produced from the code under review,
# so it is untrusted input. defusedxml refuses entity expansion (billion
# laughs), external entities and DTD retrieval instead of evaluating them.
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring


def run_spotbugs(target_dir: str) -> list[dict]:
    path = Path(target_dir)
    if not path.exists():
        return []

    try:
        result = subprocess.run(
            [
                "spotbugs",
                "-textui",
                "-xml",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []

    return parse_spotbugs_xml(result.stdout)


def parse_spotbugs_xml(text: str) -> list[dict]:
    """Turn a SpotBugs XML report into findings; [] for empty or hostile input."""
    if not text or not text.strip():
        return []

    try:
        payload = fromstring(text)
    except (ParseError, DefusedXmlException):
        return []

    findings = []
    for bug in payload.findall(".//BugInstance"):
        source_line = bug.find("SourceLine")
        file_path = source_line.get("sourcepath", "unknown") if source_line is not None else "unknown"
        findings.append(
            {
                "file": file_path,
                "severity": _spotbugs_severity(bug.get("priority")),
                "issue": bug.get("type", "SpotBugs finding"),
                "suggestion": "Fix the defect reported by SpotBugs or document why it is acceptable.",
            }
        )
    return findings


def _spotbugs_severity(priority: str | None) -> str:
    if priority == "1":
        return "HIGH"
    if priority == "2":
        return "MEDIUM"
    return "LOW"
