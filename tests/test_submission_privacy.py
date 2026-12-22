import json
import re
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

from meal_alert.notion_board import NotionBoard, NotionBoardError
from meal_alert.weekly_plan import generate_weekly_plan, replay_weekly_model

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DIRECTORIES = (
    "meal_alert",
    "tests",
    "examples",
    "docs/reference/replay-traces",
    "docs/reference/eval",
)
PUBLIC_TEXT_SUFFIXES = {".py", ".html", ".css", ".js", ".json", ".md"}
NOTION_HOST = r"(?:[a-z0-9-]+\.)*notion\.(?:so|site)\.?(?::\d+)?"
IDENTIFIERS = {
    "known project alias": re.compile(
        r"(?a:\b(?:[H][J]|[T]ony|[C]ap|[R]eed|[s]tynerk)\b)"
    ),
    "Discord snowflake": re.compile(r"(?<!\d)\d{17,20}(?!\d)"),
    "Discord private channel or invite link": re.compile(
        r"discord(?:app)?\.com/(?:channels|invite)/|discord\.gg/", re.IGNORECASE
    ),
    "Notion page link": re.compile(
        rf"(?<![\w.-])(?:https?://{NOTION_HOST}(?![\w.@:-])"
        rf"|{NOTION_HOST}(?:/|/?[?#])[^\s\"'<>)\]/?#]+)",
        re.IGNORECASE,
    ),
    "email address": re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"),
}


class SubmissionPrivacyTests(unittest.TestCase):
    def test_notion_page_links_are_detected_without_matching_docs_or_examples(self):
        pattern = IDENTIFIERS["Notion page link"]
        # Assemble synthetic private URLs so this public test source passes its own scan.
        notion_so = "notion.so"
        notion_site = "notion.site"
        for address in (
            f"https://{notion_so}/weekly-board",
            f"https://www.{notion_so}/workspace/weekly-board",
            f"https://workspace.{notion_site}/weekly-board",
            f"https://workspace.{notion_site}/",
            f"https://workspace.{notion_site}:443/",
            f"https://workspace.{notion_site}./",
            f"https://workspace.{notion_site}.:443/",
            f"https://{notion_site}",
            f"https://{notion_so}/?p=sample",
            f"workspace.{notion_site}/weekly-board",
        ):
            with self.subTest(address=address):
                self.assertIsNotNone(pattern.search(json.dumps({"board": address})))
        for address in (
            "https://developers.notion.com/guides/get-started",
            "https://example.com/weekly-board",
            f"https://{notion_so}.example.com/weekly-board",
            f"https://workspace.{notion_site}.example.com:443/",
            f"https://fake-{notion_site}.example.com/weekly-board",
            notion_so,
        ):
            with self.subTest(address=address):
                self.assertIsNone(pattern.search(address))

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

    def test_public_board_rejects_a_child_name_annotation_before_any_write(self):
        start = date(2026, 12, 21)
        plan = generate_weekly_plan(
            replay_weekly_model(start), start, {}, [], [], [], lambda _: None
        )
        recipe = plan.meals[0].proposal
        assert recipe is not None
        private_recipe = recipe.model_copy(
            update={"steps": ["첫째(가상어린이)에게 먼저 주세요."]}
        )
        plan.meals[0] = plan.meals[0].model_copy(update={"proposal": private_recipe})
        transport = Mock()
        board = NotionBoard("", str(UUID(int=100)), transport=transport)
        with self.assertRaises(NotionBoardError):
            board.sync_plan(plan)
        transport.assert_not_called()
