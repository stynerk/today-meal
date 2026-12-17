import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.messages import AIMessage

from meal_alert.__main__ import initial_model_attempts
from meal_alert.decision import replay_model
from meal_alert.discord_bot import MealBot
from meal_alert.domain import KST, MealEvent
from meal_alert.kakao_notices import KakaoNotices
from meal_alert.kakao_self import KakaoError
from meal_alert.model_failures import ModelCallError, classify_model_failure
from meal_alert.model_retries import ATTEMPT_LEASE, RETRY_DELAY
from meal_alert.replay_model_failure import TimeoutModel
from meal_alert.service import MealService
from meal_alert.state import Store
from meal_alert.weekly_plan import replay_weekly_model

DINNER = datetime(2026, 12, 21, 17, 30, tzinfo=KST)
SUNDAY = datetime(2026, 12, 20, 21, tzinfo=KST)
DUE = SUNDAY + timedelta(minutes=30)


class ModelFailureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "replay.sqlite3"
        self.household = self.path.with_name("household.json")
        self.household.write_text('{"preferences":[]}', encoding="utf-8")
        self.now = DINNER
        self.model = Mock(return_value=TimeoutModel(responses=[AIMessage(content="")]))
        self.kakao = Mock()
        self.service = self.open_service()

    def open_service(self, *, weekly: bool = False, kakao: bool = True) -> MealService:
        store = Store(self.path)
        return MealService(
            store,
            self.household,
            self.model,
            mode="replay",
            weekly_mode=weekly,
            retry_clock=lambda: self.now,
            kakao=KakaoNotices(store, "https://example.com/board", self.kakao)
            if kakao
            else None,
        )

    def dinner_event(self) -> MealEvent:
        event = MealEvent.matching(DINNER)
        assert event is not None
        return event

    def test_first_timeout_waits_90_seconds_and_recovers_after_restart(self):
        event = self.dinner_event()
        self.model.side_effect = [
            TimeoutModel(responses=[AIMessage(content="")]),
            replay_model(event, False, shopping=False),
        ]
        self.assertFalse(self.service.scheduled(event))
        self.now += RETRY_DELAY - timedelta(seconds=1)
        resumed = self.open_service()
        resumed.run_model_retry(self.now)
        self.assertEqual(self.model.call_count, 1)
        self.now += timedelta(seconds=1)
        resumed.run_model_retry(self.now)
        resumed.run_model_retry(self.now + RETRY_DELAY)
        self.assertEqual(self.model.call_count, 2)
        self.assertIsNotNone(resumed.store.take_delivery())
        self.assertIsNone(resumed.weekly.take_notice())
        self.assertEqual(resumed.model_retries.state(event.key), "done")

    async def test_runtime_sends_same_one_line_on_both_channels_and_ignores_kakao_failure(
        self,
    ):
        self.kakao.side_effect = KakaoError("send")
        bot = MealBot(self.service, channel_id=123, owner_id=123)
        self.addAsyncCleanup(bot.close)
        channel = SimpleNamespace(send=AsyncMock())
        with (
            patch.object(bot, "private_channel", return_value=channel),
            patch.object(bot, "is_ready", return_value=True),
            patch("meal_alert.discord_bot.datetime") as runtime_clock,
        ):
            runtime_clock.now.side_effect = lambda _: self.now
            await bot.meal_timer()
            self.now += RETRY_DELAY
            await bot.model_retry_timer()
            await bot.model_retry_timer()
            await bot.meal_timer()
            await bot.kakao_timer()

        notice = "17:30 [저녁] 제안을 못 만들었어요."
        channel.send.assert_awaited_once_with(notice, suppress_embeds=True)
        self.kakao.assert_called_once_with(notice, "https://example.com/board", ())
        self.assertEqual(self.model.call_count, 2)
        audit = self.service.store.audit()
        self.assertEqual(
            [
                row["details"]["failure_kind"]
                for row in audit
                if row["action"] == "model_retry_failed"
            ],
            ["network"],
        )
        self.assertEqual(sum(row["action"] == "kakao_failed" for row in audit), 1)
        self.assertNotIn("synthetic private provider text", json.dumps(audit))

    def test_weekly_terminal_retry_is_not_recreated_by_the_same_manual_event(self):
        self.service = self.open_service(weekly=True, kakao=False)
        self.now = SUNDAY
        self.service.advance_weekly(self.now)
        self.now = DUE
        self.service.advance_weekly(self.now)
        pending = self.service.weekly.take_notice()
        assert pending is not None
        self.service.weekly.finish_notice(pending[0], True)
        self.now += RETRY_DELAY
        self.service.run_model_retry(self.now)
        self.service.advance_weekly(self.now + RETRY_DELAY)
        start = DUE.date() + timedelta(days=1)
        self.assertEqual(self.service.generate_weekly_event(start, {}), (None, None))
        self.assertEqual(self.model.call_count, 2)
        failure = self.service.weekly.take_notice()
        assert failure is not None
        self.assertEqual(failure[1], "주간 식단 계획을 만들지 못했어요.")
        self.assertIsNone(self.service.weekly.take_notice())
        with self.service.store.transaction() as db:
            self.assertEqual(
                db.execute("SELECT status FROM weekly_questions").fetchone()["status"],
                "failed",
            )

    def fail_sunday_week(self):
        self.service = self.open_service(weekly=True, kakao=False)
        self.now = SUNDAY
        self.service.advance_weekly(self.now)
        self.now = DUE
        self.service.advance_weekly(self.now)
        while entry := self.service.weekly.take_notice():
            self.service.weekly.finish_notice(entry[0], True)
        self.now += RETRY_DELAY
        self.service.run_model_retry(self.now)
        while entry := self.service.weekly.take_notice():
            self.service.weekly.finish_notice(entry[0], True)
        start = DUE.date() + timedelta(days=1)
        self.assertEqual(self.service.model_retries.state(f"{start}:week"), "failed")
        return start

    def test_manual_command_reopens_a_failed_week_and_succeeds(self):
        start = self.fail_sunday_week()
        calls = self.model.call_count
        self.model.side_effect = None
        self.model.return_value = replay_weekly_model(start)
        result, due_at = self.service.generate_weekly_event(start, {}, manual=True)
        self.assertIsNotNone(result)
        self.assertIsNone(due_at)
        self.assertEqual(self.model.call_count, calls + 1)
        self.assertIn(
            "model_retry_reopened",
            [row["action"] for row in self.service.store.audit()],
        )

    def test_manual_reopen_that_fails_again_does_not_repeat_the_notice(self):
        start = self.fail_sunday_week()
        calls = self.model.call_count
        result, due_at = self.service.generate_weekly_event(start, {}, manual=True)
        self.assertIsNone(result)
        assert due_at is not None
        self.now = due_at
        self.assertIsNone(
            self.service.run_model_retry(self.now, key=f"{start}:week")
        )
        self.assertEqual(self.model.call_count, calls + 2)
        self.assertEqual(self.service.model_retries.state(f"{start}:week"), "failed")
        self.assertIsNone(self.service.weekly.take_notice())

    def test_interrupted_retry_is_finalized_without_another_model_call(self):
        event = self.dinner_event()
        self.assertFalse(self.service.scheduled(event))
        self.now += RETRY_DELAY
        crashed = self.service.model_retries.claim(self.now)
        assert crashed is not None
        self.now += ATTEMPT_LEASE
        resumed = self.open_service()
        resumed.run_model_retry(self.now)
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(resumed.model_retries.state(event.key), "failed")
        notice = resumed.weekly.take_notice()
        assert notice is not None
        self.assertEqual(notice[1], "17:30 [저녁] 제안을 못 만들었어요.")
        self.assertEqual(
            next(
                row
                for row in resumed.store.audit()
                if row["action"] == "model_retry_failed"
            )["details"],
            {"failure_kind": "interrupted"},
        )

    def test_stale_dinner_does_not_generate_or_send_after_date_rollover(self):
        self.assertFalse(self.service.scheduled(self.dinner_event()))
        self.now += timedelta(days=1)
        self.service.run_model_retry(self.now)
        self.assertEqual(self.model.call_count, 1)
        self.assertIsNone(self.service.weekly.take_notice())
        self.assertIn(
            "model_retry_expired", [row["action"] for row in self.service.store.audit()]
        )

    def test_notice_uses_current_approved_menu_once_if_planned_during_retry(self):
        event = self.dinner_event()
        self.assertFalse(self.service.scheduled(event))
        self.now += RETRY_DELAY

        def approve_during_retry(*_args, **_kwargs):
            start = DINNER.date()
            draft, _ = self.service.create_weekly_draft(
                start, {event.key: "짜장밥"}, model=replay_weekly_model(start)
            )
            self.service.weekly.approve_plan(draft, today=start)
            raise ModelCallError("quota")

        with patch.object(self.service, "_scheduled", side_effect=approve_during_retry):
            self.service.run_model_retry(self.now)
        notices = []
        while entry := self.service.weekly.take_notice():
            notices.append(entry[1])
        notice = "17:30 [저녁] 제안을 못 만들었어요. 계획 메뉴: [저녁] 짜장밥"
        self.assertEqual(notices.count(notice), 1)

    def test_provider_attempt_config_and_failure_categories(self):
        self.assertEqual(initial_model_attempts("google_genai:gemini"), 1)
        for provider in ("openai:model", "anthropic:model"):
            self.assertEqual(initial_model_attempts(provider), 0)
        for code, kind in (
            (401, "auth"),
            (429, "quota"),
            (504, "network"),
            (503, "provider"),
            (400, "request"),
            (418, "other"),
        ):
            error = RuntimeError("private response")
            error.status_code = code  # type: ignore[attr-defined]
            self.assertEqual(classify_model_failure(error), kind)
