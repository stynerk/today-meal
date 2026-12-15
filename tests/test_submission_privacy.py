import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DIRECTORIES = ("meal_alert", "tests", "examples", "docs/reference/replay-traces")
PUBLIC_TEXT_SUFFIXES = {".py", ".html", ".css", ".js", ".json", ".md"}
IDENTIFIERS = {
    "known project alias": re.compile(
        r"(?a:\b(?:[H][J]|[T]ony|[C]ap|[R]eed|[s]tynerk)\b)"
    ),
    "Discord snowflake": re.compile(r"(?<!\d)\d{17,20}(?!\d)"),
    "Discord private channel or invite link": re.compile(
        r"discord(?:app)?\.com/(?:channels|invite)/|discord\.gg/", re.IGNORECASE
    ),
    "email address": re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"),
}


class SubmissionPrivacyTests(unittest.TestCase):
    def test_public_submission_files_are_free_of_project_identifiers(self):
        paths = [ROOT / "README.md"]
        for directory in PUBLIC_DIRECTORIES:
            paths.extend(
                path
                for path in (ROOT / directory).rglob("*")
                if path.suffix in PUBLIC_TEXT_SUFFIXES and path.is_file()
            )
        findings = []
        for path in sorted(paths):
            content = path.read_text(encoding="utf-8")
            for label, pattern in IDENTIFIERS.items():
                if pattern.search(content):
                    findings.append(f"{path.relative_to(ROOT)} ({label})")
        self.assertEqual(findings, [], "\n".join(findings))
