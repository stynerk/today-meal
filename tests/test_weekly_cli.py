import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from meal_alert.__main__ import main
from meal_alert.state import Store
from meal_alert.weekly_plan import replay_weekly_model
from meal_alert.weekly_store import WeeklyStore


class WeeklyCliTests(unittest.TestCase):
    def test_first_week_with_fixed_breakfast_and_dinner_uses_deep_agents(self):
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            args = [
                "meal_alert",
                "weekly-plan",
                "--start",
                "2026-12-17",
                "--fixed-breakfast",
                "2026-12-17=유부초밥",
                "--fixed-dinner",
                "2026-12-18=짜장밥",
                "--data-dir",
                directory,
                "--replay",
            ]
            with patch("sys.argv", args), redirect_stdout(output):
                self.assertEqual(main(), 0)
            rows = output.getvalue().splitlines()
            self.assertTrue(
                any(row.startswith("- [아침] 유부초밥 · 확정") for row in rows)
            )
            self.assertTrue(
                any(row.startswith("- [저녁] 짜장밥 · 확정") for row in rows)
            )
            self.assertEqual(sum(row.startswith("- [") for row in rows), 14)
            self.assertIn("**12-17(목)**", rows)
            self.assertIn("**장보기 (메뉴별)**", rows)
            store = Store(Path(directory) / "replay.sqlite3")
            self.assertTrue(
                any(
                    item["details"].get("tool") == "read_week_context"
                    for item in store.audit()
                )
            )
            with (
                patch(
                    "sys.argv",
                    [
                        "meal_alert",
                        "weekly-resend",
                        "--replay",
                        "--data-dir",
                        directory,
                        "--draft-id",
                        "1",
                    ],
                ),
                redirect_stdout(io.StringIO()) as resend,
            ):
                self.assertEqual(main(), 0)
                self.assertEqual(main(), 0)
            self.assertIn("이미 등록", resend.getvalue())
            weekly = WeeklyStore(store)
            notice = weekly.take_notice()
            assert notice is not None
            self.assertIn("- [아침] 유부초밥 · 확정", notice[1])
            self.assertIsNone(weekly.take_notice())
            self.assertIsNone(weekly.meal_for(date(2026, 12, 17), "breakfast"))

    def test_manual_start_needs_model_config_but_no_discord_login(self):
        start = date(2026, 12, 17)
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            (data / "household.json").write_text(
                '{"preferences": []}', encoding="utf-8"
            )
            args = [
                "meal_alert",
                "weekly-plan",
                "--start",
                start.isoformat(),
                "--fixed-dinner",
                "2026-12-17=유부초밥",
                "--fixed-dinner",
                "2026-12-19=짜장밥",
                "--data-dir",
                directory,
            ]
            with (
                patch.dict(
                    "os.environ",
                    {"MEAL_MODEL": "openai:fake", "OPENAI_API_KEY": "mock"},
                    clear=True,
                ),
                patch("sys.argv", args),
                patch(
                    "meal_alert.__main__.init_chat_model",
                    return_value=replay_weekly_model(start),
                ),
                patch("meal_alert.__main__.MealBot") as bot,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main(), 0)
                bot.assert_not_called()
            weekly = WeeklyStore(Store(data / "meal-alert.sqlite3"))
            self.assertIsNotNone(weekly.pending(start))
            self.assertIsNone(weekly.meal_for(start, "dinner"))


class HouseholdWithoutPantryTests(unittest.TestCase):
    def test_missing_pantry_is_an_empty_legacy_inventory(self):
        from meal_alert.domain import Household

        household = Household.model_validate({"preferences": []})
        self.assertEqual(household.pantry.confirmed, [])
        self.assertEqual(household.pantry.uncertain, [])
