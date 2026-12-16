import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import Mock

from meal_alert.domain import KST, MealEvent
from meal_alert.service import MealService, format_breakfast_reminder, format_proposal
from meal_alert.state import Store
from meal_alert.weekly_plan import replay_weekly_model

START = date(2026, 12, 17)
TODAY = date(2026, 12, 16)
SUNDAY = date(2026, 12, 20)
FIXED = {"2026-12-17:dinner": "유부초밥", "2026-12-19:dinner": "짜장밥"}


class WeeklyRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.household = self.root / "household.json"
        self.household.write_text('{"preferences":[]}', encoding="utf-8")
        self.store = Store(self.root / "meals.sqlite3")
        self.model = Mock(
            side_effect=lambda event, _: replay_weekly_model(event.meal_date)
        )
        self.service = self.open_service()

    def open_service(self) -> MealService:
        return MealService(
            Store(self.store.path),
            self.household,
            self.model,
            mode="replay",
            weekly_mode=True,
        )

    def test_first_plan_keeps_explicit_menus_and_requires_two_approvals(self):
        ident, plan = self.service.create_weekly_draft(START, FIXED)
        self.assertEqual(len(plan.meals), 14)
        for key, menu in FIXED.items():
            day, kind = key.split(":")
            entry = plan.meal_for(date.fromisoformat(day), kind)
            self.assertIsNotNone(entry)
            assert entry is not None
            self.assertEqual(entry.fixed_menu, menu)
        self.assertIn("짜장밥", self.service.weekly.format_draft(ident))
        self.assertIsNone(self.service.weekly.meal_for(START, "breakfast"))
        self.assertFalse(self.service.weekly.approve_shopping(ident, today=TODAY))
        self.assertTrue(self.service.weekly.approve_plan(ident, today=TODAY))
        self.assertFalse(self.service.weekly.approve_plan(ident, today=TODAY))
        self.assertFalse(self.store.shopping())
        self.assertTrue(self.service.weekly.approve_shopping(ident, today=TODAY))
        self.assertFalse(self.service.weekly.approve_shopping(ident, today=TODAY))
        self.assertTrue(self.store.shopping())
        self.assertTrue(self.service.weekly.approved_inventory(START))
        self.model.reset_mock()

        fixed_event = MealEvent(
            scheduled_at=datetime.combine(START, time(17, 30), KST),
            meal="dinner",
            meal_date=START,
        )
        self.assertFalse(self.service.scheduled(fixed_event))
        self.assertTrue(self.service.scheduled(MealEvent.breakfast_for(START)))
        delivery = self.store.take_delivery()
        self.assertIsNotNone(delivery)
        assert delivery is not None
        payload = delivery["payload"]
        self.assertEqual(payload["shopping_items"], [])
        self.assertIn("2분 늦잠 세트", format_proposal(payload))
        self.assertIn(
            "2분 늦잠 세트", format_breakfast_reminder(payload, confirmed=True)
        )
        self.model.assert_not_called()

    def test_sunday_timeout_survives_restart_and_confirmation_is_once(self):
        at = datetime.combine(SUNDAY, time(21), tzinfo=KST)
        self.service.advance_weekly(at)
        notice = self.service.weekly.take_notice()
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertIn("이미 정한 끼니", notice[1])
        self.service.weekly.finish_notice(notice[0], True)
        self.model.assert_not_called()
        resumed = self.open_service()
        resumed.advance_weekly(at.replace(minute=29))
        self.model.assert_not_called()
        resumed.advance_weekly(at.replace(minute=30))
        resumed.advance_weekly(at.replace(minute=31))
        self.model.assert_called_once()
        pending = resumed.weekly.pending(date(2026, 12, 21))
        self.assertIsNotNone(pending)
        self.assertEqual(
            len(
                [
                    row
                    for row in self.store.audit()
                    if row["action"] == "weekly_question_prepared"
                ]
            ),
            1,
        )

    def test_sunday_reply_locks_fixed_menu_before_expiry(self):
        at = datetime.combine(SUNDAY, time(21), tzinfo=KST)
        self.service.advance_weekly(at)
        self.assertIn(
            "그대로",
            self.service.weekly_text(
                1, "주간 확정: 월요일 저녁 볶음밥, 화요일 저녁 외식", at
            )
            or "",
        )
        self.service.advance_weekly(at.replace(minute=2))
        pending = self.service.weekly.pending(date(2026, 12, 21))
        self.assertIsNotNone(pending)
        assert pending is not None
        monday = pending[1].meal_for(date(2026, 12, 21), "dinner")
        tuesday = pending[1].meal_for(date(2026, 12, 22), "dinner")
        assert monday and tuesday
        self.assertEqual(monday.fixed_menu, "볶음밥")
        self.assertEqual(tuesday.skip_reason, "외식 일정")

    def test_unprefixed_sunday_answer_is_used_during_question_window(self):
        at = datetime.combine(SUNDAY, time(21), tzinfo=KST)
        self.service.advance_weekly(at)
        self.assertIn(
            "그대로",
            self.service.weekly_text(8, "목요일 저녁은 유부초밥", at.replace(minute=29))
            or "",
        )
        self.service.advance_weekly(at.replace(minute=29, second=5))
        pending = self.service.weekly.pending(date(2026, 12, 21))
        assert pending is not None
        meal = pending[1].meal_for(date(2026, 12, 24), "dinner")
        assert meal is not None
        self.assertEqual(meal.fixed_menu, "유부초밥")

    def test_edit_unapproved_draft_replaces_approval_id_but_stays_pending(self):
        before, _ = self.service.create_weekly_draft(START, FIXED)
        now = datetime.combine(TODAY, time(19), tzinfo=KST)
        reply = self.service.weekly_text(7, "금요일 저녁 외식", now)
        self.assertIn("확인", reply or "")
        pending = self.service.weekly.pending(START)
        self.assertIsNotNone(pending)
        assert pending is not None
        after, plan = pending
        self.assertNotEqual(before, after)
        self.assertFalse(self.service.weekly.approve_plan(before, today=TODAY))
        self.assertIsNone(self.service.weekly.meal_for(START, "breakfast"))
        friday = plan.meal_for(date(2026, 12, 18), "dinner")
        assert friday is not None
        self.assertEqual(friday.skip_reason, "외식 일정")
        self.assertTrue(self.service.weekly.approve_plan(after, today=TODAY))
        self.assertEqual(
            self.store.audit()[-1]["details"]["silence_reason"], "외식 일정"
        )

    def test_reminder_uses_approved_change_after_night_proposal(self):
        ident, _ = self.service.create_weekly_draft(START, FIXED)
        self.assertTrue(self.service.weekly.approve_plan(ident, today=TODAY))
        self.assertTrue(self.service.scheduled(MealEvent.breakfast_for(START)))
        initial = self.store.take_delivery()
        assert initial is not None
        self.store.finish_delivery(initial, 10)
        now = datetime.combine(TODAY, time(23), tzinfo=KST)
        self.assertIn("확인", self.service.weekly_text(9, "빵 사 왔어", now) or "")
        pending = self.service.weekly.pending(START)
        assert pending is not None
        self.assertTrue(self.service.weekly.approve_plan(pending[0], today=TODAY))
        self.model.reset_mock()
        morning = datetime.combine(START, time(7, 30), tzinfo=KST)
        self.assertTrue(self.service.queue_breakfast_reminder(morning))
        self.assertFalse(self.service.queue_breakfast_reminder(morning))
        reminder = self.store.take_delivery()
        assert reminder is not None
        self.assertEqual(reminder["kind"], "breakfast_reminder")
        self.assertEqual(reminder["proposal_state"], "accepted")
        self.assertEqual(reminder["payload"]["menu"], "빵 세트")
        self.assertIsNone(self.store.action_event(initial["proposal_id"], 10, "accept"))
        self.model.assert_not_called()
