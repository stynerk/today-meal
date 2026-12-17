import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from meal_alert.__main__ import main
from meal_alert.export_traces import (
    CASES,
    DEFAULT_OUTPUT,
    FIXTURE_DIGESTS,
    LEGACY_CASES,
    SAMPLE,
)
from meal_alert.replay_correction import SEPARATE_BROCCOLI
from meal_alert.state import Store


class ExportTraceTests(unittest.TestCase):
    def invoke(self, output: Path) -> tuple[int, str]:
        stdout = io.StringIO()
        argv = ["meal_alert", "export-traces", "--output-dir", str(output)]
        with patch("sys.argv", argv), redirect_stdout(stdout):
            previous = os.umask(0o077)
            try:
                status = main()
            finally:
                os.umask(previous)
        return status, stdout.getvalue()

    def test_public_records_replay_without_reading_runtime_state(self):
        stems = [case.slug for case in CASES]
        expected = {f"{stem}.{suffix}" for stem in stems for suffix in ("md", "json")}
        sentinel = "PRIVATE_FIXTURE_MARKER_NOT_FOR_SUBMISSION"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clean, contaminated = root / "clean", root / "contaminated"
            contaminated.mkdir()
            source = json.loads(SAMPLE.read_text(encoding="utf-8"))
            source["preferences"] = [sentinel]
            for folder in (root, contaminated):
                (folder / "household.json").write_text(
                    json.dumps(source), encoding="utf-8"
                )
                Store(folder / "meal-alert.sqlite3").log(
                    "private", "private", value=sentinel
                )
            keep = contaminated / "notes.txt"
            keep.write_text(sentinel, encoding="utf-8")

            with (
                chdir(root),
                patch.dict(
                    os.environ,
                    {
                        "MEAL_DATA_DIR": str(contaminated),
                        "MEAL_MODEL": "openai:should-not-run",
                        "OPENAI_API_KEY": sentinel,
                        "DISCORD_BOT_TOKEN": sentinel,
                        "LANGSMITH_API_KEY": sentinel,
                        "LANGSMITH_TRACING": "true",
                    },
                ),
            ):
                first = self.invoke(clean)
                second = self.invoke(contaminated)
            self.assertEqual(first[0], 0, first[1])
            self.assertEqual(second[0], 0, second[1])
            self.assertNotIn(sentinel, first[1] + second[1])
            self.assertEqual({path.name for path in clean.iterdir()}, expected)
            self.assertEqual(keep.read_text(encoding="utf-8"), sentinel)
            self.assertEqual(
                Store(contaminated / "meal-alert.sqlite3").audit()[0]["details"][
                    "value"
                ],
                sentinel,
            )

            for name in sorted(expected):
                exported = (contaminated / name).read_bytes()
                self.assertEqual(exported, (clean / name).read_bytes(), name)
                self.assertEqual(exported, (DEFAULT_OUTPUT / name).read_bytes(), name)
                self.assertNotIn(sentinel.encode(), exported)
                self.assertNotIn(b"recorded_at", exported)

            reports = {
                stem: json.loads((clean / f"{stem}.json").read_text()) for stem in stems
            }
            legacy_stems = {case.slug for case in LEGACY_CASES}
            for stem, report in reports.items():
                line = (clean / f"{stem}.md").read_text().splitlines()[0]
                self.assertEqual(line, report["summary"])
                self.assertTrue(line.endswith("."))
                self.assertFalse(line.startswith(("#", "-", ">")))
                self.assertEqual(report["source"], "synthetic-replay")
                if stem not in legacy_stems:
                    continue
                self.assertEqual(
                    next(
                        row["details"]["input"]["scheduled_at"]
                        for row in report["trace"]
                        if row["action"] == "event_received"
                    ),
                    "2026-12-14T17:30:00+09:00",
                )
            approved = reports["02-shopping-approved"]
            declined = reports["03-shopping-declined"]
            self.assertEqual(
                [item["name"] for item in approved["shopping_list"]], ["우유"]
            )
            self.assertEqual(declined["shopping_list"], [])
            silence = reports["05-silence"]
            self.assertEqual(silence["model"], "not-called")
            self.assertEqual(
                [entry["action"] for entry in silence["trace"]],
                ["event_received", "held"],
            )
            self.assertEqual(
                silence["trace"][1]["details"]["reason"],
                silence["planned_meals"][0]["reason"],
            )
            text_silence = reports["07-text-planned-silence"]
            self.assertEqual(text_silence["model"], "not-called")
            self.assertEqual(
                [row["action"] for row in text_silence["trace"]],
                [
                    "household_change_proposed",
                    "delivery_started",
                    "delivered",
                    "household_change_confirmed",
                    "event_received",
                    "held",
                ],
            )
            self.assertEqual(
                text_silence["trace"][-1]["details"]["source"], "confirmed_planned_meal"
            )
            after = reports["06-preference"]["trace"]
            next_reads = [
                entry["details"]["result"]
                for entry in after
                if entry["event_key"] != after[0]["event_key"]
                and entry["details"].get("tool") == "read_household"
            ]
            self.assertIn(SEPARATE_BROCCOLI, next_reads[0]["preferences"])

    def test_weekly_records_demonstrate_real_decisions_and_user_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status, output = self.invoke(root)
            self.assertEqual(status, 0, output)

            def report(slug):
                return json.loads((root / f"{slug}.json").read_text(encoding="utf-8"))

            approved = report("08-weekly-approved")
            self.assertEqual(approved["evidence"]["approved_meals"], 14)
            self.assertEqual(approved["evidence"]["board_meals"], 14)
            self.assertEqual(
                approved["evidence"]["fixed_meal"], "목요일 저녁 · 유부초밥"
            )
            self.assertEqual(approved["evidence"]["dinner_model_calls"], 0)
            self.assertEqual(approved["trace"][-1]["action"], "delivered")

            silence = report("09-assigned-silence")
            self.assertFalse(silence["evidence"]["discord_meal_sent"])
            last = silence["trace"][-1]
            self.assertEqual(last["action"], "held")
            self.assertEqual(last["details"]["source"], "board")
            self.assertFalse(
                any(row["action"] == "delivered" for row in silence["trace"])
            )

            away = report("10-away-rescheduled")
            changed = next(
                row["details"]
                for row in away["trace"]
                if row["action"] == "weekly_change_approved"
            )
            self.assertEqual(changed["relocated_to"], "2026-12-22:dinner")
            self.assertEqual(changed["shopping_dates"][0]["after"], "2026-12-22")
            self.assertEqual(away["trace"][-1]["action"], "held")

            shopping = report("11-weekly-shopping-declined")
            self.assertEqual(shopping["evidence"]["before_approval_items"], 0)
            removed = next(
                row["details"]["shopping_dates"][0]
                for row in shopping["trace"]
                if row["action"] == "weekly_change_approved"
            )
            self.assertEqual(
                removed, {"item": "우유", "before": "2026-12-21", "after": None}
            )
            self.assertTrue(shopping["shopping_list"])
            self.assertNotIn(
                "우유", {item["name"] for item in shopping["shopping_list"]}
            )

            feedback = report("12-child-feedback")
            tools_read = {
                row["details"]["tool"]: row["details"]["result"]
                for row in feedback["trace"]
                if row["event_key"] == "2026-12-28:week"
                and row["action"] == "tool_called"
            }
            self.assertEqual(tools_read["read_board"]["feedback_count"], 1)
            self.assertEqual(tools_read["read_week_context"]["preference_count"], 2)
            self.assertEqual(feedback["evidence"]["dinner_without_feedback"], "두부 밥")
            self.assertEqual(feedback["evidence"]["dinner_with_feedback"], "감자 수프")

            edit = report("13-weekly-button-edit")
            self.assertIn("두부 밥 → 카레", edit["evidence"]["change_preview"])
            self.assertEqual(edit["evidence"]["approved_dinner"], "카레")
            self.assertEqual(edit["trace"][-1]["action"], "weekly_change_approved")

    def test_output_symlink_leaves_target_and_other_records_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "private.txt"
            original.write_text("do not overwrite", encoding="utf-8")
            link = root / "06-preference.json"
            link.symlink_to(original)
            status, output = self.invoke(root)
            self.assertEqual(status, 1, output)
            self.assertIn("심볼릭 링크", output)
            self.assertTrue(link.is_symlink())
            self.assertEqual(original.read_text(encoding="utf-8"), "do not overwrite")
            self.assertEqual(
                {path.name for path in root.iterdir()},
                {"private.txt", "06-preference.json"},
            )
            with (
                patch("meal_alert.export_traces.SAMPLE", original),
                patch.dict(FIXTURE_DIGESTS, {original: FIXTURE_DIGESTS[SAMPLE]}),
            ):
                rejected = root / "rejected"
                status, output = self.invoke(rejected)
                self.assertEqual(status, 1, output)
                self.assertIn("가상 입력이 검토된 내용과 다릅니다", output)
                self.assertFalse(rejected.exists())
