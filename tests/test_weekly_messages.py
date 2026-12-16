import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from meal_alert.domain import KST, MealEvent, MealProposal, Need
from meal_alert.service import MealService
from meal_alert.state import Store
from meal_alert.weekly_messages import (
    discord_length,
    discord_weekly_parts,
    format_week_plan,
    format_week_shopping,
    shopping_by_meal,
    shopping_totals,
)
from meal_alert.weekly_plan import replay_weekly_model
from meal_alert.weekly_store import WeeklyStore

START = date(2026, 12, 17)


class WeeklyMessagesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name)
        self.household_path = data / "household.json"
        self.household_path.write_text('{"preferences":[]}', encoding="utf-8")
        self.store = Store(data / "meal-alert.sqlite3")
        self.meals = MealService(
            self.store,
            self.household_path,
            lambda _e, _a: replay_weekly_model(START),
            mode="replay",
            weekly_mode=True,
        )

    def test_old_quantities_remain_absent(self):
        proposal = {
            "menu": "달걀 토스트",
            "reason": "간단해요",
            "minutes": 7,
            "steps": ["빵과 달걀을 익혀요."],
            "ingredients": ["달걀", "식빵"],
        }
        self.assertEqual(MealProposal.model_validate(proposal).model_dump(), proposal)
        need = {"name": "달걀", "needed_on": START}
        self.assertEqual(Need.model_validate(need).model_dump(), need)

    def test_old_database_adds_confirmation_column_without_classifying_old_drafts(self):
        ident, _ = self.meals.create_weekly_draft(START)
        with self.store.transaction(write=True) as db:
            db.execute("ALTER TABLE weekly_drafts DROP COLUMN confirm_needs")
        upgraded = WeeklyStore(self.store)
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT confirm_needs FROM weekly_drafts WHERE id = ?", (ident,)
            ).fetchone()
        self.assertIsNone(row["confirm_needs"])
        self.assertIn("**한 번에 살 목록**", upgraded.format_draft(ident))

    def test_fixed_schedule_with_unknown_menu_is_distinct_from_a_meal_skipped(self):
        ident, plan = self.meals.create_weekly_draft(
            START,
            excluded={
                f"{START}:breakfast": "이미 정한 끼니",
                f"{START}:dinner": "외식 일정",
            },
        )
        message = format_week_plan(ident, plan)
        self.assertIn("- [아침] 확정 (메뉴 미기록)", message)
        self.assertIn("- [저녁] 건너뜀", message)

    def test_renders_fixed_and_generated_meals_and_sums_known_quantities(self):
        ident, plan = self.meals.create_weekly_draft(
            START,
            {f"{START}:dinner": "짜장밥"},
        )
        plan_text = format_week_plan(ident, plan)
        self.assertIn("12-17(목) ~ 12-23(수)", plan_text)
        self.assertIn(
            "- [아침] 달걀 토스트 · 7분 · [레시피](<https://www.10000recipe.com/",
            plan_text,
        )
        self.assertIn("- [저녁] 짜장밥 · 확정 · [레시피]", plan_text)
        needs = [
            Need(name="식빵", needed_on=START),
            Need(name="사과", needed_on=date(2026, 12, 19)),
        ]
        groups = shopping_by_meal(plan, needs)
        self.assertEqual(groups[f"{START}:breakfast"][0].quantity, "2장")
        self.assertEqual(shopping_totals(needs, groups)[0].quantity, "6장")
        shopping = format_week_shopping(plan, needs)
        self.assertIn("- 12-17(목) [아침] 달걀 토스트: 식빵 2장", shopping)
        self.assertIn("사과 (양 확인 필요)", shopping)
        self.assertIn("**한 번에 살 목록**\n식빵 6장", shopping)
        self.assertIn("필요한 품목이 없어요", format_week_shopping(plan, []))

    def test_discord_splits_dates_and_repeats_heading_for_long_block(self):
        first = "**12-17(목)**\n- [아침] " + "🍳" * 60 + "\n- [저녁] " + "밥" * 110
        second = "**12-18(금)**\n- [아침] 양배추"
        chunks = discord_weekly_parts(first + "\n\n" + second, 260)
        self.assertEqual(chunks, [first, second])
        summary = "**한 번에 살 목록**\n" + ", ".join(
            f"가상 재료{number} 1개" for number in range(15)
        )
        chunks = discord_weekly_parts(summary, 90)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(
            all(item.startswith("**한 번에 살 목록**\n") for item in chunks)
        )
        self.assertTrue(
            all(
                discord_length(chunk) <= limit
                for limit, chunk in [(90, item) for item in chunks]
            )
        )

    def test_approved_resend_keeps_existing_approval_and_is_once(self):
        ident, _ = self.meals.create_weekly_draft(START)
        self.assertTrue(self.meals.weekly.approve_plan(ident, today=START))
        self.assertTrue(self.meals.weekly.approve_shopping(ident, today=START))
        before = self.store.shopping()
        weekly = self.meals.weekly
        self.assertEqual(weekly.queue_format_resend(START), (ident, True))
        self.assertEqual(weekly.queue_format_resend(START), (ident, False))
        notice = weekly.take_notice()
        assert notice is not None
        self.assertIn(f"**주간 계획 확정 {ident}", notice[1])
        self.assertIn("이미 승인한 장보기 목록", notice[1])
        self.assertNotIn(f"`주간 장보기 승인 {ident}`", notice[1])
        self.assertIsNone(weekly.take_notice())
        self.assertEqual(before, self.store.shopping())
        self.assertEqual(
            weekly.queue_format_resend(START - timedelta(days=1), ident), None
        )

    def test_shopping_uses_fresh_stock_and_keeps_uncertain_out_of_approval(self):
        self.household_path.write_text(
            json.dumps(
                {
                    "preferences": [],
                    "pantry": {
                        "confirmed": ["달걀", "감자"],
                        "freezer": ["두부"],
                        "uncertain": ["배"],
                        "confirmed_on": {"감자": "2026-12-09"},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ident, _ = self.meals.create_weekly_draft(START)
        with self.store.transaction() as db:
            saved = db.execute(
                "SELECT needs, confirm_needs FROM weekly_drafts WHERE id = ?", (ident,)
            ).fetchone()
        buy, check = (
            {item["name"] for item in json.loads(saved[key])}
            for key in ("needs", "confirm_needs")
        )
        self.assertTrue({"달걀", "감자", "두부", "배", "밥", "간장"}.isdisjoint(buy))
        self.assertEqual(check, {"감자", "배"})
        text = self.meals.weekly.format_draft(ident)
        self.assertIn("**집에 있나요?**", text)
        self.assertIn("간장 계란밥", text)
        self.assertTrue(self.meals.weekly.approve_plan(ident, today=START))
        self.assertTrue(self.meals.weekly.approve_shopping(ident, today=START))
        self.assertTrue(
            check.isdisjoint(item["name"] for item in self.store.shopping())
        )

    def test_explicit_fixed_breakfast_overrides_old_skip_but_gets_no_notification(self):
        self.household_path.write_text(
            '{"preferences":[],"skip_meals":[{"date":"2026-12-17","meal":"breakfast","reason":"건너뜀"}]}'
        )
        ident, plan = self.meals.create_weekly_draft(
            START, {f"{START}:breakfast": "유부초밥"}
        )
        proposal = plan.meal_for(START, "breakfast")
        assert proposal is not None
        self.assertEqual(proposal.fixed_menu, "유부초밥")
        self.assertIsNone(proposal.skip_reason)
        self.assertTrue(self.meals.weekly.approve_plan(ident, today=START))
        self.assertFalse(self.meals.scheduled(MealEvent.breakfast_for(START)))
        self.assertFalse(
            self.meals.queue_breakfast_reminder(
                datetime(2026, 12, 17, 7, 30, tzinfo=KST)
            )
        )
