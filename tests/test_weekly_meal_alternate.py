import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage

from meal_alert.decision import ReplayModel
from meal_alert.domain import KST, MealEvent, MealProposal, Need
from meal_alert.replay_board import ReplayBoard
from meal_alert.service import MealService, ProposalUnavailable, format_proposal
from meal_alert.state import Store
from meal_alert.weekly_plan import WeeklyPlan, replay_weekly_model

START = date(2026, 12, 21)
NIGHT = datetime(2026, 12, 20, 22, tzinfo=KST)
MORNING = datetime.combine(START, time(7, 30), KST)
MEAL = MealEvent.breakfast_for(START)


class WeeklyMealAlternateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        household = root / "household.json"
        household.write_text(
            '{"preferences":["부드럽게 조리한 메뉴"]}', encoding="utf-8"
        )
        self.store = Store(root / "replay.sqlite")
        self.board = ReplayBoard()
        self.menu = "사과 달걀찜"
        self.service = MealService(
            self.store,
            household,
            self.model,
            mode="replay",
            weekly_mode=True,
            board=self.board,
        )

    def model(self, _event, alternate):
        if not alternate:
            return replay_weekly_model(START)
        proposal = MealProposal(
            menu=self.menu,
            reason="부드러운 아침을 한 끼만 다시 골랐어요.",
            minutes=7,
            steps=["달걀을 익혀요."],
            ingredients=["달걀", "새송이버섯", "식용유", "소금", "참기름"],
        )
        return ReplayModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "read_household", "args": {}, "id": "read"}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "MealProposal",
                            "args": proposal.model_dump(mode="json"),
                            "id": "new-meal",
                        }
                    ],
                ),
            ]
        )

    def approve_week(self, *, shopping=False, unique_old=False):
        draft, plan = self.service.create_weekly_draft(START)
        if unique_old:
            original = plan.meal_for(START, "breakfast")
            assert original is not None and original.proposal is not None
            replaced = original.model_copy(
                update={
                    "proposal": original.proposal.model_copy(
                        update={"ingredients": ["가상식빵"], "ingredient_amounts": {}}
                    )
                }
            )
            plan = WeeklyPlan(
                start=START,
                meals=[
                    replaced if row.key == original.key else row for row in plan.meals
                ],
            )
            draft = self.service.weekly.save_draft(
                plan,
                [
                    Need(name="가상식빵", needed_on=START),
                    Need(name="두부", needed_on=START),
                ],
                self.service.weekly.context(START).revision,
                expected_pending=draft,
            )
        self.assertTrue(self.service.weekly.approve_plan(draft, today=NIGHT.date()))
        if shopping:
            self.assertTrue(
                self.service.weekly.approve_shopping(draft, today=NIGHT.date())
            )
        assert self.service.board
        self.service.board.poll(NIGHT)
        return draft, plan

    def send(self, message_id):
        delivery = self.store.take_delivery()
        assert delivery is not None
        self.store.finish_delivery(delivery, message_id)
        return delivery

    def request_alternate(self, original_message=101, alternate_message=102):
        self.assertTrue(self.service.scheduled(MEAL))
        original = self.send(original_message)
        self.assertTrue(
            self.service.action("alternate", original["proposal_id"], original_message)
        )
        alternate = self.send(alternate_message)
        return original, alternate

    def test_accept_changes_only_meal_and_target_board_and_preserves_approved_purchases(
        self,
    ):
        _, before = self.approve_week(shopping=True, unique_old=True)
        board_before = dict(self.board.rows)
        shopping_before = self.store.shopping()
        original, alternate = self.request_alternate()
        self.assertEqual(self.service.weekly.plan_for(START), before)
        self.assertEqual(self.board.rows, board_before)
        self.assertEqual(self.store.shopping(), shopping_before)
        self.assertFalse(self.service.action("accept", original["proposal_id"], 101))
        card = alternate["payload"]
        self.assertEqual(card["menu"], self.menu)
        self.assertEqual(card["missing"], ["달걀", "새송이버섯"])
        self.assertEqual(card["available"], ["식용유", "소금", "참기름"])
        self.assertNotIn(
            "식용유", format_proposal(card).split("살 재료", maxsplit=1)[1]
        )
        reads = [
            row["details"]["result"]
            for row in self.store.audit()
            if row["details"].get("tool") == "read_household"
        ]
        self.assertEqual(
            set(reads[-1]["excluded_menus"]), {meal.menu for meal in before.meals}
        )
        self.assertIn("가상식빵", reads[-1]["approved_inventory"])
        self.assertIn("부드럽게 조리한 메뉴", reads[-1]["preferences"])
        self.assertTrue(self.service.action("accept", alternate["proposal_id"], 102))
        self.assertFalse(self.service.action("accept", alternate["proposal_id"], 102))
        after = self.service.weekly.plan_for(START)
        assert after is not None
        self.assertEqual(
            [
                item.key
                for item, prior in zip(after.meals, before.meals)
                if item != prior
            ],
            [MEAL.key],
        )
        self.assertEqual(self.store.shopping(), shopping_before)
        self.assertIn(
            "가상식빵", self.service.weekly.context(START + timedelta(days=7)).deferred
        )
        assert self.service.board
        self.service.board.poll(NIGHT + timedelta(minutes=5))
        self.assertEqual(
            [
                slot
                for slot in board_before
                if self.board.rows[slot] != board_before[slot]
            ],
            [MEAL.key],
        )
        self.assertEqual(self.board.rows[MEAL.key].menu, self.menu)
        self.assertIn("새송이버섯", self.board.rows[MEAL.key].shopping_items or "")
        candidates = self.service.weekly.approval_candidates("shopping", START)
        self.assertEqual(len(candidates), 1)
        self.assertTrue(
            self.service.weekly.approve_shopping(candidates[0], today=START)
        )
        self.assertIn("새송이버섯", {item["name"] for item in self.store.shopping()})
        summary = [
            row["details"]
            for row in self.store.audit()
            if row["action"] == "weekly_change_approved"
        ]
        self.assertEqual(summary[-1]["reason"], card["reason"])

    def test_prior_pending_shopping_still_approves_other_needs(self):
        draft, _ = self.approve_week(unique_old=True)
        _, alternate = self.request_alternate()
        self.assertTrue(self.service.action("accept", alternate["proposal_id"], 102))
        source = self.service.weekly.shopping_edit_source(draft, START)
        assert source is not None
        self.assertEqual(source[1], self.service.weekly.plan_for(START))
        self.assertTrue(self.service.weekly.approve_shopping(draft, today=START))
        self.assertEqual({item["name"] for item in self.store.shopping()}, {"두부"})

    def test_reminder_uses_original_without_consuming_alternate(self):
        _, prior = self.approve_week()
        _, alternate = self.request_alternate()
        self.assertTrue(self.service.queue_breakfast_reminder(MORNING))
        reminder = self.send(103)
        original_meal = prior.meal_for(START, "breakfast")
        assert original_meal is not None
        self.assertEqual(reminder["payload"]["menu"], original_meal.menu)
        self.assertEqual(self.store.proposal_state(alternate["proposal_id"]), "offered")
        self.assertTrue(self.service.action("skip", alternate["proposal_id"], 102))
        self.assertEqual(self.service.weekly.plan_for(START), prior)

    def test_reject_alternate_already_in_week(self):
        _, prior = self.approve_week()
        self.assertTrue(self.service.scheduled(MEAL))
        original = self.send(101)
        self.menu = "감자수프"
        with self.assertRaises(ProposalUnavailable):
            self.service.action("alternate", original["proposal_id"], 101)
        self.assertIsNone(self.store.take_delivery())
        self.assertEqual(self.service.weekly.plan_for(START), prior)

    def test_stale_alternate_cannot_change_latest_plan(self):
        draft, prior = self.approve_week()
        _, alternate = self.request_alternate()
        self.assertTrue(self.service.weekly.approve_shopping(draft, today=START))
        self.assertFalse(self.service.action("accept", alternate["proposal_id"], 102))
        self.assertEqual(self.service.weekly.plan_for(START), prior)

    def test_repeated_alternate_cannot_return_the_current_candidate(self):
        self.approve_week()
        _, alternate = self.request_alternate()
        with self.assertRaises(ProposalUnavailable):
            self.service.action("alternate", alternate["proposal_id"], 102)
        self.assertEqual(self.store.proposal_state(alternate["proposal_id"]), "offered")

    def test_past_live_card_does_not_call_model(self):
        self.approve_week()
        self.assertTrue(self.service.scheduled(MEAL))
        original = self.send(101)
        self.service.mode = "live"

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.combine(START + timedelta(days=1), time(1), tz)

        with patch("meal_alert.service.datetime", Later):
            self.assertFalse(
                self.service.action("alternate", original["proposal_id"], 101)
            )
        self.assertIsNone(self.store.take_delivery())
        self.assertTrue(
            any(
                row["details"].get("reason") == "지난 끼니의 버튼이에요."
                for row in self.store.audit()
            )
        )
