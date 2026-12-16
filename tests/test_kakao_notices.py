import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from meal_alert.discord_bot import MealBot
from meal_alert.domain import KST, MealEvent, Need
from meal_alert.kakao_notices import (
    KakaoFailure,
    KakaoNotices,
    text_parts,
    validate_board_url,
    weekly_parts,
)
from meal_alert.kakao_self import KakaoError
from meal_alert.notion_board import BoardComment
from meal_alert.replay_board import ReplayBoard, synthetic_id
from meal_alert.service import MealService
from meal_alert.state import Store
from meal_alert.weekly_plan import replay_weekly_model

START = date(2026, 12, 21)
APPROVAL = datetime(2026, 12, 20, 21, 45, tzinfo=KST)
NIGHT = APPROVAL.replace(hour=22, minute=0)
BREAKFAST = datetime(2026, 12, 21, 7, 30, tzinfo=KST)
DINNER = BREAKFAST.replace(hour=17)
BOARD_URL = "https://example.com/weekly"


class KakaoNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        household = self.path / "household.json"
        household.write_text('{"preferences":[]}', encoding="utf-8")
        self.store = Store(self.path / "meals.sqlite3")
        self.hj = Mock()
        self.spouse = Mock()
        self.kakao = KakaoNotices(
            self.store, BOARD_URL, self.hj, replay_spouse=self.spouse
        )
        self.board = ReplayBoard()
        self.member = synthetic_id("assignment-author")
        self.meals = MealService(
            self.store,
            household,
            lambda _e, _a: replay_weekly_model(START),
            mode="replay",
            weekly_mode=True,
            board=self.board,
            board_members=[self.member],
            kakao=self.kakao,
        )
        self.draft, self.plan = self.meals.create_weekly_draft(START)

    def drain(self, now: datetime) -> list[KakaoFailure]:
        failures = []
        while result := self.kakao.deliver_one(now):
            if isinstance(result, KakaoFailure):
                failures.append(result)
        return failures

    def approve(self) -> None:
        self.assertEqual(
            self.meals.weekly_text(1, f"주간 계획 승인 {self.draft}", APPROVAL),
            "주간 식단을 승인했어요.",
        )
        self.assertEqual(self.drain(APPROVAL), [])
        assert self.meals.board
        self.meals.board.poll(APPROVAL)
        self.hj.reset_mock()
        self.spouse.reset_mock()

    def test_approval_only_once_and_weekly_content(self):
        self.assertFalse(self.kakao.deliver_one(APPROVAL))
        self.assertIsNone(self.meals.weekly.meal_for(START, "breakfast"))
        self.assertIn(
            "승인했어요",
            self.meals.weekly_text(1, f"주간 계획 승인 {self.draft}", APPROVAL) or "",
        )
        self.assertIn(
            "이미 처리",
            self.meals.weekly_text(2, f"주간 계획 승인 {self.draft}", APPROVAL) or "",
        )
        self.assertEqual(self.drain(APPROVAL), [])
        for recipient in (self.hj, self.spouse):
            text = "\n".join(call.args[0] for call in recipient.call_args_list)
            self.assertIn("주간 식단 승인", text)
            self.assertIn("오늘 살 것", text)
            self.assertEqual(
                sum(
                    row.startswith(("- [아침] ", "- [저녁] "))
                    and "살 재료 ·" not in row
                    for row in text.splitlines()
                ),
                14,
            )
            self.assertTrue(
                all(call.args[1] == BOARD_URL for call in recipient.call_args_list)
            )
            buttons = [
                button for call in recipient.call_args_list for button in call.args[2]
            ]
            self.assertEqual(len(buttons), 14)
            self.assertEqual(
                parse_qs(urlsplit(buttons[0][1]).query), {"q": ["달걀 토스트"]}
            )
        actions = [row for row in self.store.audit() if row["action"] == "kakao_sent"]
        self.assertEqual(
            {row["details"]["recipient"] for row in actions}, {"owner", "spouse"}
        )
        self.assertTrue(all(row["details"]["sent"] for row in actions))
        self.assertTrue(all(row["details"]["board_link_included"] for row in actions))
        self.assertNotIn(BOARD_URL, json.dumps(actions))
        self.assertEqual(self.store.shopping(), [])

    def test_long_parts_preserve_korean_and_surrogate_widths(self):
        meals = [
            meal.model_copy(
                update={
                    "proposal": meal.proposal.model_copy(
                        update={"menu": "가" * 39 + "🥣"}
                    )
                }
            )
            for meal in self.plan.meals
            if meal.proposal is not None
        ]
        modified = self.plan.model_copy(update={"meals": meals})
        parts = weekly_parts(modified, [Need(name="감자", needed_on=START)], START)
        lines = "\n".join(part.text for part in parts)
        self.assertTrue(
            all(len(part.text.encode("utf-16-le")) // 2 <= 200 for part in parts)
        )
        self.assertIn("살 재료 · 감자", lines)
        self.assertTrue(all(len(part.recipes) <= 2 for part in parts))
        self.assertTrue(
            all(part.text.startswith("12-") for part in parts if part.recipes)
        )
        long_step = "🥣" * 160
        self.assertEqual("".join(text_parts([long_step])), long_step)

    def test_uncertain_items_only_appear_in_the_kakao_confirmation_group(self):
        parts = weekly_parts(
            self.plan, [], START, confirm_needs=[Need(name="브로콜리", needed_on=START)]
        )
        matching = [part.text for part in parts if "브로콜리" in part.text]
        self.assertEqual(matching, ["집에 있나요?\n브로콜리"])

    def test_recomputes_assignee_at_each_slot_and_preserves_discord_hold(self):
        self.approve()
        assert self.meals.board
        breakfast = f"{START}:breakfast"
        dinner = f"{START}:dinner"
        self.board.rows[breakfast] = replace(
            self.board.rows[breakfast], owner="H" + "J"
        )
        self.meals.board.poll(NIGHT)
        self.assertFalse(self.meals.scheduled(MealEvent.breakfast_for(START)))
        self.meals.queue_kakao_at(NIGHT)
        self.meals.queue_kakao_at(NIGHT.replace(second=10))
        self.drain(NIGHT)
        self.hj.assert_called_once()
        self.spouse.assert_not_called()
        self.assertIn("22:00", self.hj.call_args.args[0])
        self.assertIn("1. ", self.hj.call_args.args[0])
        self.assertEqual(self.hj.call_args.args[2][0][0], "레시피")
        self.hj.reset_mock()
        self.board.rows[breakfast] = replace(self.board.rows[breakfast], owner="배우자")
        self.meals.queue_kakao_at(BREAKFAST)
        self.drain(BREAKFAST)
        self.hj.assert_not_called()
        self.spouse.assert_called_once()
        self.assertIn("07:30", self.spouse.call_args.args[0])
        self.board.rows[dinner] = replace(self.board.rows[dinner], status="외식")
        self.meals.board.poll(DINNER)
        self.meals.queue_kakao_at(DINNER)
        self.drain(DINNER)
        self.assertEqual(self.spouse.call_count, 1)
        self.assertTrue(
            any(
                "외식" in item["details"].get("reason", "")
                for item in self.store.audit()
                if item["action"] == "kakao_skipped"
            )
        )

    def test_unresolved_assignment_holds_and_live_skips_spouse(self):
        self.approve()
        assert self.meals.board
        self.kakao = KakaoNotices(self.store, BOARD_URL, self.hj)
        self.meals.kakao = self.kakao
        breakfast = f"{START}:breakfast"
        self.board.rows[breakfast] = replace(
            self.board.rows[breakfast],
            comments=(
                BoardComment(synthetic_id("assignment"), "내가 할게", self.member),
            ),
        )
        self.meals.board.poll(NIGHT)
        self.meals.queue_kakao_at(NIGHT)
        self.drain(NIGHT)
        self.hj.assert_not_called()
        self.meals.queue_kakao_at(DINNER)
        self.drain(DINNER)
        self.hj.assert_called_once()
        decisions = self.store.audit()
        self.assertTrue(
            any(
                "가상 재생" in row["details"].get("reason", "")
                for row in decisions
                if row["details"].get("recipient") == "spouse"
            )
        )

    async def test_real_discord_scheduler_path_reports_refresh_and_send_failures(self):
        self.approve()
        bot = MealBot(self.meals, 123, 456)
        channel = Mock()
        channel.send = AsyncMock()
        self.hj.side_effect = KakaoError("refresh")
        self.spouse.side_effect = KakaoError("send")
        with (
            patch.object(bot, "is_ready", return_value=True),
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
        ):
            clock.now.return_value = DINNER
            await bot.kakao_timer()
            await bot.kakao_timer()
        self.assertEqual(channel.send.await_count, 2)
        notices = [call.args[0] for call in channel.send.await_args_list]
        self.assertTrue(any("토큰을 갱신" in notice for notice in notices))
        self.assertTrue(any("알림을 발송" in notice for notice in notices))
        self.hj.assert_called_once()
        self.spouse.assert_called_once()
        failures = [
            row for row in self.store.audit() if row["action"] == "kakao_failed"
        ]
        self.assertEqual(len(failures), 2)
        self.assertTrue(
            all(not row["details"]["board_link_included"] for row in failures)
        )
        self.assertNotIn(BOARD_URL, json.dumps(failures))

    def test_partial_failure_stops_remaining_parts_without_duplicate(self):
        self.hj.side_effect = [None, KakaoError("send")]
        self.meals.weekly_text(1, f"주간 계획 승인 {self.draft}", APPROVAL)
        self.assertEqual(self.drain(APPROVAL), [KakaoFailure("send")])
        self.assertEqual(self.drain(APPROVAL), [])
        failed = next(
            row for row in self.store.audit() if row["action"] == "kakao_failed"
        )
        self.assertEqual(len(failed["details"]["sent"]), 1)
        self.assertTrue(failed["details"]["board_link_included"])
        self.assertNotIn(BOARD_URL, json.dumps(failed))
        self.assertGreaterEqual(failed["details"]["parts_skipped"], 1)
        self.assertEqual(self.hj.call_count, 2)
        self.assertGreater(self.spouse.call_count, 0)

    def test_expired_or_unconfirmed_on_restart_is_held(self):
        self.approve()
        self.meals.queue_kakao_at(DINNER)
        with self.store.transaction(write=True) as db:
            db.execute(
                """
                UPDATE kakao_outbox SET state = 'sending', attempted_at = ?
                WHERE event = ? AND recipient = 'owner'
                """,
                (DINNER.isoformat(), f"{START}:dinner:1730:kakao"),
            )
        self.drain(DINNER + timedelta(minutes=6))
        self.hj.assert_not_called()
        self.spouse.assert_not_called()
        reasons = [
            row["details"]["reason"]
            for row in self.store.audit()
            if row["action"] == "kakao_skipped"
            and row["event_key"].endswith("1730:kakao")
        ]
        self.assertEqual(len(reasons), 2)
        self.assertTrue(any("발송 결과" in reason for reason in reasons))

    def test_rejects_unsafe_board_address(self):
        for address in (
            "http://example.com",
            "https://id@localhost",
            "https://a.example\\a",
            "https://a:8888/",
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                validate_board_url(address)

    def test_live_due_minute_checks_notion_once_and_holds_when_unavailable(self):
        self.approve()
        self.meals.mode = "live"
        self.board.unavailable = True
        with patch.object(
            self.board, "read_board", wraps=self.board.read_board
        ) as read:
            self.meals.queue_kakao_at(NIGHT)
            self.meals.queue_kakao_at(NIGHT.replace(second=10))
        read.assert_called_once_with(since=START, through=START)
        self.drain(NIGHT)
        self.hj.assert_not_called()
        self.spouse.assert_not_called()
        skips = [
            record
            for record in self.store.audit()
            if record["action"] == "kakao_skipped"
        ]
        self.assertEqual(len(skips), 2)
        self.assertTrue(
            all("담당을 확인하지 못" in record["details"]["reason"] for record in skips)
        )
