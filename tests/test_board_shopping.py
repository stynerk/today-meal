import unittest
from datetime import date

from meal_alert.board_shopping import board_needs, shopping_name
from meal_alert.weekly_plan import WeeklyPlan, generate_weekly_plan, replay_weekly_model


class BoardShoppingTests(unittest.TestCase):
    def test_shopping_groups_preparation_but_keeps_yogurt_types(self):
        start = date(2026, 12, 21)
        source = generate_weekly_plan(
            replay_weekly_model(start), start, {}, [], [], [], lambda _: None
        ).model_dump()
        source["meals"][0]["proposal"]["ingredients"] = [
            "계란",
            "삶은 달걀",
            "달걀",
            "요거트",
            "플레인 요거트",
        ]
        source["meals"][0]["proposal"]["ingredient_amounts"] = {}
        plan = WeeklyPlan.model_validate(source)
        needs = board_needs(plan, [])
        names = [item.name for item in needs]
        self.assertEqual(names.count("달걀"), 1)
        self.assertNotIn("계란", names)
        self.assertNotIn("삶은 달걀", names)
        self.assertIn("요거트", names)
        self.assertIn("플레인 요거트", names)
        self.assertEqual(
            next(item.needed_on for item in needs if item.name == "달걀"), start
        )
        self.assertNotIn("달걀", [item.name for item in board_needs(plan, ["계란"])])
        proposal = plan.meals[0].proposal
        assert proposal is not None
        self.assertIn("삶은 달걀", proposal.ingredients)
        self.assertEqual(shopping_name("  반숙 계란  "), "달걀")
        self.assertEqual(shopping_name("데친 브로콜리"), "브로콜리")
        self.assertEqual(shopping_name("구운 김"), "구운 김")
