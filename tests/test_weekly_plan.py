import unittest
from datetime import date, timedelta

from langchain_core.messages import AIMessage
from pydantic import ValidationError

from meal_alert.decision import DecisionError, ReplayModel
from meal_alert.domain import MealProposal
from meal_alert.weekly_plan import (
    PlannedMeal,
    WeeklyPlan,
    generate_weekly_plan,
    replay_weekly_model,
    weekly_needs,
)

START = date(2026, 12, 17)


class WeeklyPlanTests(unittest.TestCase):
    def test_graph_reads_and_first_week_preserves_fixed_dinners(self):
        recorded = []
        fixed = {"2026-12-17:dinner": "유부초밥", "2026-12-19:dinner": "짜장밥"}
        plan = generate_weekly_plan(
            replay_weekly_model(START),
            START,
            fixed,
            [],
            ["식 빵"],
            ["가상 선호는 원문을 기록하지 않아요."],
            recorded.append,
        )

        self.assertEqual(len(plan.meals), 14)
        self.assertEqual(plan.meals[-1].day, date(2026, 12, 23))
        for row in plan.meals:
            if row.key in fixed:
                self.assertEqual(row.fixed_menu, fixed[row.key])
                self.assertIsNone(row.proposal)
            elif row.meal == "breakfast":
                self.assertTrue(row.backup)
                assert row.proposal is not None
                if row.day.weekday() < 5:
                    self.assertLessEqual(row.proposal.minutes, 10)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["fixed_slots"], sorted(fixed))
        self.assertEqual(recorded[0]["approved_item_count"], 1)
        self.assertNotIn("가상 선호", str(recorded))
        self.assertNotIn("식 빵", str(recorded))

        shopping = {need.name: need.needed_on for need in weekly_needs(plan, ["식 빵"])}
        self.assertNotIn("식빵", shopping)
        self.assertEqual(shopping["달걀"], START)
        self.assertEqual(shopping["치즈"], START)
        self.assertEqual(shopping["귀리"], START + timedelta(days=1))

    def test_overlapping_approved_slot_is_reused_exactly(self):
        day = START + timedelta(days=1)
        accepted = PlannedMeal(day=day, meal="dinner", fixed_menu="보리밥")
        plan = generate_weekly_plan(
            replay_weekly_model(START),
            START,
            {},
            [accepted],
            [],
            [],
            lambda _: None,
            excluded={f"{START}:dinner": "외식"},
        )
        self.assertEqual(plan.meal_for(day, "dinner"), accepted)
        skipped = plan.meal_for(START, "dinner")
        assert skipped is not None
        self.assertEqual(skipped.skip_reason, "외식")
        self.assertNotIn(
            "두부",
            [item.name for item in weekly_needs(plan, []) if item.needed_on == START],
        )
        with self.assertRaises(DecisionError):
            generate_weekly_plan(
                replay_weekly_model(START),
                START,
                {accepted.key: "다른 메뉴"},
                [accepted],
                [],
                [],
                lambda _: None,
            )

    def test_rejects_structured_response_without_read_tool(self):
        model = replay_weekly_model(START)
        assert isinstance(model, ReplayModel)
        no_read = ReplayModel(responses=[model.responses[-1]])
        with self.assertRaisesRegex(DecisionError, "읽기 도구"):
            generate_weekly_plan(no_read, START, {}, [], [], [], lambda _: None)

    def test_invalid_weekday_breakfast_is_held_by_graph_validation(self):
        model = replay_weekly_model(START)
        assert isinstance(model, ReplayModel)
        draft = model.responses[-1]
        assert isinstance(draft, AIMessage)
        draft.tool_calls[0]["args"]["meals"][0]["proposal"]["minutes"] = 11
        with self.assertRaises(DecisionError):
            generate_weekly_plan(model, START, {}, [], [], [], lambda _: None)

    def test_rejects_a_late_start_food_that_requires_cooking(self):
        model = replay_weekly_model(START)
        assert isinstance(model, ReplayModel)
        draft = model.responses[-1]
        assert isinstance(draft, AIMessage)
        draft.tool_calls[0]["args"]["meals"][0]["backup"] = ["생닭"]
        with self.assertRaises(DecisionError):
            generate_weekly_plan(model, START, {}, [], [], [], lambda _: None)

    def test_requires_backup_and_all_distinct_dates(self):
        with self.assertRaises(ValidationError):
            PlannedMeal(day=START, meal="breakfast", fixed_menu="죽")
        proposal = MealProposal(
            menu="수프",
            reason="가상 메뉴예요.",
            minutes=11,
            steps=["익혀요."],
            ingredients=["감자"],
        )
        saturday = date(2026, 12, 19)
        valid_weekend = PlannedMeal(
            day=saturday, meal="breakfast", proposal=proposal, backup=["배"]
        )
        with self.assertRaises(ValidationError):
            WeeklyPlan(start=START, meals=[valid_weekend] * 14)
