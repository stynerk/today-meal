import unittest
from datetime import date

from meal_alert.domain import Household, Need, Pantry
from meal_alert.weekly_pantry import weekly_pantry

TODAY = date(2026, 12, 17)


def candidates(*names: str) -> list[Need]:
    return [Need(name=name, needed_on=TODAY) for name in names]


class WeeklyPantryTests(unittest.TestCase):
    def test_old_household_uses_confirmed_freezer_and_default_staples(self):
        household = Household.model_validate(
            {
                "preferences": [],
                "pantry": {"confirmed": ["삶은 달걀"], "freezer": ["데친 브로콜리"]},
            }
        )
        configured = household.model_dump()["pantry"]
        self.assertNotIn("staples", configured)
        self.assertNotIn("confirmed_on", configured)
        stock = weekly_pantry(household.pantry, today=TODAY)
        buy, ask = stock.split_needs(
            candidates(
                "계란",
                "브로콜리",
                "간장",
                "설탕",
                "참기름",
                "소금",
                "식용유",
                "쌀",
                "밥",
                "두부",
            )
        )
        self.assertEqual([need.name for need in buy], ["두부"])
        self.assertEqual(ask, [])

    def test_recent_check_boundary_current_purchase_and_unknown_stay_separate(self):
        pantry = Pantry(
            confirmed=["감자", "플레인 요거트", "달걀", "오래된 두부"],
            uncertain=["계란", "당근", "간장"],
            confirmed_on={
                "감자": date(2026, 12, 10),
                "플레인 요거트": date(2026, 12, 9),
                "오래된 두부": date(2026, 12, 18),
            },
        )
        stock = weekly_pantry(pantry, today=TODAY, confirmed_inventory=["반숙 계란"])
        original = candidates(
            "감자", "요거트", "플레인 요거트", "달걀", "오래된 두부", "당근", "간장"
        )
        buy, ask = stock.split_needs(original)
        self.assertEqual([need.name for need in buy], ["요거트"])
        self.assertEqual(
            [need.name for need in ask],
            ["플레인 요거트", "오래된 두부", "당근", "간장"],
        )
        self.assertIs(ask[0], original[2])

    def test_custom_staples_accept_empty_and_keep_legacy_other_properties(self):
        custom = Pantry(staples=["된장"], freezer=["돼지고기"])
        self.assertEqual(custom.model_dump()["staples"], ["된장"])
        stock = weekly_pantry(custom, today=TODAY)
        buy, ask = stock.split_needs(candidates("간장", "된장", "돼지고기"))
        self.assertEqual([need.name for need in buy], ["간장"])
        self.assertEqual(ask, [])
        empty = Pantry(staples=[])
        self.assertEqual(empty.model_dump()["staples"], [])
        self.assertEqual(weekly_pantry(empty, today=TODAY).available, [])
