import unittest
from datetime import date, timedelta

from meal_alert.domain import MealProposal
from meal_alert.weekly_changes import (
    WeeklyChangeError,
    parse_weekly_change,
    propose_weekly_change,
)
from meal_alert.weekly_plan import PlannedMeal, WeeklyPlan

START = date(2026, 12, 17)


def fixture_plan(*, fixed_thursday: bool = False) -> WeeklyPlan:
    meals = []
    for offset in range(7):
        day = START + timedelta(days=offset)
        breakfast = MealProposal(
            menu=f"채소 아침 {offset}안",
            reason="가상 아침이에요.",
            minutes=8,
            steps=["차려요."],
            ingredients=[f"가상 아침 재료 {offset}"],
        )
        dinner = MealProposal(
            menu=f"채소 저녁 {offset}안",
            reason="가상 저녁이에요.",
            minutes=20,
            steps=["익혀요."],
            ingredients=[f"가상 저녁 재료 {offset}"],
        )
        meals.append(
            PlannedMeal(
                day=day, meal="breakfast", proposal=breakfast, backup=["요구르트"]
            )
        )
        if offset == 2 or (fixed_thursday and offset == 0):
            meals.append(
                PlannedMeal(
                    day=day,
                    meal="dinner",
                    fixed_menu="짜장밥" if offset == 2 else "유부초밥",
                )
            )
        else:
            meals.append(PlannedMeal(day=day, meal="dinner", proposal=dinner))
    return WeeklyPlan(start=START, meals=meals)


class WeeklyChangesTests(unittest.TestCase):
    def test_bread_uses_next_breakfast_and_moves_original_to_later_breakfast(self):
        before = fixture_plan()
        change = propose_weekly_change(before, "빵 사 왔어", START, [])
        assert change is not None
        friday = date(2026, 12, 18)
        saturday = date(2026, 12, 19)
        bread = change.plan.meal_for(friday, "breakfast")
        moved = change.plan.meal_for(saturday, "breakfast")
        original = before.meal_for(friday, "breakfast")
        displaced = before.meal_for(saturday, "breakfast")
        assert bread is not None and moved is not None and original is not None
        assert displaced is not None and bread.proposal is not None
        self.assertEqual((bread.menu, bread.proposal.minutes), ("빵 세트", 2))
        self.assertEqual(bread.backup, original.backup)
        self.assertEqual(moved.proposal, original.proposal)
        self.assertEqual(change.deferred, displaced.proposal)
        self.assertEqual(change.confirmed_inventory, ["빵"])
        self.assertIsNone(change.trace["silence_reason"])
        self.assertIn(
            {
                "item": "가상 아침 재료 1",
                "before": "2026-12-18",
                "after": "2026-12-19",
            },
            change.trace["shopping_dates"],
        )
        self.assertNotIn(
            "빵", [item["item"] for item in change.trace["shopping_dates"]]
        )
        self.assertEqual(len(change.plan.meals), 14)

    def test_friday_outing_moves_original_to_earliest_editable_dinner(self):
        before = fixture_plan(fixed_thursday=True)
        change = propose_weekly_change(before, "금요일 저녁 외식", START, [])
        assert change is not None
        friday = change.plan.meal_for(date(2026, 12, 18), "dinner")
        saturday = change.plan.meal_for(date(2026, 12, 19), "dinner")
        sunday = change.plan.meal_for(date(2026, 12, 20), "dinner")
        assert friday is not None and saturday is not None and sunday is not None
        self.assertEqual(friday.skip_reason, "외식 일정")
        self.assertEqual(saturday.fixed_menu, "짜장밥")
        self.assertEqual(sunday.menu, "채소 저녁 1안")
        self.assertEqual(change.trace["silence_reason"], "외식 일정")
        self.assertIn(
            {
                "item": "가상 저녁 재료 1",
                "before": "2026-12-18",
                "after": "2026-12-20",
            },
            change.trace["shopping_dates"],
        )
        self.assertNotIn("금요일 저녁 외식", str(change.trace))

    def test_explicit_menu_stays_exact_and_moves_prior_shopping_date(self):
        before = fixture_plan()
        change = propose_weekly_change(before, "목요일 저녁은 유부초밥", START, [])
        assert change is not None
        thursday = change.plan.meal_for(START, "dinner")
        friday = change.plan.meal_for(START + timedelta(days=1), "dinner")
        assert thursday is not None and friday is not None
        self.assertEqual(thursday.fixed_menu, "유부초밥")
        self.assertEqual(friday.menu, "채소 저녁 0안")
        self.assertEqual(change.trace["silence_reason"], "이미 정한 끼니")
        self.assertIn(
            {"item": "가상 저녁 재료 0", "before": "2026-12-17", "after": "2026-12-18"},
            change.trace["shopping_dates"],
        )
        original = before.meal_for(START, "dinner")
        assert original is not None
        self.assertIsNotNone(original.proposal)

    def test_last_slot_defers_recipe_without_overwriting_fixed_entries(self):
        before = fixture_plan(fixed_thursday=True)
        change = propose_weekly_change(
            before, "2026-12-23 저녁 외식해요", date(2026, 12, 23), []
        )
        assert change is not None and change.deferred is not None
        self.assertIsNone(change.trace["relocated_to"])
        self.assertEqual(change.deferred.menu, "채소 저녁 6안")
        self.assertEqual(change.trace["deferred_ingredients"], ["가상 저녁 재료 6"])
        with self.assertRaisesRegex(WeeklyChangeError, "이미 정한 끼니"):
            propose_weekly_change(before, "목요일 저녁 외식", START, [])

    def test_future_outing_can_use_earlier_editable_meal_for_original_ingredients(self):
        change = propose_weekly_change(fixture_plan(), "화요일 저녁 외식", START, [])
        assert change is not None
        self.assertEqual(change.trace["relocated_to"], "2026-12-18:dinner")
        self.assertIn(
            {"item": "가상 저녁 재료 5", "before": "2026-12-22", "after": "2026-12-18"},
            change.trace["shopping_dates"],
        )

    def test_dated_request_does_not_treat_questions_or_past_meals_as_approval(self):
        self.assertIsNone(parse_weekly_change("금요일 저녁 외식할까?", START))
        self.assertIsNone(parse_weekly_change("빵 사 왔어, 그리고 치즈", START))
        change = parse_weekly_change("내일 저녁은 잡채로 정했어요", START)
        assert change is not None
        self.assertEqual((change.day, change.menu), (date(2026, 12, 18), "잡채"))
        with self.assertRaisesRegex(WeeklyChangeError, "끼니를 찾지 못"):
            propose_weekly_change(
                fixture_plan(), "2026-12-17 저녁 외식", date(2026, 12, 18), []
            )
