import tempfile
import unittest
from pathlib import Path

from app.static_analysis.shared.detector import scan_repository_languages
from app.static_analysis.shared.registry import get_tools_for_languages


class TestStaticAnalysis(unittest.TestCase):
    def test_scans_mixed_language_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "backend").mkdir()
            (repo / "backend" / "main.py").write_text("print('hello')\n")
            (repo / "frontend").mkdir()
            (repo / "frontend" / "package.json").write_text("{}\n")
            (repo / "frontend" / "app.tsx").write_text("export default null\n")
            (repo / "database").mkdir()
            (repo / "database" / "migration.sql").write_text("select 1;\n")

            languages = scan_repository_languages(str(repo))

        self.assertEqual(languages, {"python", "javascript", "typescript", "sql"})

    def test_tool_selection_deduplicates_shared_language_tools(self):
        tools = get_tools_for_languages({"javascript", "typescript"})

        self.assertEqual([tool.name for tool in tools], ["semgrep", "eslint"])

    def test_tool_selection_includes_language_specific_and_common_tools(self):
        tools = get_tools_for_languages({"python", "java", "csharp", "sql"})

        self.assertEqual(
            [tool.name for tool in tools],
            ["semgrep", "roslyn", "spotbugs", "bandit", "pylint", "sqlfluff"],
        )


if __name__ == "__main__":
    unittest.main()


class TestSpotBugsReportParsing(unittest.TestCase):
    """The SpotBugs report is derived from code under review: untrusted XML."""

    def test_parses_bug_instances(self):
        from app.static_analysis.java.spotbugs_runner import parse_spotbugs_xml

        report = (
            "<BugCollection>"
            '<BugInstance type="NP_NULL_ON_SOME_PATH" priority="1">'
            '<SourceLine sourcepath="com/acme/Repo.java"/>'
            "</BugInstance>"
            '<BugInstance type="DM_DEFAULT_ENCODING" priority="3"/>'
            "</BugCollection>"
        )

        findings = parse_spotbugs_xml(report)

        self.assertEqual(
            [(f["file"], f["severity"], f["issue"]) for f in findings],
            [
                ("com/acme/Repo.java", "HIGH", "NP_NULL_ON_SOME_PATH"),
                ("unknown", "LOW", "DM_DEFAULT_ENCODING"),
            ],
        )

    def test_entity_expansion_is_refused(self):
        from app.static_analysis.java.spotbugs_runner import parse_spotbugs_xml

        billion_laughs = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz [<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
            '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
            '<BugCollection><BugInstance type="&lol3;"/></BugCollection>'
        )

        self.assertEqual(parse_spotbugs_xml(billion_laughs), [])

    def test_external_entities_are_refused(self):
        from app.static_analysis.java.spotbugs_runner import parse_spotbugs_xml

        xxe = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE r [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<BugCollection><BugInstance type="&xxe;"/></BugCollection>'
        )

        self.assertEqual(parse_spotbugs_xml(xxe), [])

    def test_empty_and_malformed_reports_yield_nothing(self):
        from app.static_analysis.java.spotbugs_runner import parse_spotbugs_xml

        self.assertEqual(parse_spotbugs_xml(""), [])
        self.assertEqual(parse_spotbugs_xml("   \n"), [])
        self.assertEqual(parse_spotbugs_xml("<BugCollection><unclosed>"), [])
